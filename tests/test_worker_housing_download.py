from __future__ import annotations

import io
import traceback
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from urllib.error import URLError
from xml.sax.saxutils import escape

import pytest

from rural_basic_income.config import Settings
from rural_basic_income.worker import raw_orchestrator
from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import housing


def body(*, code="12240", period="202401", total=1, number=1, size=1000,
         rows=None, result="000"):
    if rows is None:
        rows = [dict(sggCd=code, dealYear=period[:4], dealMonth=period[4:],
                     dealDay="7", dealAmount=" 1,000 ", cdealType=" ")]
    items = "".join("<item>" + "".join(
        f"<{key}>{escape(value)}</{key}>" for key, value in row.items()
    ) + "</item>" for row in rows)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\r\n'
            f'<response><header><resultCode>{result}</resultCode><resultMsg>OK</resultMsg></header>'
            f'<body><items>{items}</items><totalCount>{total}</totalCount>'
            f'<pageNo>{number}</pageNo><numOfRows>{size}</numOfRows></body></response>').encode()


def page(*, code="12240", period="202401", **kwargs):
    return housing.parse_page(body(code=code, period=period, **kwargs),
                              "application/xml;charset=utf-8", code=code, period=period)


def catalog(records):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("codes.txt", ("법정동코드\t법정동명\t폐지여부\r\n" + "\r\n".join(
            f"{code}\t{name}\t{status}" for code, name, status in records
        )).encode("cp949"))
    return stream.getvalue()


def test_catalog_excludes_aggregate_cities_and_abolished_codes():
    data = catalog([
        ("1200000000", "전남광주통합특별시", "존재"),
        ("1224000000", "전남광주통합특별시 서구", "존재"),
        ("2914000000", "광주광역시 서구", "폐지"),
        ("4159000000", "경기도 화성시", "존재"),
        ("4159100000", "경기도 화성시 만세구", "존재"),
        ("4159300000", "경기도 화성시 효행구", "존재"),
        ("3611000000", "세종특별자치시", "존재"),
    ])
    assert housing.catalog_leaf_codes(data) == {"12240", "41591", "41593", "36110"}


def test_guard_checks_once_and_rejects_new_unreviewed_scopes(monkeypatch):
    codes = (housing.LawdCode("12240", "전남광주통합특별시", "서구"),)
    calls = []
    def fetch(*args, **kwargs):
        calls.append(kwargs)
        return catalog([("1224000000", "전남광주통합특별시 서구", "존재")]), "application/zip"
    monkeypatch.setattr(housing, "request_body", fetch)
    guard = housing.HousingCatalogGuard()
    guard(codes, timeout=1, max_retries=0)
    guard(codes, timeout=1, max_retries=0)
    assert len(calls) == 1
    with pytest.raises(housing.HousingApiError, match="catalog changed"):
        guard(codes + (housing.LawdCode("28125", "인천광역시", "제물포구"),),
              timeout=1, max_retries=0)


@pytest.mark.parametrize("data", [b"<html>blocked</html>", b"not a zip", catalog([])])
def test_guard_rejects_unusable_catalog(data):
    with pytest.raises(housing.HousingApiError):
        housing.catalog_leaf_codes(data)


@pytest.mark.parametrize("period,before,ready", [
    ("202606", datetime(2026, 7, 4, 14, 59, 59, tzinfo=UTC), datetime(2026, 7, 4, 15, tzinfo=UTC)),
    ("202612", datetime(2027, 1, 4, 14, 59, 59, tzinfo=UTC), datetime(2027, 1, 4, 15, tzinfo=UTC)),
])
def test_eligibility_is_next_month_fifth_in_korea(period, before, ready):
    with pytest.raises(SourcePeriodUnavailable):
        housing.ensure_period_available(period, now=before)
    housing.ensure_period_available(period, now=ready)


def test_eligibility_rejects_unsupported_period_and_naive_clock():
    with pytest.raises(SourcePeriodUnavailable):
        housing.ensure_period_available("202312")
    with pytest.raises(ValueError, match="timezone-aware"):
        housing.ensure_period_available("202401", now=datetime(2026, 1, 1))


def test_xml_and_values_are_preserved_and_identical_contracts_remain():
    item = dict(sggCd="12240", dealYear="2024", dealMonth="1", dealDay="7",
                aptNm="테스트 & 아파트", dealAmount=" 1,000 ", cdealType=" ",
                contractType="", futureField="미래 필드")
    xml = body(total=2, rows=[item, item])
    result = housing.parse_page(xml, "application/xml", code="12240", period="202401")
    assert result.body == xml
    assert result.rows == (item, item)


@pytest.mark.parametrize("xml", [
    b"<html>access denied</html>", b"<response>",
    body(result="30"), body(code="29140"), body(period="202402"),
    body().replace(b"<totalCount>1", b"<totalCount>bad"),
    body().replace(b"<pageNo>1", b"<pageNo>0"),
    body().replace(b"<sggCd>", b"<other>"),
    body().replace(b"</sggCd>", b"</sggCd><sggCd>12240</sggCd>"),
    body().replace(b"</item>", b"<nested><child>1</child></nested></item>"),
    body().replace(b"</item>", b"<period>202401</period></item>"),
    b'<!DOCTYPE response [<!ENTITY x "x">]><response/>',
])
def test_malformed_or_wrong_scope_xml_fails(xml):
    with pytest.raises(housing.HousingApiError):
        housing.parse_page(xml, "application/xml", code="12240", period="202401")


def test_request_failure_does_not_leak_service_key(monkeypatch):
    key = "test-secret-key"
    def fail(*args, **kwargs):
        raise URLError("https://example.invalid/?serviceKey=" + key)
    monkeypatch.setattr(housing, "urlopen", fail)
    with pytest.raises(housing.HousingApiError) as caught:
        housing.request_body("https://example.invalid/?serviceKey=" + key,
                             max_retries=0, request_sleep_seconds=0)
    assert key not in "".join(traceback.format_exception(caught.value))


def test_fetch_retries_transient_xml_error_without_changing_request(monkeypatch):
    responses = iter([body(result="22"), body()])
    calls = []
    def fetch(url, **kwargs):
        calls.append(url)
        return next(responses), "application/xml"
    monkeypatch.setattr(housing, "request_body", fetch)
    monkeypatch.setattr(housing.time, "sleep", lambda _: None)
    result = housing.fetch_page(housing.SPECS["housing_apartment_sale"],
        dict(LAWD_CD="12240", DEAL_YMD="202401", pageNo="1", numOfRows="1000"),
        settings=Settings(data_go_kr_api_key="test-key"), max_retries=1)
    assert len(result.rows) == 1
    assert len(calls) == 2 and calls[0] == calls[1]


def test_pagination_uses_actual_size_and_keeps_zero_scopes(tmp_path):
    requests = []
    codes = (housing.LawdCode("12240", "전남광주통합특별시", "서구"),
             housing.LawdCode("12870", "전남광주통합특별시", "신안군"))
    def fetch(spec, params, **kwargs):
        requests.append(dict(params))
        if params["LAWD_CD"] == "12870":
            return page(code="12870", total=0, rows=[])
        number = int(params["pageNo"])
        count = 1 if number == 3 else 2
        item = dict(sggCd="12240", dealYear="2024", dealMonth="1", dealDay="7")
        if number == 3:
            item["newlyPublishedField"] = " value "
        return page(total=5, number=number, size=2, rows=[item] * count)
    spool = housing.spool_month(housing.SPECS["housing_apartment_sale"], "202401",
        directory=tmp_path, codes=codes, page_fetcher=fetch)
    assert spool.row_count == 5
    assert len(spool.pages) == 4 and spool.pages[-1].row_count == 0
    assert [r["numOfRows"] for r in requests] == ["1000", "2", "2", "1000"]
    assert "newlyPublishedField" in spool.columns
    assert all("serviceKey" not in saved.params for saved in spool.pages)


@pytest.mark.parametrize("kind", ["short", "count_changed", "size_changed", "repeated_page", "unavailable"])
def test_incomplete_month_is_a_hard_error(tmp_path, kind):
    def fetch(spec, params, **kwargs):
        number = int(params["pageNo"])
        result = page(total=2, size=1, number=number)
        if number == 2:
            if kind == "unavailable":
                raise SourcePeriodUnavailable("a scope is unavailable")
            result = replace(result, **{
                "short": {"rows": ()}, "count_changed": {"total_count": 3},
                "size_changed": {"page_size": 2}, "repeated_page": {"page_no": 1},
            }[kind])
        return result
    with pytest.raises(housing.HousingApiError) as caught:
        housing.spool_month(housing.SPECS["housing_apartment_sale"], "202401",
            directory=tmp_path, codes=(housing.LawdCode("12240", "통합", "서구"),), page_fetcher=fetch)
    assert raw_orchestrator.source_period_unavailable_message(caught.value) is None


def test_empty_national_month_stays_retryable(tmp_path):
    with pytest.raises(SourcePeriodUnavailable):
        housing.spool_month(housing.SPECS["housing_apartment_sale"], "202401",
            directory=tmp_path, codes=(housing.LawdCode("12240", "통합", "서구"),),
            page_fetcher=lambda *args, **kwargs: page(total=0, rows=[]))


def test_housing_group_expansion_preserves_order_and_deduplicates():
    sources = raw_orchestrator.resolve_sources(("population", "housing", "housing_apartment_sale"))
    assert sources == ("population", *housing.SOURCE_NAMES)
    assert set(housing.SOURCE_NAMES) <= set(raw_orchestrator.DEFAULT_RAW_SOURCES)


def test_automatic_invocation_shares_one_catalog_guard():
    options = raw_orchestrator.with_housing_catalog_guard(housing.SOURCE_NAMES, None)
    assert len({id(options[name]["catalog_guard"]) for name in housing.SOURCE_NAMES}) == 1
    assert raw_orchestrator.with_housing_catalog_guard(("population",), None) is None


def test_existing_housing_success_skips_before_network(monkeypatch):
    monkeypatch.setattr(raw_orchestrator, "source_period_success_row_count", lambda *args, **kwargs: 42)
    monkeypatch.setattr(housing, "write_housing_source_period", lambda *args, **kwargs: pytest.fail("no HTTP"))
    result = raw_orchestrator.refresh_source_period("housing_apartment_sale", "202401", engine=object())
    assert result.status == "skipped_existing" and result.row_count == 42


def test_force_unavailable_preserves_success_and_partial_failure_raises(monkeypatch):
    monkeypatch.setattr(raw_orchestrator, "source_period_success_row_count", lambda *args, **kwargs: 42)
    def unavailable(*args, **kwargs):
        raise SourcePeriodUnavailable("not ready")
    monkeypatch.setattr(housing, "write_housing_source_period", unavailable)
    result = raw_orchestrator.refresh_source_period("housing_apartment_sale", "202401", engine=object(), force=True)
    assert result.status == "skipped_unavailable_existing" and result.row_count == 42
    def incomplete(*args, **kwargs):
        try:
            raise SourcePeriodUnavailable("scope not ready")
        except SourcePeriodUnavailable as exc:
            raise housing.HousingApiError("partial month") from exc
    monkeypatch.setattr(housing, "write_housing_source_period", incomplete)
    with pytest.raises(housing.HousingApiError):
        raw_orchestrator.refresh_source_period("housing_apartment_sale", "202401", engine=object(), force=True)
