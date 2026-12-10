from __future__ import annotations

import csv
import gzip
import json
import logging
import math
import random
import time
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, unquote
from urllib.request import Request, urlopen

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from rural_basic_income.config import Settings, get_settings
from rural_basic_income.db.connection import get_engine
from rural_basic_income.worker import raw_writer
from rural_basic_income.worker.download import (
    PayloadChunk,
    SourcePeriodDownload,
    SourcePeriodUnavailable,
)
from rural_basic_income.worker.periods import validate_period
from rural_basic_income.worker.sources.migration_od_schema import (
    AGE_RAW_COLUMNS,
    BASIC_RAW_COLUMNS,
    RAW_COLUMNS,
)

# Source: data.go.kr 행정안전부 지역별 인구이동 현황.
SOURCE_NAME = "migration_od"
SOURCE_NAME_KOR = "지역별 인구이동 현황"
SOURCE_ORG_ID = "1741000"
SOURCE_TABLE_ID = "ppltnDataStus"
RAW_TABLE = "migration_od"
MIGRATION_OD_URL = (
    "https://apis.data.go.kr/1741000/ppltnDataStus/selectPpltnDataStus"
)
PROJECT_ROOT = Path(__file__).resolve().parents[4]
SIDO_CODES_PATH = (
    PROJECT_ROOT
    / "src"
    / "rural_basic_income"
    / "worker"
    / "resources"
    / "migration_od_sido_codes.csv"
)
DEFAULT_PER_PAGE = 1_000
DEFAULT_PAGE_WORKERS = 1
DEFAULT_SCOPE_WORKERS = 1
DEFAULT_REQUEST_SLEEP_SECONDS = 0.05
RETRYABLE_HTTP_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
RETRYABLE_MESSAGE_MARKERS = (
    "too many",
    "rate limit",
    "ratelimit",
    "quota",
    "exceeded",
    "timeout",
    "timed out",
    "temporarily",
    "try again",
)
RETRYABLE_NETWORK_ERRORS = (
    TimeoutError,
    URLError,
    ConnectionResetError,
    BrokenPipeError,
    BadStatusLine,
    IncompleteRead,
    RemoteDisconnected,
)
LOGGER = logging.getLogger(__name__)


class MigrationOdApiKeyMissing(RuntimeError):
    """Raised when DATA_GO_KR_API_KEY is missing."""


class MigrationOdApiError(RuntimeError):
    """Raised when the migration OD API response violates the source contract."""


class MigrationOdIncompleteError(MigrationOdApiError):
    """A partially fetched month must fail, even if a later request is unavailable."""


@dataclass(frozen=True)
class SidoCode:
    api_code: str
    region_sido: str
    request_order: int

    @property
    def prefix(self) -> str:
        return self.api_code[:2]


@dataclass(frozen=True)
class MigrationOdPage:
    request_params: dict[str, str]
    payload: dict[str, Any]
    rows: tuple[dict[str, Any], ...]
    total_count: int
    result_code: str
    result_msg: str

    @property
    def nodata(self) -> bool:
        return self.result_code == "3"


def load_sido_codes(
    path: Path = SIDO_CODES_PATH,
    *,
    period: str,
) -> tuple[SidoCode, ...]:
    validated_period = validate_period(period)
    with path.open("r", encoding="utf-8-sig", newline="") as csv_file:
        rows = list(csv.DictReader(csv_file))

    required_columns = [
        "api_code",
        "region_sido",
        "request_order",
        "valid_from",
        "valid_to",
    ]
    if not rows:
        raise MigrationOdApiError(f"{path} must contain at least one sido code")
    if list(rows[0]) != required_columns:
        raise MigrationOdApiError(f"{path} must have columns {required_columns}")

    active_codes = []
    for row in rows:
        try:
            valid_from = validate_period(row["valid_from"].strip())
            valid_to = row["valid_to"].strip()
            if valid_to:
                validate_period(valid_to)
                if valid_to < valid_from:
                    raise ValueError("valid_to is before valid_from")
            code = SidoCode(
                api_code=row["api_code"].strip(),
                region_sido=row["region_sido"].strip(),
                request_order=int(row["request_order"]),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise MigrationOdApiError(f"invalid migration OD sido profile: {path}") from exc
        if (
            len(code.api_code) != 10
            or not code.api_code.isdigit()
            or not code.api_code.endswith("00000000")
            or not code.region_sido
            or code.request_order < 1
        ):
            raise MigrationOdApiError(f"invalid migration OD sido code: {code}")
        if valid_from <= validated_period and (
            not valid_to or validated_period <= valid_to
        ):
            active_codes.append(code)

    codes = tuple(sorted(active_codes, key=lambda item: item.request_order))
    expected_count = 17 if validated_period < "202607" else 16
    if len(codes) != expected_count:
        raise MigrationOdApiError(
            "migration OD incomplete sido profile: "
            f"period={validated_period} expected={expected_count} actual={len(codes)}"
        )
    if len({code.api_code for code in codes}) != len(codes):
        raise MigrationOdApiError("migration OD active sido codes must be unique")
    if len({code.request_order for code in codes}) != len(codes):
        raise MigrationOdApiError("migration OD active request orders must be unique")
    prefixes = {code.prefix for code in codes}
    if validated_period < "202607":
        valid_regions = {"29", "46"} <= prefixes and "12" not in prefixes
    else:
        valid_regions = "12" in prefixes and not ({"29", "46"} & prefixes)
    if not valid_regions:
        raise MigrationOdApiError(
            f"migration OD sido profile does not match reform period={validated_period}"
        )
    return codes


def validate_month_coverage(
    period: str,
    sido_codes: tuple[SidoCode, ...],
    scope_row_counts: Mapping[tuple[str, str], int],
) -> None:
    expected_scopes = {
        (destination.api_code, origin.api_code)
        for destination in sido_codes
        for origin in sido_codes
    }
    if set(scope_row_counts) != expected_scopes:
        raise MigrationOdIncompleteError(
            "migration OD did not complete every scope: "
            f"period={period} expected={len(expected_scopes)} "
            f"completed={len(scope_row_counts)}"
        )
    if not any(scope_row_counts.values()):
        raise SourcePeriodUnavailable(
            f"migration OD source returned no rows for every scope in {period}"
        )
    destinations = {d for (d, _), rows in scope_row_counts.items() if rows > 0}
    origins = {o for (_, o), rows in scope_row_counts.items() if rows > 0}
    missing_destinations = [
        f"{code.region_sido}({code.api_code})"
        for code in sido_codes if code.api_code not in destinations
    ]
    missing_origins = [
        f"{code.region_sido}({code.api_code})"
        for code in sido_codes if code.api_code not in origins
    ]
    if missing_destinations or missing_origins:
        raise MigrationOdIncompleteError(
            "migration OD incomplete month: "
            f"period={period} missing_destination_sidos={missing_destinations} "
            f"missing_origin_sidos={missing_origins}"
        )


def build_migration_od_url(
    params: Mapping[str, str],
    *,
    api_key: str | None = None,
    settings: Settings | None = None,
) -> str:
    resolved_api_key = api_key or (settings or get_settings()).data_go_kr_api_key
    if not resolved_api_key:
        raise MigrationOdApiKeyMissing("DATA_GO_KR_API_KEY is required")

    query = {
        "serviceKey": unquote(resolved_api_key),
        **params,
        "type": "json",
    }
    return f"{MIGRATION_OD_URL}?{urlencode(query)}"


def is_retryable_message(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in RETRYABLE_MESSAGE_MARKERS)


def retry_sleep_seconds(
    attempt_index: int,
    *,
    base_sleep_seconds: float,
    max_sleep_seconds: float,
) -> float:
    exponential_sleep = base_sleep_seconds * (2 ** attempt_index)
    jitter = random.uniform(0, base_sleep_seconds)
    return min(exponential_sleep + jitter, max_sleep_seconds)


def read_http_error_body(exc: HTTPError) -> str:
    try:
        return exc.read().decode("utf-8-sig", errors="replace")
    except Exception:
        return ""


def parse_response_head(payload: Mapping[str, Any]) -> dict[str, Any]:
    response = payload.get("Response")
    if not isinstance(response, Mapping):
        raise MigrationOdApiError("migration OD response missing Response object")
    head = response.get("head")
    if not isinstance(head, Mapping):
        raise MigrationOdApiError("migration OD response missing Response.head")
    return dict(head)


def parse_response_items(payload: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    response = payload.get("Response")
    if not isinstance(response, Mapping):
        raise MigrationOdApiError("migration OD response missing Response object")

    items = response.get("items")
    if items in ("", None):
        return ()
    if not isinstance(items, Mapping):
        raise MigrationOdApiError("migration OD Response.items was not an object")

    item = items.get("item")
    if item in ("", None):
        return ()
    if isinstance(item, list):
        return tuple(dict(row) for row in item)
    if isinstance(item, Mapping):
        return (dict(item),)
    raise MigrationOdApiError(
        f"migration OD Response.items.item had unexpected type: {type(item)}"
    )


def fetch_json_payload(
    params: Mapping[str, str],
    *,
    timeout: float = 30,
    max_retries: int = 5,
    base_retry_sleep_seconds: float = 1,
    max_retry_sleep_seconds: float = 60,
) -> dict[str, Any]:
    url = build_migration_od_url(params)
    request = Request(
        url,
        headers={"User-Agent": "rural-basic-income/0.3.1"},
    )

    for attempt_index in range(max_retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                response_text = response.read().decode(
                    "utf-8-sig",
                    errors="replace",
                )
        except HTTPError as exc:
            response_text = read_http_error_body(exc)
            should_retry = (
                exc.code in RETRYABLE_HTTP_STATUS_CODES
                or is_retryable_message(response_text)
            )
            if should_retry and attempt_index < max_retries:
                time.sleep(
                    retry_sleep_seconds(
                        attempt_index,
                        base_sleep_seconds=base_retry_sleep_seconds,
                        max_sleep_seconds=max_retry_sleep_seconds,
                    )
                )
                continue
            message = f"migration OD request failed with HTTP {exc.code}"
            if response_text:
                message = f"{message}: {response_text[:300]}"
            raise SourcePeriodUnavailable(message) from exc
        except RETRYABLE_NETWORK_ERRORS as exc:
            if attempt_index < max_retries:
                LOGGER.warning(
                    "migration OD request retryable network error attempt=%d/%d "
                    "error=%s",
                    attempt_index + 1,
                    max_retries + 1,
                    exc,
                )
                time.sleep(
                    retry_sleep_seconds(
                        attempt_index,
                        base_sleep_seconds=base_retry_sleep_seconds,
                        max_sleep_seconds=max_retry_sleep_seconds,
                    )
                )
                continue
            raise SourcePeriodUnavailable(
                f"migration OD request failed after retries: {exc}"
            ) from exc

        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError as exc:
            if is_retryable_message(response_text) and attempt_index < max_retries:
                LOGGER.warning(
                    "migration OD request retryable non-JSON response "
                    "attempt=%d/%d body=%s",
                    attempt_index + 1,
                    max_retries + 1,
                    response_text[:200],
                )
                time.sleep(
                    retry_sleep_seconds(
                        attempt_index,
                        base_sleep_seconds=base_retry_sleep_seconds,
                        max_sleep_seconds=max_retry_sleep_seconds,
                    )
                )
                continue
            raise SourcePeriodUnavailable(
                "migration OD response was not valid JSON: "
                f"{response_text[:300]}"
            ) from exc

        if not isinstance(payload, dict):
            raise MigrationOdApiError("migration OD response JSON was not an object")
        return payload

    raise SourcePeriodUnavailable("migration OD request failed after retry attempts")


def make_page_params(
    period: str,
    *,
    destination_code: str,
    origin_code: str,
    page: int,
    per_page: int,
) -> dict[str, str]:
    if page < 1:
        raise ValueError("page must be at least 1")
    if per_page < 1:
        raise ValueError("per_page must be at least 1")
    validated_period = validate_period(period)
    return {
        "pageNo": str(page),
        "numOfRows": str(per_page),
        "srchFrYm": validated_period,
        "srchToYm": validated_period,
        "mvinAdmmCd": destination_code,
        "mvtAdmmCd": origin_code,
    }


def normalize_result_code(value: Any) -> str:
    return "" if value is None else str(value)


def fetch_migration_od_page(
    period: str,
    *,
    destination_code: str,
    origin_code: str,
    page: int = 1,
    per_page: int = DEFAULT_PER_PAGE,
    timeout: float = 30,
    max_retries: int = 5,
) -> MigrationOdPage:
    params = make_page_params(
        period,
        destination_code=destination_code,
        origin_code=origin_code,
        page=page,
        per_page=per_page,
    )
    payload = fetch_json_payload(
        params,
        timeout=timeout,
        max_retries=max_retries,
    )
    return parse_migration_od_page(params, payload)


def parse_migration_od_page(
    params: dict[str, str],
    payload: dict[str, Any],
) -> MigrationOdPage:
    head = parse_response_head(payload)
    result_code = normalize_result_code(head.get("resultCode"))
    result_msg = str(head.get("resultMsg") or "")

    if result_code == "3":
        rows = parse_response_items(payload)
        if rows or str(head.get("totalCount", "0")) != "0":
            raise MigrationOdIncompleteError("migration OD inconsistent NODATA response")
        return MigrationOdPage(
            request_params=params,
            payload=payload,
            rows=(),
            total_count=0,
            result_code=result_code,
            result_msg=result_msg,
        )
    if result_code != "0":
        message = f"migration OD API rejected request: {result_code} {result_msg}"
        if result_code == "11":
            raise MigrationOdApiError(message)
        raise SourcePeriodUnavailable(message)

    rows = parse_response_items(payload)
    try:
        total_count = int(head["totalCount"])
        if total_count < 0:
            raise ValueError("negative totalCount")
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrationOdIncompleteError("migration OD invalid totalCount") from exc
    return MigrationOdPage(
        request_params=params,
        payload=payload,
        rows=rows,
        total_count=total_count,
        result_code=result_code,
        result_msg=result_msg,
    )


def payload_chunk_for_page(page: MigrationOdPage) -> PayloadChunk:
    envelope = {
        "head": parse_response_head(page.payload),
        "items": [dict(row) for row in page.rows],
    }
    return PayloadChunk(
        request_params=page.request_params,
        response_payload=(envelope,),
    )


def code_matches_scope(row_code: Any, scope_code: str) -> bool:
    code_text = str(row_code or "")
    return len(code_text) == 10 and code_text.startswith(scope_code[:2])


def validate_raw_row(
    row: Mapping[str, Any],
    *,
    period: str,
    destination_code: str,
    origin_code: str,
) -> None:
    if str(row.get("statsYm") or "") != period:
        raise MigrationOdApiError(
            "migration OD row period mismatch: "
            f"expected={period} actual={row.get('statsYm')}"
        )
    if not code_matches_scope(row.get("mvinAdmmCd"), destination_code):
        raise MigrationOdApiError(
            "migration OD destination code outside requested scope: "
            f"scope={destination_code} row={row.get('mvinAdmmCd')}"
        )
    if not code_matches_scope(row.get("mvtAdmmCd"), origin_code):
        raise MigrationOdApiError(
            "migration OD origin code outside requested scope: "
            f"scope={origin_code} row={row.get('mvtAdmmCd')}"
        )


def rows_to_raw_rows(
    rows: list[Mapping[str, Any]],
    *,
    downloaded_at: str | None = None,
) -> tuple[dict[str, str], ...]:
    resolved_downloaded_at = downloaded_at or datetime.now(UTC).isoformat()
    raw_rows = []
    for row in rows:
        raw_row = {
            column: "" if row.get(column) is None else str(row.get(column))
            for column in RAW_COLUMNS
            if column != "downloaded_at"
        }
        raw_row["downloaded_at"] = resolved_downloaded_at
        raw_rows.append(raw_row)
    return tuple(raw_rows)


def make_empty_download(period: str) -> SourcePeriodDownload:
    validated_period = validate_period(period)
    return SourcePeriodDownload(
        source_name=SOURCE_NAME,
        source_name_kor=SOURCE_NAME_KOR,
        source_org_id=SOURCE_ORG_ID,
        source_table_id=SOURCE_TABLE_ID,
        raw_table=RAW_TABLE,
        period=validated_period,
        payload_chunks=(),
        raw_columns=RAW_COLUMNS,
        raw_rows=(),
    )


def raw_row_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("statsYm") or ""),
        str(row.get("mvinAdmmCd") or ""),
        str(row.get("mvtAdmmCd") or ""),
    )


def validate_scope_page_rows(
    rows: tuple[dict[str, Any], ...],
    *,
    period: str,
    destination_code: str,
    origin_code: str,
    seen_keys: set[tuple[str, str, str]],
) -> None:
    for row in rows:
        validate_raw_row(
            row,
            period=period,
            destination_code=destination_code,
            origin_code=origin_code,
        )
        row_key = raw_row_key(row)
        if row_key in seen_keys:
            raise MigrationOdApiError(
                "migration OD duplicate row key across pages/scopes: "
                f"{row_key}"
            )
        seen_keys.add(row_key)


def insert_payload_page(
    connection: Connection,
    *,
    period: str,
    chunk_index: int,
    page: MigrationOdPage,
) -> None:
    chunk = payload_chunk_for_page(page)
    connection.execute(
        text(
            """
            INSERT INTO raw_json.payloads (
                source_name,
                source_name_kor,
                source_org_id,
                source_table_id,
                raw_table,
                period,
                chunk_index,
                request_params,
                response_payload,
                row_count
            )
            VALUES (
                :source_name,
                :source_name_kor,
                :source_org_id,
                :source_table_id,
                :raw_table,
                :period,
                :chunk_index,
                CAST(:request_params AS jsonb),
                CAST(:response_payload AS jsonb),
                :row_count
            )
            """
        ),
        {
            "source_name": SOURCE_NAME,
            "source_name_kor": SOURCE_NAME_KOR,
            "source_org_id": SOURCE_ORG_ID,
            "source_table_id": SOURCE_TABLE_ID,
            "raw_table": RAW_TABLE,
            "period": period,
            "chunk_index": chunk_index,
            "request_params": json.dumps(
                dict(chunk.request_params),
                ensure_ascii=False,
            ),
            "response_payload": json.dumps(
                [dict(row) for row in chunk.response_payload],
                ensure_ascii=False,
            ),
            "row_count": chunk.row_count,
        },
    )


def insert_raw_page_rows(
    connection: Connection,
    *,
    period: str,
    rows: tuple[dict[str, Any], ...],
    downloaded_at: str,
) -> None:
    if not rows:
        return
    page_download = SourcePeriodDownload(
        source_name=SOURCE_NAME,
        source_name_kor=SOURCE_NAME_KOR,
        source_org_id=SOURCE_ORG_ID,
        source_table_id=SOURCE_TABLE_ID,
        raw_table=RAW_TABLE,
        period=period,
        payload_chunks=(),
        raw_columns=RAW_COLUMNS,
        raw_rows=rows_to_raw_rows(list(rows), downloaded_at=downloaded_at),
    )
    raw_writer.insert_raw_rows(connection, page_download)


def mark_migration_od_period_success(
    connection: Connection,
    *,
    period: str,
    row_count: int,
) -> None:
    connection.execute(
        text(
            """
            INSERT INTO metadata.download_status (
                source_name,
                source_name_kor,
                source_table_id,
                period,
                status,
                row_count,
                error_message
            )
            VALUES (
                :source_name,
                :source_name_kor,
                :source_table_id,
                :period,
                :status,
                :row_count,
                NULL
            )
            ON CONFLICT (source_name, period)
            DO UPDATE SET
                source_name_kor = EXCLUDED.source_name_kor,
                source_table_id = EXCLUDED.source_table_id,
                status = EXCLUDED.status,
                row_count = EXCLUDED.row_count,
                downloaded_at = CURRENT_TIMESTAMP,
                error_message = NULL
            """
        ),
        {
            "source_name": SOURCE_NAME,
            "source_name_kor": SOURCE_NAME_KOR,
            "source_table_id": SOURCE_TABLE_ID,
            "period": period,
            "status": raw_writer.DOWNLOAD_STATUS_OK,
            "row_count": row_count,
        },
    )


def validate_page_sequence(
    page: MigrationOdPage,
    *,
    page_number: int,
    total_count: int,
    page_size: int,
) -> None:
    head = parse_response_head(page.payload)
    try:
        actual_page = int(head["pageNo"])
        actual_size = int(head["numOfRows"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrationOdIncompleteError("migration OD invalid pagination metadata") from exc
    if page.nodata and page_number > 1:
        raise MigrationOdIncompleteError(
            "migration OD returned NODATA after a successful first page"
        )
    if (
        actual_page != page_number
        or actual_size != page_size
        or page.total_count != total_count
    ):
        raise MigrationOdIncompleteError(
            "migration OD pagination changed: "
            f"request={page.request_params} expected_page={page_number} "
            f"expected_total={total_count} actual_total={page.total_count} "
            f"expected_page_size={page_size} actual_head={head}"
        )
    expected_rows = min(page_size, max(0, total_count - (page_number - 1) * page_size))
    if len(page.rows) != expected_rows:
        raise MigrationOdIncompleteError(
            "migration OD page row count mismatch: "
            f"request={page.request_params} expected={expected_rows} actual={len(page.rows)}"
        )


def iter_scope_pages(
    period: str,
    *,
    destination: SidoCode,
    origin: SidoCode,
    per_page: int = DEFAULT_PER_PAGE,
    page_workers: int = DEFAULT_PAGE_WORKERS,
    timeout: float = 30,
    max_retries: int = 5,
    request_sleep_seconds: float = DEFAULT_REQUEST_SLEEP_SECONDS,
) -> Iterator[MigrationOdPage]:
    if page_workers < 1:
        raise ValueError("page_workers must be at least 1")
    first_page = fetch_migration_od_page(
        period,
        destination_code=destination.api_code,
        origin_code=origin.api_code,
        per_page=per_page,
        timeout=timeout,
        max_retries=max_retries,
    )
    try:
        page_size = int(parse_response_head(first_page.payload)["numOfRows"])
        if page_size < 1:
            raise ValueError("nonpositive page size")
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrationOdIncompleteError("migration OD invalid page size") from exc
    validate_page_sequence(
        first_page,
        page_number=1,
        total_count=first_page.total_count,
        page_size=page_size,
    )
    seen_keys: set[tuple[str, str, str]] = set()
    validate_scope_page_rows(
        first_page.rows,
        period=period,
        destination_code=destination.api_code,
        origin_code=origin.api_code,
        seen_keys=seen_keys,
    )
    yield first_page
    if first_page.nodata:
        return

    total_pages = max(1, math.ceil(first_page.total_count / page_size))
    LOGGER.info(
        "migration OD scope period=%s destination=%s origin=%s rows=%d pages=%d",
        period,
        destination.region_sido,
        origin.region_sido,
        first_page.total_count,
        total_pages,
    )

    def fetch_remaining_page(page_number: int) -> MigrationOdPage:
        try:
            return fetch_migration_od_page(
                period,
                destination_code=destination.api_code,
                origin_code=origin.api_code,
                page=page_number,
                per_page=per_page,
                timeout=timeout,
                max_retries=max_retries,
            )
        except SourcePeriodUnavailable as exc:
            raise MigrationOdIncompleteError(
                "migration OD incomplete scope: "
                f"period={period} destination={destination.api_code} "
                f"origin={origin.api_code} page={page_number}: {exc}"
            ) from exc

    # Keep only a bounded batch of responses in memory, including in the
    # optional parallel downloader. The CLI spool uses one page at a time.
    workers = min(page_workers, max(1, total_pages - 1))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for start in range(2, total_pages + 1, workers):
            if request_sleep_seconds > 0:
                time.sleep(request_sleep_seconds)
            numbers = range(start, min(start + workers, total_pages + 1))
            if workers == 1:
                pages = [fetch_remaining_page(start)]
            else:
                pages = list(executor.map(fetch_remaining_page, numbers))
            for page_number, page in zip(numbers, pages):
                validate_page_sequence(
                    page,
                    page_number=page_number,
                    total_count=first_page.total_count,
                    page_size=page_size,
                )
                validate_scope_page_rows(
                    page.rows,
                    period=period,
                    destination_code=destination.api_code,
                    origin_code=origin.api_code,
                    seen_keys=seen_keys,
                )
                LOGGER.info(
                    "migration OD page fetched period=%s destination=%s origin=%s "
                    "page=%d/%d rows=%d",
                    period, destination.region_sido, origin.region_sido,
                    page_number, total_pages, len(page.rows),
                )
                yield page


@dataclass(frozen=True)
class MigrationOdSpool:
    page_paths: tuple[Path, ...]
    row_count: int


def spool_migration_od(
    period: str,
    *,
    sido_codes: tuple[SidoCode, ...],
    directory: Path,
    per_page: int,
    timeout: float,
    max_retries: int,
    request_sleep_seconds: float,
) -> MigrationOdSpool:
    paths = []
    scope_row_counts: dict[tuple[str, str], int] = {}
    row_count = 0
    for destination in sido_codes:
        for origin in sido_codes:
            scope_rows = 0
            try:
                for page in iter_scope_pages(
                    period,
                    destination=destination,
                    origin=origin,
                    per_page=per_page,
                    timeout=timeout,
                    max_retries=max_retries,
                    request_sleep_seconds=request_sleep_seconds,
                ):
                    path = directory / f"{len(paths) + 1:05d}.json.gz"
                    with gzip.open(path, "wt", encoding="utf-8", compresslevel=3) as output:
                        json.dump(
                            {"request_params": page.request_params, "payload": page.payload},
                            output,
                            ensure_ascii=False,
                        )
                    paths.append(path)
                    scope_rows += len(page.rows)
                    row_count += len(page.rows)
            except SourcePeriodUnavailable as exc:
                if row_count:
                    raise MigrationOdIncompleteError(
                        "migration OD incomplete month: "
                        f"period={period} destination={destination.api_code} "
                        f"origin={origin.api_code}: {exc}"
                    ) from exc
                raise
            scope_row_counts[(destination.api_code, origin.api_code)] = scope_rows
            LOGGER.info(
                "migration OD scope fetched period=%s destination=%s origin=%s "
                "rows=%d completed=%d/%d",
                period, destination.region_sido, origin.region_sido, scope_rows,
                len(scope_row_counts), len(sido_codes) ** 2,
            )
    validate_month_coverage(period, sido_codes, scope_row_counts)
    return MigrationOdSpool(tuple(paths), row_count)


def write_migration_od_source_period(
    period: str,
    *,
    engine: Engine | None = None,
    force: bool = False,
    per_page: int = DEFAULT_PER_PAGE,
    page_workers: int | None = None,
    scope_workers: int | None = None,
    request_sleep_seconds: float = DEFAULT_REQUEST_SLEEP_SECONDS,
    timeout: float = 30,
    max_retries: int = 5,
    sido_codes_path: Path = SIDO_CODES_PATH,
) -> raw_writer.RawWriteResult:
    validated_period = validate_period(period)
    db_engine = engine or get_engine()
    sido_codes = load_sido_codes(sido_codes_path, period=validated_period)
    empty_download = make_empty_download(validated_period)
    if not force:
        # This is a read-only preflight. Recheck under the publish lock below
        # in case another writer completes this month while we download.
        with db_engine.connect() as connection:
            existing = (
                raw_writer.successful_row_count(connection, empty_download)
                if raw_writer.table_exists(connection, "metadata", "download_status")
                else None
            )
        if existing is not None:
            return raw_writer.RawWriteResult(SOURCE_NAME, validated_period, "skipped", existing)

    if page_workers not in (None, 1) or scope_workers not in (None, 1):
        LOGGER.warning(
            "migration OD CLI spool uses sequential requests for memory safety "
            "page_workers=%s scope_workers=%s", page_workers, scope_workers,
        )
    downloaded_at = datetime.now(UTC).isoformat()
    with TemporaryDirectory(prefix="rbi-migration-od-") as directory:
        spool = spool_migration_od(
            validated_period,
            sido_codes=sido_codes,
            directory=Path(directory),
            per_page=per_page,
            timeout=timeout,
            max_retries=max_retries,
            request_sleep_seconds=request_sleep_seconds,
        )
        LOGGER.info(
            "migration OD fetch complete period=%s scopes=%d pages=%d rows=%d",
            validated_period, len(sido_codes) ** 2, len(spool.page_paths), spool.row_count,
        )
        # All network calls and completeness checks finish before any write
        # transaction. Raw JSON, raw rows and status are published together.
        with db_engine.begin() as connection:
            raw_writer.create_writer_tables(connection)
            raw_writer.acquire_source_period_name_lock(
                connection, SOURCE_NAME, validated_period,
            )
            existing = raw_writer.successful_row_count(connection, empty_download)
            if existing is not None and not force:
                return raw_writer.RawWriteResult(
                    SOURCE_NAME, validated_period, "skipped", existing,
                )
            raw_writer.ensure_raw_table(connection, RAW_TABLE, RAW_COLUMNS)
            if force:
                raw_writer.delete_existing_source_period(connection, empty_download)
            inserted_rows = 0
            for chunk_index, path in enumerate(spool.page_paths, start=1):
                with gzip.open(path, "rt", encoding="utf-8") as source:
                    saved_page = json.load(source)
                page = parse_migration_od_page(
                    saved_page["request_params"], saved_page["payload"],
                )
                insert_payload_page(
                    connection, period=validated_period, chunk_index=chunk_index, page=page,
                )
                insert_raw_page_rows(
                    connection, period=validated_period, rows=page.rows,
                    downloaded_at=downloaded_at,
                )
                inserted_rows += len(page.rows)
            if inserted_rows != spool.row_count:
                raise MigrationOdIncompleteError(
                    f"migration OD spool row count mismatch in {validated_period}"
                )
            mark_migration_od_period_success(
                connection, period=validated_period, row_count=inserted_rows,
            )
    LOGGER.info(
        "migration OD publish committed period=%s rows=%d", validated_period, inserted_rows,
    )
    return raw_writer.RawWriteResult(SOURCE_NAME, validated_period, "written", inserted_rows)


def fetch_scope_pages(
    period: str,
    *,
    destination: SidoCode,
    origin: SidoCode,
    per_page: int = DEFAULT_PER_PAGE,
    page_workers: int = DEFAULT_PAGE_WORKERS,
    timeout: float = 30,
    max_retries: int = 5,
    request_sleep_seconds: float = DEFAULT_REQUEST_SLEEP_SECONDS,
) -> tuple[list[PayloadChunk], list[dict[str, Any]], bool]:
    chunks = []
    rows = []
    nodata = False
    for page in iter_scope_pages(
        period, destination=destination, origin=origin, per_page=per_page,
        page_workers=page_workers, timeout=timeout, max_retries=max_retries,
        request_sleep_seconds=request_sleep_seconds,
    ):
        chunks.append(payload_chunk_for_page(page))
        rows.extend(page.rows)
        nodata = page.nodata
    return chunks, rows, nodata


def download_migration_od(
    period: str,
    *,
    per_page: int = DEFAULT_PER_PAGE,
    page_workers: int = DEFAULT_PAGE_WORKERS,
    scope_workers: int = DEFAULT_SCOPE_WORKERS,
    request_sleep_seconds: float = DEFAULT_REQUEST_SLEEP_SECONDS,
    timeout: float = 30,
    max_retries: int = 5,
    sido_codes_path: Path = SIDO_CODES_PATH,
) -> SourcePeriodDownload:
    validated_period = validate_period(period)
    if scope_workers < 1:
        raise ValueError("scope_workers must be at least 1")
    sido_codes = load_sido_codes(sido_codes_path, period=validated_period)
    all_chunks: list[PayloadChunk] = []
    all_rows: list[dict[str, Any]] = []
    nodata_scope_count = 0
    completed_scope_count = 0
    scopes = [
        (scope_index, destination, origin)
        for scope_index, (destination, origin) in enumerate(
            (destination, origin)
            for destination in sido_codes
            for origin in sido_codes
        )
    ]

    LOGGER.info(
        "migration OD fetch month start period=%s scopes=%d per_page=%d "
        "page_workers=%d scope_workers=%d",
        validated_period,
        len(scopes),
        per_page,
        page_workers,
        scope_workers,
    )

    def fetch_scope(
        scope_index: int,
        destination: SidoCode,
        origin: SidoCode,
    ) -> tuple[int, list[PayloadChunk], list[dict[str, Any]], bool]:
        chunks, rows, nodata = fetch_scope_pages(
            validated_period,
            destination=destination,
            origin=origin,
            per_page=per_page,
            page_workers=page_workers,
            timeout=timeout,
            max_retries=max_retries,
            request_sleep_seconds=request_sleep_seconds,
        )
        return scope_index, chunks, rows, nodata

    effective_scope_workers = min(scope_workers, len(scopes))
    scope_results = []
    unavailable_errors = []
    if effective_scope_workers <= 1:
        for scope_index, destination, origin in scopes:
            try:
                scope_results.append(fetch_scope(scope_index, destination, origin))
            except SourcePeriodUnavailable as exc:
                unavailable_errors.append(exc)
                break
    else:
        with ThreadPoolExecutor(max_workers=effective_scope_workers) as executor:
            futures = [
                executor.submit(fetch_scope, scope_index, destination, origin)
                for scope_index, destination, origin in scopes
            ]
            for future in as_completed(futures):
                try:
                    scope_results.append(future.result())
                except SourcePeriodUnavailable as exc:
                    unavailable_errors.append(exc)

    if unavailable_errors:
        if any(rows for _, _, rows, _ in scope_results):
            raise MigrationOdIncompleteError(
                "migration OD incomplete month: "
                f"period={validated_period}: {unavailable_errors[0]}"
            ) from unavailable_errors[0]
        raise unavailable_errors[0]

    scope_row_counts = {}
    for scope_index, chunks, rows, nodata in sorted(
        scope_results,
        key=lambda item: item[0],
    ):
        completed_scope_count += 1
        if nodata:
            nodata_scope_count += 1
        all_chunks.extend(chunks)
        all_rows.extend(rows)
        _, destination, origin = scopes[scope_index]
        scope_row_counts[(destination.api_code, origin.api_code)] = len(rows)

    validate_month_coverage(validated_period, sido_codes, scope_row_counts)

    raw_rows = rows_to_raw_rows(all_rows)
    LOGGER.info(
        "migration OD fetch month complete period=%s scopes=%d nodata_scopes=%d "
        "payload_chunks=%d raw_rows=%d",
        validated_period,
        completed_scope_count,
        nodata_scope_count,
        len(all_chunks),
        len(raw_rows),
    )
    return SourcePeriodDownload(
        source_name=SOURCE_NAME,
        source_name_kor=SOURCE_NAME_KOR,
        source_org_id=SOURCE_ORG_ID,
        source_table_id=SOURCE_TABLE_ID,
        raw_table=RAW_TABLE,
        period=validated_period,
        payload_chunks=tuple(all_chunks),
        raw_columns=RAW_COLUMNS,
        raw_rows=raw_rows,
    )
