"""MOLIT housing microdata: complete national months, exact XML, no cleaning.

LAWD_CD is the *current query geography*, including for historical contracts.
Do not select request codes by contract month or code creation date.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import math
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, unquote
from urllib.request import Request, urlopen

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from rural_basic_income.config import Settings, get_settings
from rural_basic_income.db.connection import get_engine
from rural_basic_income.worker import raw_writer
from rural_basic_income.worker.download import SourcePeriodDownload, SourcePeriodUnavailable
from rural_basic_income.worker.periods import next_month_period, validate_period

LOGGER = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9), name="KST")
RESOURCES = Path(__file__).resolve().parents[1] / "resources"
LAWD_CODES_PATH = RESOURCES / "housing_lawd_codes.csv"
SCHEMA_PATH = RESOURCES / "housing_fields.json"
# Baseline fields and query scopes were checked against official responses on
# 2026-12-10. Additional scalar fields are discovered without dropping values.
CATALOG_URL = "https://code.go.kr/etc/codeFullDown.do"
DEFAULT_PER_PAGE = 1000
METADATA_COLUMNS = (
    "period", "request_lawd_cd", "request_page_no", "response_row_no",
    "payload_chunk_index", "code_profile_sha256", "downloaded_at",
)
RETRYABLE_HTTP = {408, 409, 425, 429, 500, 502, 503, 504}


class HousingApiError(RuntimeError):
    """A failed or incomplete month must never be classified as unavailable."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class HousingSpec:
    source_name: str
    source_name_kor: str
    service: str
    dataset_id: str

    @property
    def url(self) -> str:
        return f"https://apis.data.go.kr/1613000/{self.service}/get{self.service}"

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))[self.source_name])


SPECS = {
    name: HousingSpec(name, korean, service, dataset)
    for name, korean, service, dataset in (
        ("housing_single_house_sale", "단독·다가구 매매", "RTMSDataSvcSHTrade", "15126465"),
        ("housing_single_house_rent", "단독·다가구 전월세", "RTMSDataSvcSHRent", "15126472"),
        ("housing_apartment_sale", "아파트 매매 상세", "RTMSDataSvcAptTradeDev", "15126468"),
        ("housing_apartment_rent", "아파트 전월세", "RTMSDataSvcAptRent", "15126474"),
        ("housing_row_house_sale", "연립·다세대 매매", "RTMSDataSvcRHTrade2", "15126467"),
        ("housing_row_house_rent", "연립·다세대 전월세", "RTMSDataSvcRHRent", "15126473"),
        ("housing_officetel_sale", "오피스텔 매매", "RTMSDataSvcOffiTrade", "15126464"),
        ("housing_officetel_rent", "오피스텔 전월세", "RTMSDataSvcOffiRent", "15126475"),
    )
}
SOURCE_NAMES = tuple(SPECS)


@dataclass(frozen=True)
class LawdCode:
    api_code: str
    region_sido_raw: str
    region_sigungu_raw: str


def load_lawd_codes(path: Path = LAWD_CODES_PATH) -> tuple[LawdCode, ...]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        records = list(csv.DictReader(handle))
    if not records or list(records[0]) != list(LawdCode.__dataclass_fields__):
        raise HousingApiError("invalid housing LAWD code resource")
    codes = tuple(LawdCode(**row) for row in records)
    if any(not re.fullmatch(r"[0-9]{5}", code.api_code)
           or code.api_code.endswith("000")
           or not code.region_sido_raw or not code.region_sigungu_raw for code in codes):
        raise HousingApiError("invalid housing LAWD code or name")
    if len({code.api_code for code in codes}) != len(codes):
        raise HousingApiError("duplicate housing LAWD code")
    return tuple(sorted(codes, key=lambda code: code.api_code))


def profile_snapshot(codes: Sequence[LawdCode]) -> list[dict[str, str]]:
    return [dict(api_code=c.api_code, region_sido_raw=c.region_sido_raw,
                 region_sigungu_raw=c.region_sigungu_raw) for c in codes]


def profile_hash(codes: Sequence[LawdCode]) -> str:
    return hashlib.sha256(json.dumps(
        profile_snapshot(codes), ensure_ascii=False, sort_keys=True,
    ).encode("utf-8")).hexdigest()


def available_from(period: str) -> datetime:
    next_period = next_month_period(period)
    return datetime(int(next_period[:4]), int(next_period[4:]), 5, tzinfo=KST)


def ensure_period_available(period: str, *, now: datetime | None = None) -> None:
    validate_period(period)
    if period < "202401":
        raise SourcePeriodUnavailable("housing collection starts at 202401")
    current = now if now is not None else datetime.now(KST)
    if current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if current < available_from(period):
        raise SourcePeriodUnavailable(
            f"housing period={period} collection deferred until {available_from(period).isoformat()}"
        )


def request_body(
    url: str, *, data: bytes | None = None, timeout: float = 30,
    max_retries: int = 4, request_sleep_seconds: float = 0.05,
) -> tuple[bytes, str]:
    """Never propagate urllib exceptions containing credential-bearing URLs."""
    for attempt in range(max_retries + 1):
        retryable = True
        if request_sleep_seconds:
            time.sleep(request_sleep_seconds)
        try:
            with urlopen(Request(url, data=data, headers={"User-Agent": "RBI housing collector"}),
                         timeout=timeout) as response:
                return response.read(), response.headers.get("Content-Type", "")
        except HTTPError as exc:
            retryable = exc.code in RETRYABLE_HTTP
            message = f"housing HTTP request failed status={exc.code}"
            exc.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            message = "housing HTTP request failed (network or timeout)"
        if not retryable or attempt == max_retries:
            raise HousingApiError(message) from None
        LOGGER.warning("%s; retry %d/%d", message, attempt + 1, max_retries)
        time.sleep(min(2 ** attempt, 30))
    raise AssertionError("unreachable")


def catalog_leaf_codes(body: bytes) -> set[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            files = [name for name in archive.namelist() if name.lower().endswith(".txt")]
            if len(files) != 1:
                raise ValueError("expected one code file")
            data = archive.read(files[0]).decode("cp949")
        records = list(csv.DictReader(io.StringIO(data), delimiter="\t"))
        nodes = {
            row["법정동코드"][:5]: row["법정동명"].strip()
            for row in records
            if row["폐지여부"] == "존재" and row["법정동코드"][5:] == "00000"
            and row["법정동코드"][2:5] != "000"
        }
        if not nodes:
            raise ValueError("empty code file")
        # Exclude aggregate cities with constituent general wards. Sejong,
        # counties, ordinary cities and autonomous wards remain leaf scopes.
        return {code for code, name in nodes.items()
                if not any(other.startswith(name + " ") for other in nodes.values())}
    except (ValueError, KeyError, UnicodeError, zipfile.BadZipFile):
        raise HousingApiError("official housing LAWD catalog is unusable") from None


class HousingCatalogGuard:
    """Check once per update invocation, only when a month actually needs HTTP."""

    def __init__(self) -> None:
        self.checked_profile: str | None = None

    def __call__(self, codes: Sequence[LawdCode], *, timeout: float, max_retries: int) -> None:
        digest = profile_hash(codes)
        if self.checked_profile == digest:
            return
        body, _ = request_body(
            CATALOG_URL, data=urlencode({"codeseId": "법정동코드"}).encode(),
            timeout=timeout, max_retries=max_retries,
        )
        actual = catalog_leaf_codes(body)
        expected = {code.api_code for code in codes}
        if actual != expected:
            raise HousingApiError(
                "housing LAWD catalog changed; review query profile before collecting: "
                f"added={sorted(actual - expected)} removed={sorted(expected - actual)}"
            )
        self.checked_profile = digest


@dataclass(frozen=True)
class HousingPage:
    body: bytes
    content_type: str
    rows: tuple[dict[str, str], ...]
    total_count: int
    page_no: int
    page_size: int


def parse_page(body: bytes, content_type: str, *, code: str, period: str) -> HousingPage:
    try:
        if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
            raise ValueError("unsupported XML declarations")
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError):
        raise HousingApiError("housing response is not valid response XML") from None
    result_code = root.findtext("header/resultCode", "").strip()
    if root.tag != "response" or result_code not in {"0", "00", "000"}:
        safe_code = result_code if result_code.isdigit() else "unknown"
        raise HousingApiError(
            f"housing API rejected request resultCode={safe_code}",
            retryable=safe_code.isdigit() and int(safe_code) in {1, 2, 4, 5, 22, 99},
        )
    try:
        total = int(root.findtext("body/totalCount", ""))
        number = int(root.findtext("body/pageNo", ""))
        size = int(root.findtext("body/numOfRows", ""))
        if total < 0 or number < 1 or size < 1:
            raise ValueError("invalid pagination")
    except ValueError:
        raise HousingApiError("housing response has invalid pagination metadata") from None
    rows = []
    for item in root.findall("body/items/item"):
        row = {}
        for element in item:
            field = element.tag
            if (field in row or list(element) or element.attrib
                    or field in METADATA_COLUMNS or len(field.encode("utf-8")) > 63
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field)):
                raise HousingApiError("housing item has an unsupported or duplicate field")
            row[field] = element.text if element.text is not None else ""
        try:
            matches = (row["sggCd"].strip() == code
                       and f'{int(row["dealYear"]):04d}{int(row["dealMonth"]):02d}' == period)
        except (KeyError, ValueError):
            matches = False
        if not matches:
            raise HousingApiError(f"housing item region/month mismatch code={code} period={period}")
        rows.append(row)
    return HousingPage(body, content_type, tuple(rows), total, number, size)


def fetch_page(
    spec: HousingSpec, params: dict[str, str], *, settings: Settings | None = None,
    timeout: float = 30, max_retries: int = 4, request_sleep_seconds: float = 0.05,
) -> HousingPage:
    key = unquote((settings or get_settings()).data_go_kr_api_key or "")
    if not key:
        raise HousingApiError("DATA_GO_KR_API_KEY is required for housing")
    url = spec.url + "?" + urlencode({"serviceKey": key, **params})
    for attempt in range(max_retries + 1):
        body, content_type = request_body(
            url, timeout=timeout, max_retries=max_retries,
            request_sleep_seconds=request_sleep_seconds,
        )
        try:
            return parse_page(body, content_type, code=params["LAWD_CD"], period=params["DEAL_YMD"])
        except HousingApiError as exc:
            if not exc.retryable or attempt == max_retries:
                raise
            LOGGER.warning("housing API retry source=%s period=%s code=%s attempt=%d",
                           spec.source_name, params["DEAL_YMD"], params["LAWD_CD"], attempt + 1)
            time.sleep(min(2 ** attempt, 30))
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class SpoolPage:
    path: Path
    params: dict[str, str]
    content_type: str
    sha256: str
    row_count: int


@dataclass(frozen=True)
class HousingSpool:
    pages: tuple[SpoolPage, ...]
    columns: tuple[str, ...]
    row_count: int
    profile_sha256: str


def spool_month(
    spec: HousingSpec, period: str, *, directory: Path, codes: Sequence[LawdCode],
    per_page: int = DEFAULT_PER_PAGE, page_fetcher: Callable = fetch_page,
    **fetch_options,
) -> HousingSpool:
    if not isinstance(per_page, int) or not 1 <= per_page <= 10000:
        raise ValueError("housing per_page must be between 1 and 10000")
    if not codes or len({code.api_code for code in codes}) != len(codes):
        raise HousingApiError("housing scopes must be nonempty and unique")
    pages = []
    fields = set(spec.fields)
    total_rows = 0
    for scope_index, code in enumerate(codes, start=1):
        count = None
        size = per_page
        page_no = 1
        fetched = 0
        while True:
            params = dict(LAWD_CD=code.api_code, DEAL_YMD=period,
                          pageNo=str(page_no), numOfRows=str(size))
            try:
                page = page_fetcher(spec, params, **fetch_options)
            except SourcePeriodUnavailable as exc:
                raise HousingApiError(
                    f"housing scope unavailable source={spec.source_name} period={period} code={code.api_code}"
                ) from exc
            if count is None:
                count, size = page.total_count, page.page_size
            expected = min(size, max(0, count - (page_no - 1) * size))
            if (page.page_no != page_no or page.page_size != size
                    or page.total_count != count or len(page.rows) != expected):
                raise HousingApiError(
                    f"incomplete housing page source={spec.source_name} period={period} "
                    f"code={code.api_code} page={page_no} expected_rows={expected} actual_rows={len(page.rows)}"
                )
            for row in page.rows:
                fields.update(row)
            path = directory / f"{len(pages) + 1:07d}.xml.gz"
            with gzip.open(path, "wb") as handle:
                handle.write(page.body)
            pages.append(SpoolPage(path, params, page.content_type,
                                   hashlib.sha256(page.body).hexdigest(), len(page.rows)))
            fetched += len(page.rows)
            if page_no >= max(1, math.ceil(count / size)):
                break
            page_no += 1
        if fetched != count:
            raise HousingApiError("housing scope row count mismatch")
        total_rows += fetched
        LOGGER.info("housing fetch source=%s period=%s scopes=%d/%d pages=%d rows=%d",
                    spec.source_name, period, scope_index, len(codes), len(pages), total_rows)
    if not total_rows:
        raise SourcePeriodUnavailable(f"{spec.source_name} period={period} has no published national rows")
    return HousingSpool(tuple(pages), tuple(sorted(fields)) + METADATA_COLUMNS,
                        total_rows, profile_hash(codes))


def empty_download(spec: HousingSpec, period: str, columns: tuple[str, ...]) -> SourcePeriodDownload:
    return SourcePeriodDownload(
        spec.source_name, spec.source_name_kor, "1613000", spec.service,
        spec.source_name, period, (), columns, (),
    )


def publish_spool(connection: Connection, spec: HousingSpec, period: str, spool: HousingSpool,
                  codes: Sequence[LawdCode], *, downloaded_at: str) -> None:
    download = empty_download(spec, period, spool.columns)
    raw_writer.ensure_raw_table(connection, spec.source_name, spool.columns)
    connection.execute(text(
        "ALTER TABLE raw_json.payloads ADD COLUMN IF NOT EXISTS response_body bytea, "
        "ADD COLUMN IF NOT EXISTS response_content_type text"
    ))
    raw_writer.delete_existing_source_period(connection, download)
    quoted = ", ".join(raw_writer.quote_identifier(column) for column in spool.columns)
    values = ", ".join(f":c{i}" for i in range(len(spool.columns)))
    insert_rows = text(f'INSERT INTO raw.{raw_writer.quote_identifier(spec.source_name)} ({quoted}) VALUES ({values})')
    inserted = 0
    for chunk_index, saved in enumerate(spool.pages, start=1):
        with gzip.open(saved.path, "rb") as handle:
            body = handle.read()
        if hashlib.sha256(body).hexdigest() != saved.sha256:
            raise HousingApiError("housing spool body checksum mismatch")
        page = parse_page(body, saved.content_type, code=saved.params["LAWD_CD"], period=period)
        if len(page.rows) != saved.row_count:
            raise HousingApiError("housing spool row count mismatch")
        envelope = dict(format="xml", body_sha256=saved.sha256, totalCount=page.total_count,
                        pageNo=page.page_no, numOfRows=page.page_size,
                        code_profile_sha256=spool.profile_sha256)
        if chunk_index == 1:
            envelope["code_profile"] = profile_snapshot(codes)
        connection.execute(text("""
            INSERT INTO raw_json.payloads (
                source_name, source_name_kor, source_org_id, source_table_id, raw_table,
                period, chunk_index, request_params, response_payload, row_count,
                response_body, response_content_type, downloaded_at
            ) VALUES (
                :source_name, :korean, '1613000', :service, :source_name,
                :period, :chunk_index, CAST(:params AS jsonb), CAST(:envelope AS jsonb), :row_count,
                :body, :content_type, :downloaded_at
            )
        """), dict(source_name=spec.source_name, korean=spec.source_name_kor, service=spec.service,
                   period=period, chunk_index=chunk_index, params=json.dumps(saved.params),
                   envelope=json.dumps([envelope], ensure_ascii=False), row_count=len(page.rows),
                   body=body, content_type=page.content_type, downloaded_at=downloaded_at))
        parameters = []
        for row_no, item in enumerate(page.rows, start=1):
            row = dict(item, period=period, request_lawd_cd=saved.params["LAWD_CD"],
                       request_page_no=str(page.page_no), response_row_no=str(row_no),
                       payload_chunk_index=str(chunk_index), code_profile_sha256=spool.profile_sha256,
                       downloaded_at=downloaded_at)
            # Absent field -> SQL NULL; present empty tag -> ''; whitespace stays intact.
            parameters.append({f"c{i}": row.get(column) for i, column in enumerate(spool.columns)})
        if parameters:
            connection.execute(insert_rows, parameters)
        inserted += len(page.rows)
    if inserted != spool.row_count:
        raise HousingApiError("housing publish row count mismatch")
    connection.execute(text(
        f'CREATE UNIQUE INDEX IF NOT EXISTS {raw_writer.quote_identifier(spec.source_name + "_page_row_idx")} '
        f'ON raw.{raw_writer.quote_identifier(spec.source_name)} '
        '(period, request_lawd_cd, request_page_no, response_row_no)'
    ))
    raw_writer.mark_source_period_success(connection, download, row_count=inserted)


def write_housing_source_period(
    source_name: str, period: str, *, engine: Engine | None = None, force: bool = False,
    per_page: int = DEFAULT_PER_PAGE, timeout: float = 30, max_retries: int = 4,
    request_sleep_seconds: float = 0.05, codes_path: Path = LAWD_CODES_PATH,
    catalog_guard: Callable | None = None, settings: Settings | None = None,
    now: datetime | None = None, page_fetcher: Callable | None = None,
) -> raw_writer.RawWriteResult:
    spec = SPECS[source_name]
    validate_period(period)
    db_engine = engine or get_engine()
    empty = empty_download(spec, period, spec.fields + METADATA_COLUMNS)
    if not force:
        with db_engine.connect() as connection:
            existing = (raw_writer.successful_row_count(connection, empty)
                        if raw_writer.table_exists(connection, "metadata", "download_status") else None)
        if existing is not None:
            return raw_writer.RawWriteResult(source_name, period, "skipped", existing)
    ensure_period_available(period, now=now)
    codes = load_lawd_codes(codes_path)
    (catalog_guard if catalog_guard is not None else HousingCatalogGuard())(
        codes, timeout=timeout, max_retries=max_retries,
    )
    with TemporaryDirectory(prefix="rbi-housing-") as directory:
        spool = spool_month(
            spec, period, directory=Path(directory), codes=codes, per_page=per_page,
            page_fetcher=page_fetcher or fetch_page, settings=settings, timeout=timeout,
            max_retries=max_retries, request_sleep_seconds=request_sleep_seconds,
        )
        downloaded_at = datetime.now(UTC).isoformat()
        # No HTTP occurs after entering this transaction.
        with db_engine.begin() as connection:
            raw_writer.create_writer_tables(connection)
            raw_writer.acquire_source_period_name_lock(connection, source_name, period)
            existing = raw_writer.successful_row_count(connection, empty)
            if existing is not None and not force:
                return raw_writer.RawWriteResult(source_name, period, "skipped", existing)
            publish_spool(connection, spec, period, spool, codes, downloaded_at=downloaded_at)
    LOGGER.info("housing publish committed source=%s period=%s scopes=%d pages=%d rows=%d",
                source_name, period, len(codes), len(spool.pages), spool.row_count)
    return raw_writer.RawWriteResult(source_name, period, "written", spool.row_count)
