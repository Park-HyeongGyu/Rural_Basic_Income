from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError

import pytest

from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import local_currency


@pytest.fixture(autouse=True)
def collection_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 10, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(local_currency, "datetime", Clock)


def test_download_local_currency_returns_source_period_download(monkeypatch) -> None:
    calls: list[dict[str, str]] = []

    def fake_fetch_json_payload(
        base_url: str,
        params: dict[str, str],
        *,
        timeout: float = 30,
        max_retries: int = 5,
        base_retry_sleep_seconds: float = 1,
        max_retry_sleep_seconds: float = 60,
    ) -> dict:
        calls.append(dict(params))
        page = int(params["page"])
        rows = [
            {
                "crtr_ym": "202401",
                "usage_rgn_cd": "11110",
                "emd_cd": "11110000",
                "emd_nm": None,
                "card_use_amt": 0,
                "mbl_use_amt": 10,
                "mbl_user_cnt": 1,
                "par_ag": "02",
                "par_gend": "F",
                "stlm_amt": page * 100,
                "stlm_nocs": page,
            }
        ]
        return {
            "currentCount": 1,
            "data": rows,
            "matchCount": 2,
            "page": page,
            "perPage": 1,
            "totalCount": 999,
        }

    monkeypatch.setattr(
        local_currency,
        "fetch_json_payload",
        fake_fetch_json_payload,
    )

    result = local_currency.download_local_currency(
        "202401",
        per_page=1,
        request_sleep_seconds=0,
    )

    assert result.source_name == "local_currency"
    assert result.source_name_kor == "지역사랑상품권 결제정보"
    assert result.source_org_id == "B190001"
    assert result.source_table_id == "localGiftsPaymentV3/paymentsV3"
    assert result.raw_table == "local_currency"
    assert result.period == "202401"
    assert result.payload_row_count == 2
    assert result.raw_row_count == 2
    assert result.raw_columns == local_currency.RAW_COLUMNS
    assert result.payload_chunks[0].request_params == {
        "page": "1",
        "perPage": "1",
        "cond[crtr_ym::GTE]": "202401",
        "cond[crtr_ym::LTE]": "202401",
    }
    assert result.raw_rows[0]["emd_nm"] == ""
    assert result.raw_rows[0]["card_use_amt"] == "0"
    assert result.raw_rows[1]["stlm_amt"] == "200"
    assert [call["page"] for call in calls] == ["1", "2"]


def test_download_local_currency_can_filter_usage_region_code(monkeypatch) -> None:
    calls: list[dict[str, str]] = []

    def fake_fetch_json_payload(
        base_url: str,
        params: dict[str, str],
        *,
        timeout: float = 30,
        max_retries: int = 5,
        base_retry_sleep_seconds: float = 1,
        max_retry_sleep_seconds: float = 60,
    ) -> dict:
        calls.append(dict(params))
        return {
            "currentCount": 0,
            "data": [],
            "matchCount": 0,
            "page": 1,
            "perPage": 100,
            "totalCount": 999,
        }

    monkeypatch.setattr(
        local_currency,
        "fetch_json_payload",
        fake_fetch_json_payload,
    )

    result = local_currency.download_local_currency(
        "202401",
        per_page=100,
        usage_region_code="11110",
    )

    assert result.raw_row_count == 0
    assert result.payload_chunks[0].request_params == {
        "page": "1",
        "perPage": "100",
        "cond[crtr_ym::GTE]": "202401",
        "cond[crtr_ym::LTE]": "202401",
        "cond[usage_rgn_cd::EQ]": "11110",
    }
    assert calls == [
        {
            "page": "1",
            "perPage": "100",
            "cond[crtr_ym::GTE]": "202401",
            "cond[crtr_ym::LTE]": "202401",
            "cond[usage_rgn_cd::EQ]": "11110",
        }
    ]


def test_validate_payload_reports_api_errors_as_failures() -> None:
    with pytest.raises(local_currency.DataGoKrApiError):
        local_currency.validate_payload({"errorCode": "99", "message": "bad request"})


def test_validate_payload_marks_no_data_unavailable() -> None:
    with pytest.raises(SourcePeriodUnavailable):
        local_currency.validate_payload(
            {
                "response": {
                    "header": {
                        "resultCode": "30",
                        "resultMsg": "데이터가 존재하지 않습니다.",
                    }
                }
            }
        )


def make_row(index=1, *, period="202609"):
    return dict(
        crtr_ym=period, usage_rgn_cd="11110", emd_cd=f"1111{index:04d}",
        emd_nm=None, par_ag="02", par_gend="F", stlm_amt=index * 100,
        stlm_nocs=index, card_use_amt=index * 100, mbl_use_amt=0, mbl_user_cnt=0,
    )


def make_pages(*, total=5, size=2):
    return [dict(
        page=page, perPage=size, matchCount=total, totalCount=99999,
        currentCount=len(rows), data=rows,
    ) for page, rows in (
        (offset // size + 1, [make_row(i + 1) for i in range(offset, min(offset + size, total))])
        for offset in range(0, max(1, total), size)
    )]


def install_pages(monkeypatch, pages):
    requests = []

    def fetch(base_url, params, **kwargs):
        requests.append(dict(params))
        result = pages[int(params["page"]) - 1]
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)

    monkeypatch.setattr(local_currency, "fetch_json_payload", fetch)
    return requests


@pytest.mark.parametrize("total,size", [(2501, 1000), (4, 2), (1, 1000), (0, 1000)])
def test_response_page_size_controls_collection(monkeypatch, total, size):
    pages = make_pages(total=total, size=size)
    requests = install_pages(monkeypatch, pages)
    result = local_currency.download_local_currency("202609", request_sleep_seconds=0)
    assert result.raw_row_count == total
    assert len(result.payload_chunks) == len(pages)
    assert [r["perPage"] for r in requests] == ["10000"] + [str(size)] * (len(pages) - 1)
    assert [int(r["page"]) for r in requests] == list(range(1, len(pages) + 1))
    assert [row["stlm_amt"] for row in result.raw_rows] == [str(i * 100) for i in range(1, total + 1)]


@pytest.mark.parametrize("field,value", [
    ("page", 1), ("perPage", 3), ("matchCount", 6), ("currentCount", 1),
    ("currentCount", 0), ("matchCount", None), ("matchCount", -1),
    ("perPage", 0), ("page", True), ("matchCount", 5.5),
])
def test_inconsistent_page_metadata_fails(monkeypatch, field, value):
    pages = make_pages()
    pages[1][field] = value
    install_pages(monkeypatch, pages)
    with pytest.raises(local_currency.LocalCurrencyIncompleteError, match="period=202609 page=2"):
        local_currency.download_local_currency("202609", request_sleep_seconds=0)


@pytest.mark.parametrize("page_index", [0, 1, 2])
def test_short_or_empty_page_is_not_success(monkeypatch, page_index):
    pages = make_pages()
    pages[page_index]["data"] = []
    pages[page_index]["currentCount"] = 0
    install_pages(monkeypatch, pages)
    with pytest.raises(local_currency.LocalCurrencyIncompleteError, match="Expected"):
        local_currency.download_local_currency("202609", request_sleep_seconds=0)


@pytest.mark.parametrize("mutation", ["repeat", "wrong_month", "wrong_region", "bad_row", "missing_data"])
def test_invalid_page_contents_fail(monkeypatch, mutation):
    pages = make_pages()
    options = {}
    if mutation == "repeat":
        pages[1]["data"] = pages[0]["data"]
    elif mutation == "wrong_month":
        pages[1]["data"][0]["crtr_ym"] = "202610"
    elif mutation == "wrong_region":
        options["usage_region_code"] = "11110"
        pages[1]["data"][0]["usage_rgn_cd"] = "29140"
    elif mutation == "bad_row":
        pages[1]["data"][0] = "not an object"
    else:
        del pages[1]["data"]
    install_pages(monkeypatch, pages)
    with pytest.raises(local_currency.LocalCurrencyIncompleteError):
        local_currency.download_local_currency("202609", request_sleep_seconds=0, **options)


def test_zero_match_count_does_not_fall_back_to_total_count(monkeypatch):
    pages = make_pages(total=0)
    requests = install_pages(monkeypatch, pages)
    result = local_currency.download_local_currency("202609", request_sleep_seconds=0)
    assert result.raw_row_count == 0
    assert len(requests) == 1
    pages[0]["data"] = [make_row()]
    pages[0]["currentCount"] = 1
    with pytest.raises(local_currency.LocalCurrencyIncompleteError):
        local_currency.download_local_currency("202609", request_sleep_seconds=0)


def test_missing_match_count_is_an_error_even_with_total_count(monkeypatch):
    pages = make_pages()
    del pages[0]["matchCount"]
    install_pages(monkeypatch, pages)
    with pytest.raises(local_currency.LocalCurrencyIncompleteError, match="matchCount"):
        local_currency.download_local_currency("202609", request_sleep_seconds=0)


def test_later_unavailable_page_is_incomplete_with_cause(monkeypatch):
    pages = make_pages()
    pages[1] = SourcePeriodUnavailable("no data")
    install_pages(monkeypatch, pages)
    with pytest.raises(local_currency.LocalCurrencyIncompleteError, match="page=2") as caught:
        local_currency.download_local_currency("202609", request_sleep_seconds=0)
    assert isinstance(caught.value.__cause__, SourcePeriodUnavailable)


def test_unrelated_total_count_can_change(monkeypatch):
    pages = make_pages()
    pages[1]["totalCount"] += 1
    install_pages(monkeypatch, pages)
    assert local_currency.download_local_currency("202609", request_sleep_seconds=0).raw_row_count == 5


@pytest.mark.parametrize("period,cutoff", [
    ("202607", datetime(2026, 8, 4, 15, tzinfo=UTC)),
    ("202612", datetime(2027, 1, 4, 15, tzinfo=UTC)),
    ("202802", datetime(2028, 3, 4, 15, tzinfo=UTC)),
])
def test_collection_starts_at_next_month_day_five_kst(period, cutoff):
    assert local_currency.local_currency_available_from(period) == cutoff
    with pytest.raises(SourcePeriodUnavailable, match="collection deferred"):
        local_currency.ensure_local_currency_period_available(period, now=cutoff - timedelta(microseconds=1))
    local_currency.ensure_local_currency_period_available(period, now=cutoff)
    local_currency.ensure_local_currency_period_available(period, now=cutoff + timedelta(days=10))


def test_collection_gate_rejects_naive_clock():
    with pytest.raises(ValueError, match="timezone-aware"):
        local_currency.ensure_local_currency_period_available("202607", now=datetime(2026, 8, 5))


def test_download_checks_release_before_network(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 8, 4, 14, 59, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(local_currency, "datetime", Clock)
    monkeypatch.setattr(local_currency, "fetch_json_payload", lambda *a, **k: pytest.fail("network called"))
    with pytest.raises(SourcePeriodUnavailable, match="2026-08-05T00:00:00\\+09:00"):
        local_currency.download_local_currency("202607")


@pytest.mark.parametrize("payload", [
    {"code": "200", "data": []}, {"resultCode": "00", "data": []},
    {"response": {"header": {"resultCode": "0"}}, "data": []},
])
def test_success_codes_are_not_misclassified_as_unavailable(payload):
    local_currency.validate_payload(payload)


@pytest.mark.parametrize("body", [b"<html>access denied</html>", b"[]", b"{}"])
def test_invalid_http_200_response_is_a_failure(monkeypatch, body):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return body

    monkeypatch.setattr(local_currency, "build_data_go_kr_url", lambda *a, **k: "https://example.test/api")
    monkeypatch.setattr(local_currency, "urlopen", lambda *a, **k: Response())
    with pytest.raises(local_currency.DataGoKrApiError):
        local_currency.fetch_json_payload("unused", {}, max_retries=0)


@pytest.mark.parametrize("error", [
    HTTPError("https://example.test", 403, "Forbidden", {}, None),
    HTTPError("https://example.test", 503, "Unavailable", {}, None),
    URLError("network error"),
])
def test_failed_http_request_is_a_failure(monkeypatch, error):
    monkeypatch.setattr(local_currency, "build_data_go_kr_url", lambda *a, **k: "https://example.test/api")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(local_currency, "urlopen", fail)
    with pytest.raises(local_currency.DataGoKrApiError):
        local_currency.fetch_json_payload("unused", {}, max_retries=0)
