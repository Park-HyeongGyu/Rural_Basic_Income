"""Housing publication and CSV tests use only session-local PostgreSQL tables."""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from xml.sax.saxutils import escape

import pytest
from psycopg.pq import TransactionStatus

from rural_basic_income.worker import raw_orchestrator, raw_writer
from rural_basic_income.worker import export as csv_export
from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import housing


SOURCE = "housing_apartment_sale"


def options(engine, tmp_path, *, amount=" 1,000 ", fail_last=False, empty=False):
    path = tmp_path / "codes.csv"
    path.write_text("api_code,region_sido_raw,region_sigungu_raw\n"
                    "12240,전남광주통합특별시,서구\n"
                    "12870,전남광주통합특별시,신안군\n"
                    "28125,인천광역시,제물포구\n")
    def assert_idle():
        raw = engine.connection.connection.connection.driver_connection
        assert raw.info.transaction_status == TransactionStatus.IDLE
    def guard(*args, **kwargs):
        assert_idle()
    def fetch(spec, params, **kwargs):
        assert_idle()
        code, period = params["LAWD_CD"], params["DEAL_YMD"]
        if fail_last and code == "28125":
            raise SourcePeriodUnavailable("injected last scope unavailable")
        zero = empty or code == "12870"
        item = dict(sggCd=code, dealYear=period[:4], dealMonth=period[4:],
                    dealDay="7", dealAmount=amount, cdealType=" ")
        if code == "12240":
            item["newField"] = ""
        xml_item = "<item>" + "".join(f"<{key}>{escape(value)}</{key}>"
                                      for key, value in item.items()) + "</item>"
        body = (f'<?xml version="1.0" encoding="UTF-8"?>\r\n<response>'
                '<header><resultCode>000</resultCode><resultMsg>OK</resultMsg></header>'
                f'<body><items>{"" if zero else xml_item}</items><totalCount>{0 if zero else 2}</totalCount>'
                f'<pageNo>{params["pageNo"]}</pageNo><numOfRows>1</numOfRows></body></response>').encode()
        return housing.parse_page(body, "application/xml;charset=utf-8", code=code, period=period)
    return dict(codes_path=path, catalog_guard=guard, page_fetcher=fetch, request_sleep_seconds=0)


def publish(engine, tmp_path, *, source=SOURCE, period="202607", force=False, **kwargs):
    return housing.write_housing_source_period(
        source, period, engine=engine, force=force, **options(engine, tmp_path, **kwargs),
    )


def snapshot(engine, source=SOURCE):
    c = engine.connection
    return (c.rows(source), c.rows("payloads"), c.rows("download_status"))


@pytest.mark.parametrize("source", housing.SOURCE_NAMES)
def test_all_sources_preserve_xml_values_provenance_and_export(recovery_engine, tmp_path, source):
    engine = recovery_engine
    result = publish(engine, tmp_path, source=source, period="202606")
    assert result.status == "written" and result.row_count == 4
    connection = engine.connection
    assert connection.exec_driver_sql(
        f'SELECT "dealAmount", "cdealType", count(*) FROM raw.{source} GROUP BY 1,2'
    ).all() == [(" 1,000 ", " ", 4)]
    assert connection.exec_driver_sql(
        f'SELECT count(*) FILTER (WHERE "newField" IS NULL), '
        f'count(*) FILTER (WHERE "newField" = \'\') FROM raw.{source}'
    ).one() == (2, 2)
    payloads = connection.exec_driver_sql(
        "SELECT request_params, response_body, response_payload, row_count "
        "FROM raw_json.payloads ORDER BY chunk_index"
    ).all()
    assert len(payloads) == 5 and sum(row[3] for row in payloads) == 4
    assert any(row[3] == 0 for row in payloads)
    assert len(payloads[0][2][0]["code_profile"]) == 3
    for params, body, envelope, count in payloads:
        parsed = housing.parse_page(bytes(body), "application/xml", code=params["LAWD_CD"], period="202606")
        assert len(parsed.rows) == count
        assert bytes(body).startswith(b'<?xml version="1.0" encoding="UTF-8"?>\r\n')
        assert "serviceKey" not in params
    june = snapshot(engine, source)
    # A successful month skips all HTTP, including the catalog check.
    monkey_options = options(engine, tmp_path)
    monkey_options["catalog_guard"] = lambda *a, **k: pytest.fail("should skip HTTP")
    assert housing.write_housing_source_period(source, "202606", engine=engine, **monkey_options).status == "skipped"
    assert snapshot(engine, source) == june
    publish(engine, tmp_path, source=source)
    publish(engine, tmp_path, source=source, force=True, amount="2,000")
    assert connection.rows(source, where="period='202606'") == june[0]
    assert connection.exec_driver_sql(
        f'SELECT DISTINCT "dealAmount" FROM raw.{source} WHERE period=\'202607\''
    ).scalars().all() == ["2,000"]
    with engine.begin() as csv_connection:
        try:
            exported = csv_export.export_table_to_csv(csv_connection,
                csv_export.ExportTable("raw", source), output_dir=tmp_path)
        finally:
            csv_connection.connection.execution_options(stream_results=False)
    assert exported.file_path.name == f"raw_{source}.csv" and exported.row_count == 8
    with exported.file_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 8 and {row["dealAmount"] for row in rows} == {" 1,000 ", "2,000"}


@pytest.mark.parametrize("source", housing.SOURCE_NAMES)
def test_failed_force_insert_rolls_back_raw_xml_and_status(recovery_engine, tmp_path, source):
    engine = recovery_engine
    publish(engine, tmp_path, source=source)
    engine.connection.exec_driver_sql(
        f'ALTER TABLE raw.{source} ADD CONSTRAINT reject_bad_amount CHECK ("dealAmount" <> \'bad\')'
    )
    before = snapshot(engine, source)
    with pytest.raises(Exception, match="reject_bad_amount"):
        publish(engine, tmp_path, source=source, force=True, amount="bad")
    assert snapshot(engine, source) == before


def test_late_scope_failure_and_empty_force_preserve_previous_success(recovery_engine, tmp_path):
    engine = recovery_engine
    publish(engine, tmp_path)
    before = snapshot(engine)
    with pytest.raises(housing.HousingApiError):
        publish(engine, tmp_path, force=True, fail_last=True)
    assert snapshot(engine) == before
    result = raw_orchestrator.refresh_source_period(SOURCE, "202607", engine=engine,
        force=True, source_options=options(engine, tmp_path, empty=True))
    assert result.status == "skipped_unavailable_existing"
    assert snapshot(engine) == before


def test_force_before_collection_date_does_not_fetch_or_change_success(recovery_engine, tmp_path):
    engine = recovery_engine
    publish(engine, tmp_path)
    before = snapshot(engine)
    opts = options(engine, tmp_path)
    opts["catalog_guard"] = lambda *a, **k: pytest.fail("no HTTP before collection date")
    opts["now"] = datetime(2026, 8, 4, 14, 59, 59, tzinfo=UTC)
    result = raw_orchestrator.refresh_source_period(SOURCE, "202607", engine=engine,
        force=True, source_options=opts)
    assert result.status == "skipped_unavailable_existing"
    assert snapshot(engine) == before


def test_failure_after_success_metadata_also_rolls_back(recovery_engine, tmp_path, monkeypatch):
    engine = recovery_engine
    publish(engine, tmp_path)
    before = snapshot(engine)
    original = raw_writer.mark_source_period_success
    def fail_after_status(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected after housing success status")
    monkeypatch.setattr(raw_writer, "mark_source_period_success", fail_after_status)
    with pytest.raises(RuntimeError, match="after housing success"):
        publish(engine, tmp_path, force=True, amount="2,000")
    assert snapshot(engine) == before
