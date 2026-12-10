from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, unquote
from urllib.request import Request, urlopen

from rural_basic_income.config import Settings, get_settings
from rural_basic_income.worker.download import (
    PayloadChunk,
    SourcePeriodDownload,
    SourcePeriodUnavailable,
)
from rural_basic_income.worker.periods import next_month_period, validate_period

# Source: data.go.kr 한국조폐공사 지역사랑상품권 결제정보.
SOURCE_NAME = "local_currency"
SOURCE_NAME_KOR = "지역사랑상품권 결제정보"
SOURCE_ORG_ID = "B190001"
SOURCE_TABLE_ID = "localGiftsPaymentV3/paymentsV3"
RAW_TABLE = "local_currency"
LOCAL_CURRENCY_PAYMENTS_URL = (
    "https://apis.data.go.kr/B190001/localGiftsPaymentV3/paymentsV3"
)
DEFAULT_PER_PAGE = 10_000
KOREA_TIMEZONE = timezone(timedelta(hours=9), name="KST")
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
RAW_COLUMNS = (
    "crtr_ym",
    "usage_rgn_cd",
    "emd_cd",
    "emd_nm",
    "card_use_amt",
    "mbl_use_amt",
    "mbl_user_cnt",
    "par_ag",
    "par_gend",
    "stlm_amt",
    "stlm_nocs",
    "downloaded_at",
)
LOGGER = logging.getLogger(__name__)


class DataGoKrApiKeyMissing(RuntimeError):
    """Raised when a data.go.kr API request is attempted without an API key."""


class DataGoKrApiError(RuntimeError):
    """Raised when data.go.kr returns an unusable response."""


class LocalCurrencyIncompleteError(DataGoKrApiError):
    """Raised when a monthly response cannot be published in full."""


def local_currency_available_from(period: str) -> datetime:
    """Project collection policy, not a provider guarantee of finality."""
    next_period = next_month_period(period)
    return datetime(
        int(next_period[:4]), int(next_period[4:6]), 5, tzinfo=KOREA_TIMEZONE,
    )


def ensure_local_currency_period_available(
    period: str, *, now: datetime | None = None,
) -> None:
    available_from = local_currency_available_from(period)
    current_time = now if now is not None else datetime.now(KOREA_TIMEZONE)
    if current_time.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if current_time < available_from:
        raise SourcePeriodUnavailable(
            f"local_currency period={period} collection deferred until "
            f"{available_from.isoformat()} (next month, day 5 KST)"
        )


def data_go_kr_unavailable_message(payload: Mapping[str, Any]) -> str | None:
    response_header = payload.get("response", {}).get("header", {})
    code = (
        response_header.get("resultCode")
        or payload.get("resultCode")
        or payload.get("code")
        or payload.get("errorCode")
    )
    message = (
        response_header.get("resultMsg")
        or payload.get("resultMsg")
        or payload.get("message")
        or payload.get("errorMessage")
        or payload.get("msg")
        or ""
    )
    code_text = "" if code is None else str(code)
    message_text = str(message)
    lowered_message = message_text.lower()
    if (
        "no data" in lowered_message
        or "데이터가 존재하지" in message_text
        or "자료가 없습니다" in message_text
    ):
        details = " ".join(part for part in (code_text, message_text) if part)
        return f"data.go.kr data unavailable: {details}".strip()
    return None


def build_data_go_kr_url(
    base_url: str,
    params: Mapping[str, str],
    *,
    api_key: str | None = None,
    settings: Settings | None = None,
) -> str:
    resolved_api_key = api_key or (settings or get_settings()).data_go_kr_api_key
    if not resolved_api_key:
        raise DataGoKrApiKeyMissing("DATA_GO_KR_API_KEY is required")

    query = {
        "serviceKey": unquote(resolved_api_key),
        **params,
        "returnType": "JSON",
    }
    return f"{base_url}?{urlencode(query)}"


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


def validate_payload(payload: Mapping[str, Any]) -> None:
    unavailable_message = data_go_kr_unavailable_message(payload)
    if unavailable_message:
        raise SourcePeriodUnavailable(unavailable_message)

    response_header = payload.get("response", {}).get("header", {})
    result_code = response_header.get("resultCode")
    if result_code is not None and str(result_code) not in {"0", "00", "200"}:
        result_msg = response_header.get("resultMsg")
        raise DataGoKrApiError(
            f"data.go.kr rejected request: {result_code} {result_msg}"
        )

    for code_key in ("resultCode", "code", "errorCode"):
        code_value = payload.get(code_key)
        if code_value is None or str(code_value) in {"0", "00", "200"}:
            continue
        message = (
            payload.get("resultMsg")
            or payload.get("message")
            or payload.get("errorMessage")
            or payload.get("msg")
        )
        raise DataGoKrApiError(
            f"data.go.kr rejected request: {code_value} {message}"
        )

    success_keys = {"currentCount", "data", "matchCount", "page", "perPage", "totalCount"}
    if not success_keys.intersection(payload):
        raise DataGoKrApiError("Unexpected data.go.kr payload: missing page fields")


def normalize_data_rows(data: Any) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, list):
        if not all(isinstance(row, Mapping) for row in data):
            raise LocalCurrencyIncompleteError("data contains a non-object row")
        return [dict(row) for row in data]
    if isinstance(data, dict):
        return [dict(data)]
    raise LocalCurrencyIncompleteError(f"Unexpected data field type: {type(data)}")


def fetch_json_payload(
    base_url: str,
    params: Mapping[str, str],
    *,
    timeout: float = 30,
    max_retries: int = 5,
    base_retry_sleep_seconds: float = 1,
    max_retry_sleep_seconds: float = 60,
) -> dict[str, Any]:
    url = build_data_go_kr_url(base_url, params)
    request = Request(
        url,
        headers={"User-Agent": "rural-basic-income/0.2.0"},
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
            message = f"data.go.kr request failed with HTTP {exc.code}"
            raise DataGoKrApiError(message) from exc
        except (TimeoutError, URLError) as exc:
            if attempt_index < max_retries:
                time.sleep(
                    retry_sleep_seconds(
                        attempt_index,
                        base_sleep_seconds=base_retry_sleep_seconds,
                        max_sleep_seconds=max_retry_sleep_seconds,
                    )
                )
                continue
            raise DataGoKrApiError("data.go.kr request failed") from exc

        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError as exc:
            if is_retryable_message(response_text) and attempt_index < max_retries:
                time.sleep(
                    retry_sleep_seconds(
                        attempt_index,
                        base_sleep_seconds=base_retry_sleep_seconds,
                        max_sleep_seconds=max_retry_sleep_seconds,
                    )
                )
                continue
            raise DataGoKrApiError("data.go.kr response was not valid JSON") from exc

        if not isinstance(payload, dict):
            raise DataGoKrApiError("data.go.kr response JSON was not an object")

        validate_payload(payload)
        return payload

    raise DataGoKrApiError("data.go.kr request failed after retry attempts")


def make_page_params(
    period: str,
    *,
    page: int,
    per_page: int,
    usage_region_code: str | None = None,
) -> dict[str, str]:
    if page < 1:
        raise ValueError("page must be at least 1")
    if per_page < 1:
        raise ValueError("per_page must be at least 1")

    validated_period = validate_period(period)
    params = {
        "page": str(page),
        "perPage": str(per_page),
        "cond[crtr_ym::GTE]": validated_period,
        "cond[crtr_ym::LTE]": validated_period,
    }
    if usage_region_code is not None:
        params["cond[usage_rgn_cd::EQ]"] = usage_region_code
    return params


def fetch_local_currency_page(
    period: str,
    *,
    page: int = 1,
    per_page: int = DEFAULT_PER_PAGE,
    usage_region_code: str | None = None,
    timeout: float = 30,
    max_retries: int = 5,
) -> tuple[dict[str, str], dict[str, Any]]:
    params = make_page_params(
        period,
        page=page,
        per_page=per_page,
        usage_region_code=usage_region_code,
    )
    payload = fetch_json_payload(
        LOCAL_CURRENCY_PAYMENTS_URL,
        params,
        timeout=timeout,
        max_retries=max_retries,
    )
    return params, payload


def get_match_count(payload: Mapping[str, Any]) -> int:
    # totalCount covers all months; even matchCount=0 must not fall back to it.
    return page_integer(payload, "matchCount")


def page_integer(payload: Mapping[str, Any], field: str, *, minimum: int = 0) -> int:
    value = payload.get(field)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, str))
        or not str(value).strip().isdigit()
        or int(value) < minimum
    ):
        raise LocalCurrencyIncompleteError(f"Invalid {field}: {value!r}")
    return int(value)


def iter_local_currency_payloads(
    period: str,
    *,
    per_page: int = DEFAULT_PER_PAGE,
    usage_region_code: str | None = None,
    request_sleep_seconds: float = 0.2,
    timeout: float = 30,
    max_retries: int = 5,
) -> tuple[tuple[dict[str, str], dict[str, Any]], ...]:
    validated_period = validate_period(period)
    chunks: list[tuple[dict[str, str], dict[str, Any]]] = []
    if per_page < 1:
        raise ValueError("per_page must be at least 1")
    page = 1
    total_pages = 1
    match_count: int | None = None
    page_size: int | None = None
    collected_rows = 0
    seen_pages: set[bytes] = set()

    while page <= total_pages:
        requested_size = page_size if page_size is not None else per_page
        LOGGER.info(
            "local currency page fetch start period=%s page=%d per_page=%d",
            validated_period,
            page,
            requested_size,
        )
        try:
            params, payload = fetch_local_currency_page(
                validated_period,
                page=page,
                per_page=requested_size,
                usage_region_code=usage_region_code,
                timeout=timeout,
                max_retries=max_retries,
            )
            response_page = page_integer(payload, "page", minimum=1)
            response_size = page_integer(payload, "perPage", minimum=1)
            current_count = page_integer(payload, "currentCount")
            response_match = get_match_count(payload)
            if "data" not in payload:
                raise LocalCurrencyIncompleteError("Missing data field")
            data_rows = normalize_data_rows(payload["data"])
            if response_page != page:
                raise LocalCurrencyIncompleteError(
                    f"Expected page={page}, received page={response_page}"
                )
            if current_count != len(data_rows):
                raise LocalCurrencyIncompleteError(
                    f"currentCount={current_count}, actual rows={len(data_rows)}"
                )
            if match_count is None:
                match_count, page_size = response_match, response_size
                total_pages = max(1, (match_count + page_size - 1) // page_size)
            elif response_match != match_count or response_size != page_size:
                raise LocalCurrencyIncompleteError(
                    f"Page metadata changed: matchCount={response_match} "
                    f"(expected {match_count}), perPage={response_size} "
                    f"(expected {page_size})"
                )
            expected_rows = min(page_size, match_count - collected_rows)
            if len(data_rows) != expected_rows:
                raise LocalCurrencyIncompleteError(
                    f"Expected {expected_rows} rows, received {len(data_rows)}"
                )
            for row in data_rows:
                if str(row.get("crtr_ym")) != validated_period:
                    raise LocalCurrencyIncompleteError("Row is outside requested month")
                if (
                    usage_region_code is not None
                    and str(row.get("usage_rgn_cd")) != usage_region_code
                ):
                    raise LocalCurrencyIncompleteError("Row is outside requested region")
            fingerprint = hashlib.sha256(
                json.dumps(
                    data_rows, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).digest()
            if data_rows and fingerprint in seen_pages:
                raise LocalCurrencyIncompleteError("Repeated page data")
            seen_pages.add(fingerprint)
        except SourcePeriodUnavailable as exc:
            if page == 1:
                raise
            raise LocalCurrencyIncompleteError(
                f"local_currency period={validated_period} page={page}: "
                "page became unavailable after collection started"
            ) from exc
        except DataGoKrApiError as exc:
            raise LocalCurrencyIncompleteError(
                f"local_currency period={validated_period} page={page}: {exc}"
            ) from exc

        chunks.append((params, payload))
        collected_rows += len(data_rows)
        if page == 1:
            LOGGER.info(
                "local currency page plan period=%s match_count=%d total_pages=%d",
                validated_period,
                match_count,
                total_pages,
            )
        LOGGER.info(
            "local currency page fetch complete period=%s page=%d/%d rows=%d",
            validated_period,
            page,
            total_pages,
            current_count,
        )

        page += 1
        if page <= total_pages and request_sleep_seconds > 0:
            time.sleep(request_sleep_seconds)

    if collected_rows != match_count:
        raise LocalCurrencyIncompleteError(
            f"local_currency period={validated_period} collected={collected_rows}, "
            f"matchCount={match_count}"
        )
    return tuple(chunks)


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


def download_local_currency(
    period: str,
    *,
    per_page: int = DEFAULT_PER_PAGE,
    usage_region_code: str | None = None,
    request_sleep_seconds: float = 0.2,
    timeout: float = 30,
    max_retries: int = 5,
) -> SourcePeriodDownload:
    validated_period = validate_period(period)
    ensure_local_currency_period_available(validated_period)
    chunks = iter_local_currency_payloads(
        validated_period,
        per_page=per_page,
        usage_region_code=usage_region_code,
        request_sleep_seconds=request_sleep_seconds,
        timeout=timeout,
        max_retries=max_retries,
    )
    payload_chunks = tuple(
        PayloadChunk(
            request_params=params,
            response_payload=(payload,),
        )
        for params, payload in chunks
    )
    data_rows = [
        row
        for _params, payload in chunks
        for row in normalize_data_rows(payload.get("data"))
    ]
    raw_rows = rows_to_raw_rows(data_rows)

    return SourcePeriodDownload(
        source_name=SOURCE_NAME,
        source_name_kor=SOURCE_NAME_KOR,
        source_org_id=SOURCE_ORG_ID,
        source_table_id=SOURCE_TABLE_ID,
        raw_table=RAW_TABLE,
        period=validated_period,
        payload_chunks=payload_chunks,
        raw_columns=RAW_COLUMNS,
        raw_rows=raw_rows,
    )
