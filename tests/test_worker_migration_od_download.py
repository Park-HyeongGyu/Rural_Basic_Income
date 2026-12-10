from __future__ import annotations

from http.client import RemoteDisconnected
from pathlib import Path

import pytest

from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import migration_od


def make_payload(
    *,
    page_no: int = 1,
    num_of_rows: int = 2,
    total_count: int = 1,
    result_code: str = "0",
    result_msg: str = "NORMAL_SERVICE",
    rows=None,
):
    return {
        "Response": {
            "head": {
                "pageNo": str(page_no),
                "numOfRows": str(num_of_rows),
                "totalCount": str(total_count),
                "resultCode": result_code,
                "resultMsg": result_msg,
            },
            "items": "" if rows is None else {"item": rows},
        }
    }


def make_row(
    *,
    period: str = "202601",
    destination_code: str = "1111051500",
    origin_code: str = "5211356000",
    total: str = "3",
    male: str = "1",
    female: str = "2",
):
    row = {
        "statsYm": period,
        "mvinAdmmCd": destination_code,
        "mvinCtpvNm": "서울특별시",
        "mvinSggNm": "종로구",
        "mvinDongNm": "청운효자동",
        "mvtAdmmCd": origin_code,
        "mvtCtpvNm": "전북특별자치도",
        "mvtSggNm": "전주시 덕진구",
        "mvtDongNm": "인후3동",
        "totNmprCnt": total,
        "maleNmprCnt": male,
        "femlNmprCnt": female,
    }
    for sex in ("male", "feml"):
        for age in range(111):
            row[f"{sex}{age}AgeNmprCnt"] = "0"
    row["male24AgeNmprCnt"] = male
    row["feml24AgeNmprCnt"] = female
    return row


def test_parse_response_items_accepts_dict_and_list() -> None:
    row = make_row()

    assert migration_od.parse_response_items(make_payload(rows=row)) == (row,)
    assert migration_od.parse_response_items(make_payload(rows=[row, row])) == (
        row,
        row,
    )


def test_fetch_scope_pages_paginates_and_validates_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [
        make_payload(
            page_no=1,
            num_of_rows=1,
            total_count=2,
            rows=[make_row(destination_code="1111051500", origin_code="5211356000")],
        ),
        make_payload(
            page_no=2,
            num_of_rows=1,
            total_count=2,
            rows=[make_row(destination_code="1111053000", origin_code="5211357000")],
        ),
    ]

    def fake_fetch_json_payload(params, **kwargs):
        assert "serviceKey" not in params
        return pages.pop(0)

    monkeypatch.setattr(migration_od, "fetch_json_payload", fake_fetch_json_payload)

    chunks, rows, nodata = migration_od.fetch_scope_pages(
        "202601",
        destination=migration_od.SidoCode("1100000000", "서울", 1),
        origin=migration_od.SidoCode("5200000000", "전북", 13),
        per_page=1,
        request_sleep_seconds=0,
    )

    assert nodata is False
    assert len(chunks) == 2
    assert len(rows) == 2
    assert chunks[0].request_params["mvinAdmmCd"] == "1100000000"
    assert chunks[0].request_params["mvtAdmmCd"] == "5200000000"


def test_fetch_scope_pages_treats_nodata_as_empty_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        migration_od,
        "fetch_json_payload",
        lambda params, **kwargs: make_payload(
            result_code="3",
            result_msg="NODATA_ERROR",
            rows=None,
            total_count=0,
        ),
    )

    chunks, rows, nodata = migration_od.fetch_scope_pages(
        "202601",
        destination=migration_od.SidoCode("1100000000", "서울", 1),
        origin=migration_od.SidoCode("5200000000", "전북", 13),
        request_sleep_seconds=0,
    )

    assert nodata is True
    assert len(chunks) == 1
    assert rows == []


def test_fetch_migration_od_page_treats_invalid_parameter_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        migration_od,
        "fetch_json_payload",
        lambda params, **kwargs: make_payload(
            result_code="10",
            result_msg="INVALID_REQUEST_PARAMETER_ERROR",
            rows=None,
            total_count=0,
        ),
    )

    with pytest.raises(SourcePeriodUnavailable, match="INVALID_REQUEST_PARAMETER"):
        migration_od.fetch_migration_od_page(
            "202608",
            destination_code="1100000000",
            origin_code="1100000000",
        )


def test_fetch_json_payload_retries_remote_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    class ResponseStub:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def read(self) -> bytes:
            return b'{"Response":{"head":{"resultCode":"0"},"items":""}}'

    def fake_urlopen(request, timeout):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RemoteDisconnected("Remote end closed connection without response")
        return ResponseStub()

    monkeypatch.setattr(
        migration_od,
        "build_migration_od_url",
        lambda params: "https://example.test",
    )
    monkeypatch.setattr(migration_od, "urlopen", fake_urlopen)

    payload = migration_od.fetch_json_payload(
        {"pageNo": "1"},
        max_retries=1,
        base_retry_sleep_seconds=0,
    )

    assert attempts == 2
    assert payload["Response"]["head"]["resultCode"] == "0"


def test_fetch_json_payload_exhausts_remote_disconnect_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request, timeout):
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(
        migration_od,
        "build_migration_od_url",
        lambda params: "https://example.test",
    )
    monkeypatch.setattr(migration_od, "urlopen", fake_urlopen)

    with pytest.raises(SourcePeriodUnavailable, match="Remote end closed"):
        migration_od.fetch_json_payload(
            {"pageNo": "1"},
            max_retries=1,
            base_retry_sleep_seconds=0,
        )


def test_download_migration_od_marks_all_nodata_month_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code_path = tmp_path / "codes.csv"
    code_path.write_text(
        "api_code,region_sido,request_order\n"
        "1100000000,서울,1\n"
        "5200000000,전북,2\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migration_od, "load_sido_codes", lambda path, **kwargs: (
        migration_od.SidoCode("1100000000", "서울", 1),
        migration_od.SidoCode("5200000000", "전북", 2),
    ))
    monkeypatch.setattr(
        migration_od,
        "fetch_scope_pages",
        lambda *args, **kwargs: ([], [], True),
    )

    with pytest.raises(SourcePeriodUnavailable):
        migration_od.download_migration_od(
            "202601",
            sido_codes_path=code_path,
            request_sleep_seconds=0,
        )


def test_rows_to_raw_rows_preserves_all_raw_columns() -> None:
    raw_rows = migration_od.rows_to_raw_rows([make_row()], downloaded_at="now")

    assert len(raw_rows) == 1
    assert tuple(raw_rows[0]) == migration_od.RAW_COLUMNS
    assert raw_rows[0]["statsYm"] == "202601"
    assert raw_rows[0]["male24AgeNmprCnt"] == "1"
    assert raw_rows[0]["downloaded_at"] == "now"


@pytest.mark.parametrize(
    ("period", "count", "integrated"),
    [("202401", 17, False), ("202606", 17, False),
     ("202607", 16, True), ("202608", 16, True)],
)
def test_sido_profile_selects_codes_for_requested_month(period, count, integrated):
    codes = migration_od.load_sido_codes(period=period)
    prefixes = {code.prefix for code in codes}
    assert len(codes) == count
    assert ("12" in prefixes) is integrated
    assert ({"29", "46"} <= prefixes) is not integrated


@pytest.mark.parametrize(
    ("old", "new", "period"),
    [
        ("2600000000", "1100000000", "202607"),
        ("부산,2,", "부산,1,", "202607"),
        ("1200000000", "1211000000", "202607"),
        ("202401,202606", "202401,202613", "202607"),
        ("202401,202606", "202607,202606", "202607"),
        ("5,202607,", "5,202606,", "202606"),
        ("202401,202606", "202401,202607", "202607"),
    ],
)
def test_sido_profile_rejects_invalid_or_overlapping_active_codes(
    tmp_path, old, new, period,
):
    path = tmp_path / "codes.csv"
    path.write_text(migration_od.SIDO_CODES_PATH.read_text().replace(old, new), encoding="utf-8")
    with pytest.raises(migration_od.MigrationOdApiError):
        migration_od.load_sido_codes(path, period=period)


def test_sido_profile_rejects_incomplete_month_and_unknown_historical_profile(tmp_path):
    path = tmp_path / "codes.csv"
    lines = migration_od.SIDO_CODES_PATH.read_text().splitlines()
    path.write_text("\n".join(line for line in lines if not line.startswith("1200000000")))
    with pytest.raises(migration_od.MigrationOdApiError, match="incomplete sido profile"):
        migration_od.load_sido_codes(path, period="202607")
    with pytest.raises(migration_od.MigrationOdApiError, match="incomplete sido profile"):
        migration_od.load_sido_codes(period="202312")


def test_scope_pages_use_reported_page_size_when_api_clamps_request(monkeypatch):
    requests = []

    def fetch(params, **kwargs):
        requests.append(dict(params))
        page = int(params["pageNo"])
        return make_payload(
            page_no=page, num_of_rows=1, total_count=2,
            rows=[make_row(destination_code=f"111105{page}000")],
        )

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    _, rows, _ = migration_od.fetch_scope_pages(
        "202601", destination=migration_od.SidoCode("1100000000", "서울", 1),
        origin=migration_od.SidoCode("5200000000", "전북", 2),
        per_page=1000, request_sleep_seconds=0,
    )
    assert len(rows) == 2
    assert [p["pageNo"] for p in requests] == ["1", "2"]
    assert all(p["numOfRows"] == "1000" for p in requests)


@pytest.mark.parametrize("problem", ["total", "page", "size", "nodata", "short", "duplicate"])
def test_scope_pages_reject_incomplete_or_inconsistent_pages(monkeypatch, problem):
    def fetch(params, **kwargs):
        page = int(params["pageNo"])
        payload = make_payload(
            page_no=page, num_of_rows=1, total_count=2,
            rows=[make_row(destination_code=f"111105{page}000")],
        )
        if page == 2:
            head = payload["Response"]["head"]
            if problem == "total": head["totalCount"] = "3"
            if problem == "page": head["pageNo"] = "1"
            if problem == "size": head["numOfRows"] = "2"
            if problem == "nodata":
                return make_payload(
                    page_no=2, num_of_rows=1, total_count=0,
                    result_code="3", result_msg="NODATA_ERROR",
                )
            if problem == "short": payload["Response"]["items"] = ""
            if problem == "duplicate":
                payload["Response"]["items"] = {
                    "item": [make_row(destination_code="1111051000")],
                }
        return payload

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    with pytest.raises(migration_od.MigrationOdApiError):
        migration_od.fetch_scope_pages(
            "202601", destination=migration_od.SidoCode("1100000000", "서울", 1),
            origin=migration_od.SidoCode("5200000000", "전북", 2),
            per_page=1, request_sleep_seconds=0,
        )


def test_unavailable_later_page_is_incomplete_instead_of_unpublished_month(monkeypatch):
    def fetch(params, **kwargs):
        if params["pageNo"] == "2":
            raise SourcePeriodUnavailable("temporary API failure")
        return make_payload(num_of_rows=1, total_count=2, rows=[make_row()])

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    with pytest.raises(migration_od.MigrationOdIncompleteError, match="page=2"):
        migration_od.fetch_scope_pages(
            "202601", destination=migration_od.SidoCode("1100000000", "서울", 1),
            origin=migration_od.SidoCode("5200000000", "전북", 2),
            per_page=1, request_sleep_seconds=0,
        )


def test_rows_to_raw_preserves_optional_sejong_district_as_empty():
    row = make_row(destination_code="3611051500")
    row["mvinCtpvNm"] = "세종특별자치시"
    del row["mvinSggNm"]
    raw, = migration_od.rows_to_raw_rows([row])
    assert raw["mvinSggNm"] == ""
    assert raw["mvinCtpvNm"] == "세종특별자치시"
    assert tuple(raw) == migration_od.RAW_COLUMNS


@pytest.mark.parametrize("period,count", [("202606", 17), ("202607", 16)])
@pytest.mark.parametrize("workers", [1, 2])
def test_full_downloader_requests_both_directions_and_self_for_monthly_profile(
    monkeypatch, period, count, workers,
):
    requests = set()

    def fetch(params, **kwargs):
        dest, origin = params["mvinAdmmCd"], params["mvtAdmmCd"]
        requests.add((dest, origin))
        return make_payload(
            num_of_rows=1, rows=[make_row(
                period=period, destination_code=dest[:2] + "11051500",
                origin_code=origin[:2] + "11051500",
            )],
        )

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    result = migration_od.download_migration_od(
        period, scope_workers=workers, request_sleep_seconds=0,
    )
    codes = {code.api_code for code in migration_od.load_sido_codes(period=period)}
    assert requests == {(d, o) for d in codes for o in codes}
    assert result.raw_row_count == count * count
    if period == "202607":
        assert ("1200000000", "1200000000") in requests
        assert ("1200000000", "1100000000") in requests
        assert ("1100000000", "1200000000") in requests


@pytest.mark.parametrize("missing_side", ["destination", "origin", "both"])
def test_full_downloader_rejects_whole_missing_sido(monkeypatch, missing_side):
    def fetch(params, **kwargs):
        d, o = params["mvinAdmmCd"], params["mvtAdmmCd"]
        if (missing_side in {"destination", "both"} and d.startswith("12")) or (
            missing_side in {"origin", "both"} and o.startswith("12")
        ):
            return make_payload(result_code="3", total_count=0, result_msg="NODATA_ERROR")
        return make_payload(rows=[make_row(
            period="202607", destination_code=d[:2] + "11051500",
            origin_code=o[:2] + "11051500",
        )])

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    with pytest.raises(migration_od.MigrationOdIncompleteError, match="전남광주통합특별시"):
        migration_od.download_migration_od("202607", request_sleep_seconds=0)


def test_coverage_allows_one_empty_pair_without_losing_either_sido():
    codes = (
        migration_od.SidoCode("1100000000", "서울", 1),
        migration_od.SidoCode("1200000000", "전남광주통합특별시", 2),
    )
    counts = {(d.api_code, o.api_code): 1 for d in codes for o in codes}
    counts[("1100000000", "1200000000")] = 0
    migration_od.validate_month_coverage("202607", codes, counts)
    del counts[("1200000000", "1100000000")]
    with pytest.raises(migration_od.MigrationOdIncompleteError, match="every scope"):
        migration_od.validate_month_coverage("202607", codes, counts)


@pytest.mark.parametrize("workers", [1, 2])
def test_full_downloader_reports_unavailable_after_partial_success(monkeypatch, workers):
    codes = (
        migration_od.SidoCode("1100000000", "서울", 1),
        migration_od.SidoCode("1200000000", "전남광주통합특별시", 2),
    )
    monkeypatch.setattr(migration_od, "load_sido_codes", lambda *args, **kwargs: codes)

    def fetch(period, *, destination, origin, **kwargs):
        if destination.prefix == origin.prefix == "11":
            return [], [make_row(
                period=period, destination_code="1111051500", origin_code="1111051500",
            )], False
        raise SourcePeriodUnavailable("temporary API failure")

    monkeypatch.setattr(migration_od, "fetch_scope_pages", fetch)
    with pytest.raises(migration_od.MigrationOdIncompleteError):
        migration_od.download_migration_od(
            "202607", scope_workers=workers, request_sleep_seconds=0,
        )
