from __future__ import annotations

import io
import os
import uuid
from dataclasses import replace

import pytest
from sqlalchemy.exc import IntegrityError

from rural_basic_income.worker import cli, clean_orchestrator, raw_orchestrator
from rural_basic_income.worker.download import PayloadChunk, SourcePeriodDownload, SourcePeriodUnavailable
from rural_basic_income.worker.sources import migration_od


STANDARD_SOURCES = ("household", "population", "mover", "electricity", "local_currency", "living_population")


def source_download(source, period, value):
    row = {
        "시점": period, "C행정구역(시군구)별": "29140" if period < "202607" else "12240",
        "행정구역(시군구)별": "서구", "세대수 (세대)": str(value),
        "downloaded_at": "2026-12-10T00:00:00+00:00",
    }
    if source == "population":
        row.pop("세대수 (세대)")
        row.update({"연령별": "계", "총인구수 (명)": str(value), "남자인구수 (명)": str(value), "여자인구수 (명)": "0"})
    elif source == "mover":
        row.pop("세대수 (세대)")
        row.update({"성별": "계", "연령별": "계", **{key: str(value) for key in (
            "시도내이동-시군구내 (명)", "시도내이동-시군구간 전입 (명)",
            "시도내이동-시군구간 전출 (명)", "시도간전입 (명)", "시도간전출 (명)",
        )}})
    elif source == "electricity":
        row = dict(year=period[:4], month=period[4:], metro="광주광역시" if period < "202607" else "전남광주통합특별시",
            city="서구", cntr="일반용", custCnt=str(value), powerUsage=str(value), bill=str(value),
            unitCost="1", cntrPwr=str(value), downloaded_at=row["downloaded_at"])
    elif source == "local_currency":
        code = "29140" if period < "202607" else "12240"
        row = dict(crtr_ym=period, usage_rgn_cd=code, emd_cd=f"{code}001", emd_nm="",
            par_gend="F", par_ag="02", stlm_amt=str(value), stlm_nocs=str(value),
            card_use_amt=str(value), mbl_use_amt="0", mbl_user_cnt="0", downloaded_at=row["downloaded_at"])
    elif source == "living_population":
        row = dict(period=period, region_sido_raw="전라남도", region_sigungu_raw="고흥군",
            region_type_raw="감소", age_raw="계", population_type_raw="계", value_raw=str(value),
            downloaded_at=row["downloaded_at"])
    rows = (row,)
    if source == "migration_od":
        row = {column: "0" for column in migration_od.RAW_COLUMNS}
        row.update(statsYm=period, downloaded_at="2026-12-10T00:00:00Z",
            mvinAdmmCd="1111053000", mvinCtpvNm="서울특별시", mvinSggNm="종로구", mvinDongNm="사직동",
            mvtAdmmCd="2914051000" if period < "202607" else "1224051000",
            mvtCtpvNm="광주광역시" if period < "202607" else "전남광주통합특별시",
            mvtSggNm="서구", mvtDongNm="양동", totNmprCnt=str(value), maleNmprCnt=str(value), male0AgeNmprCnt=str(value))
        reverse = {**row, **{f"mvin{key}": row[f"mvt{key}"] for key in ("AdmmCd", "CtpvNm", "SggNm", "DongNm")},
            **{f"mvt{key}": row[f"mvin{key}"] for key in ("AdmmCd", "CtpvNm", "SggNm", "DongNm")}}
        rows = (row, reverse)
    if source == "living_population":
        rows = tuple({**row, "population_type_raw": kind, "age_raw": age} for kind in (
            "계", "주민등록인구", "체류인구", "외국인",
        ) for age in ("계", "20대"))
    return SourcePeriodDownload(
        source_name=source, source_name_kor=source, source_org_id="test",
        source_table_id="test", raw_table=source, period=period,
        payload_chunks=(PayloadChunk(request_params={"period": period}, response_payload=rows),),
        raw_columns=tuple(row), raw_rows=rows,
    )


def publish(engine, period, value, *, force=False, source="household"):
    return raw_orchestrator.refresh_source_period(
        source, period, engine=engine, force=force,
        downloaders={source: lambda _: source_download(source, period, value)},
    )


def clean(engine, *, rebuild=False, source="household"):
    return cli.run_clean(
        datasets=(source,), engine=engine, rebuild=rebuild,
        start_period="202607" if rebuild else None,
        end_period="202607" if rebuild else None,
        output=io.StringIO(),
    )[0]


@pytest.mark.parametrize("source", (*STANDARD_SOURCES, "migration_od"))
def test_rebuild_does_not_fill_missing_months_outside_requested_range(recovery_engine, source):
    engine = recovery_engine
    connection = engine.connection
    tables = clean_orchestrator.clean_dataset_by_name()[source].clean_tables
    publish(engine, "202606", 10, source=source)
    publish(engine, "202607", 20, source=source)
    clean(engine, source=source)
    before = {table: connection.rows(table) for table in tables}
    publish(engine, "202605", 5, source=source)
    publish(engine, "202608", 30, source=source)
    outside_range = f"{clean_orchestrator.clean_dataset_by_name()[source].raw_period_expression} <> 202607"
    raw_before = connection.rows(source, where=outside_range)
    publish(engine, "202607", 200, force=True, source=source)
    assert connection.rows(source, where=outside_range) == raw_before
    assert {table: connection.rows(table) for table in tables} == before
    result = clean(engine, rebuild=True, source=source)
    assert result.revision_changed
    assert result.revision == (3 if source == "migration_od" else 2)
    for table in tables:
        assert connection.rows(table, where="date=202606") == [r for r in before[table] if '202606' in r]
        assert connection.exec_driver_sql(f"SELECT DISTINCT date FROM pg_temp.{table} ORDER BY date").scalars().all() == [202606, 202607]
        assert connection.rows(table, where="date=202607") != [r for r in before[table] if '202607' in r]
    # A normal run still fills all missing months and does not rewrite July.
    july = {table: connection.rows(table, where="date=202607") for table in tables}
    clean(engine, source=source)
    for table in tables:
        assert connection.exec_driver_sql(f"SELECT DISTINCT date FROM pg_temp.{table} ORDER BY date").scalars().all() == [202605, 202606, 202607, 202608]
        assert connection.rows(table, where="date=202607") == july[table]
    snapshot = {table: connection.rows(table) for table in (*tables, "clean_dataset_revision")}
    no_raw_month = cli.run_clean(datasets=(source,), engine=engine, rebuild=True,
        start_period="202609", end_period="202609", output=io.StringIO())[0]
    assert no_raw_month.statement_count == 0 and not no_raw_month.revision_changed
    assert {table: connection.rows(table) for table in snapshot} == snapshot


@pytest.mark.parametrize("source", (*STANDARD_SOURCES, "migration_od"))
@pytest.mark.parametrize("failure", ("unavailable", "insert"))
def test_failed_force_preserves_raw_payloads_and_success_metadata(recovery_engine, source, failure):
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607", "202608"):
        publish(engine, period, 10, source=source)
    before = {name: connection.rows(name) for name in (source, "payloads", "download_status")}
    if failure == "unavailable":
        def fail(_):
            raise SourcePeriodUnavailable("not published")
        result = raw_orchestrator.refresh_source_period(source, "202607", engine=engine, force=True, downloaders={source: fail})
        assert result.preserved_existing
    else:
        connection.exec_driver_sql(f"ALTER TABLE pg_temp.{source} ADD CHECK (downloaded_at <> TIMESTAMPTZ '2099-01-01')")
        download = source_download(source, "202607", 200)
        broken = replace(download, raw_rows=tuple({**row, "downloaded_at": "2099-01-01T00:00:00Z"} for row in download.raw_rows))
        with pytest.raises(IntegrityError):
            raw_orchestrator.refresh_source_period(source, "202607", engine=engine, force=True, downloaders={source: lambda _: broken})
    assert {name: connection.rows(name) for name in before} == before


@pytest.mark.parametrize("failure", ("second_table", "revision"))
@pytest.mark.parametrize("source", ("population", "local_currency"))
def test_failed_clean_rebuild_rolls_back_all_tables_and_revision(recovery_engine, monkeypatch, failure, source):
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607", "202608"):
        publish(engine, period, 10, source=source)
    clean(engine, source=source)
    tables = (*clean_orchestrator.clean_dataset_by_name()[source].clean_tables, "clean_dataset_revision")
    before = {table: connection.rows(table) for table in tables}
    publish(engine, "202607", 200, force=True, source=source)
    if failure == "second_table":
        execute = connection.exec_driver_sql
        def fail(statement):
            if statement.lstrip().startswith(f"INSERT INTO clean.clean_{source}_age"):
                raise RuntimeError("injected table failure")
            return execute(statement)
        monkeypatch.setattr(connection, "exec_driver_sql", fail)
    else:
        bump = clean_orchestrator.bump_clean_dataset_revision
        def fail(*args, **kwargs):
            bump(*args, **kwargs)
            raise RuntimeError("injected revision failure")
        monkeypatch.setattr(clean_orchestrator, "bump_clean_dataset_revision", fail)
    with pytest.raises(RuntimeError, match="injected"):
        clean(engine, source=source, rebuild=True)
    assert {table: connection.rows(table) for table in tables} == before


def test_clean_commit_boundary_is_one_dataset_not_the_entire_command(recovery_engine, monkeypatch):
    engine = recovery_engine
    connection = engine.connection
    for source in ("household", "population"):
        for period in ("202606", "202607"):
            publish(engine, period, 10, source=source)
        clean(engine, source=source)
        publish(engine, "202607", 200, source=source, force=True)
    population = {table: connection.rows(table) for table in clean_orchestrator.clean_dataset_by_name()["population"].clean_tables}
    execute = connection.exec_driver_sql
    def fail(statement):
        if statement.lstrip().startswith("INSERT INTO clean.clean_population_age"):
            raise RuntimeError("second dataset failed")
        return execute(statement)
    monkeypatch.setattr(connection, "exec_driver_sql", fail)
    with pytest.raises(RuntimeError, match="second dataset"):
        cli.run_clean(datasets=("household", "population"), engine=engine, rebuild=True,
            start_period="202607", end_period="202607", output=io.StringIO())
    assert connection.exec_driver_sql("SELECT household FROM pg_temp.clean_household WHERE date=202607").scalar_one() == 200
    assert {table: connection.rows(table) for table in population} == population
    assert connection.exec_driver_sql("SELECT dataset_name,revision FROM pg_temp.clean_dataset_revision ORDER BY dataset_name").all() == [("household", 2), ("population", 1)]


def test_od_all_eight_tables_rollback_together(recovery_engine, monkeypatch):
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607"):
        publish(engine, period, 10, source="migration_od")
    clean(engine, source="migration_od")
    tables = (*clean_orchestrator.clean_dataset_by_name()["migration_od"].clean_tables, "clean_dataset_revision")
    before = {table: connection.rows(table) for table in tables}
    publish(engine, "202607", 200, source="migration_od", force=True)
    execute = connection.exec_driver_sql
    def fail(statement):
        if statement.lstrip().startswith("INSERT INTO clean.clean_outflow_age"):
            raise RuntimeError("injected OD failure")
        return execute(statement)
    monkeypatch.setattr(connection, "exec_driver_sql", fail)
    with pytest.raises(RuntimeError, match="injected OD"):
        clean(engine, source="migration_od", rebuild=True)
    assert {table: connection.rows(table) for table in tables} == before


def test_web_rebuild_is_bounded_and_rollback_preserves_both_directions(recovery_engine):
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607"):
        publish(engine, period, 10, source="migration_od")
    clean(engine, source="migration_od")
    clean(engine, source="migration_web")
    tables = clean_orchestrator.clean_dataset_by_name()["migration_web"].clean_tables
    before = {table: connection.rows(table) for table in tables}
    for period in ("202605", "202608"):
        publish(engine, period, 30, source="migration_od")
    clean(engine, source="migration_od")
    connection.exec_driver_sql("DELETE FROM pg_temp.clean_outflow WHERE date=202605")
    publish(engine, "202607", 200, source="migration_od", force=True)
    clean(engine, source="migration_od", rebuild=True)
    result = clean(engine, source="migration_web", rebuild=True)
    assert result.revision == 2
    for table in tables:
        assert connection.rows(table, where="date=202606") == [r for r in before[table] if '202606' in r]
        assert connection.exec_driver_sql(f"SELECT DISTINCT date FROM pg_temp.{table} ORDER BY date").scalars().all() == [202606, 202607]
        direction = "inflow" if "inflow" in table else "outflow"
        assert connection.exec_driver_sql(f"SELECT sum(aggregate_{direction}) FROM pg_temp.{table} WHERE date=202607").scalar_one() == 400
    snapshot = {table: connection.rows(table) for table in (*tables, "clean_dataset_revision")}
    # Normal cleaning retains the global source-date consistency guard.
    with pytest.raises(IntegrityError):
        clean(engine, source="migration_web")
    assert {table: connection.rows(table) for table in snapshot} == snapshot
    connection.exec_driver_sql("DELETE FROM pg_temp.clean_outflow WHERE date=202607")
    with pytest.raises(IntegrityError):
        clean(engine, source="migration_web", rebuild=True)
    assert {table: connection.rows(table) for table in snapshot} == snapshot


@pytest.mark.parametrize("failure", ("scope", "insert", None))
def test_streaming_od_publisher_preserves_old_month_until_atomic_success(recovery_engine, monkeypatch, failure):
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607"):
        publish(engine, period, 10, source="migration_od")
    before = {table: connection.rows(table) for table in ("migration_od", "payloads", "download_status")}
    codes = (migration_od.SidoCode("1100000000", "서울", 1), migration_od.SidoCode("1200000000", "통합", 2))
    monkeypatch.setattr(migration_od, "load_sido_codes", lambda *a, **k: codes)
    calls = []
    def fetch(params, **kwargs):
        assert connection.connection.connection.driver_connection.info.transaction_status.name == "IDLE"
        calls.append(params)
        if failure == "scope" and len(calls) == 4:
            raise SourcePeriodUnavailable("lost final scope")
        row = dict(source_download("migration_od", "202607", 1).raw_rows[0])
        for key, code in (("mvin", params["mvinAdmmCd"]), ("mvt", params["mvtAdmmCd"])):
            row[f"{key}AdmmCd"] = "1111053000" if code.startswith("11") else "1224051000"
        if failure == "insert":
            row["totNmprCnt"] = "999"
        return {"Response": {"head": dict(pageNo="1", numOfRows="1000", totalCount="1", resultCode="0"), "items": {"item": [row]}}}
    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    if failure == "insert":
        connection.exec_driver_sql('ALTER TABLE pg_temp.migration_od ADD CHECK ("totNmprCnt" <> \'999\')')
    if failure:
        with pytest.raises(migration_od.MigrationOdIncompleteError if failure == "scope" else IntegrityError):
            raw_orchestrator.refresh_source_period("migration_od", "202607", engine=engine, force=True, source_options={"request_sleep_seconds": 0})
        assert {table: connection.rows(table) for table in before} == before
    else:
        result = raw_orchestrator.refresh_source_period("migration_od", "202607", engine=engine, force=True, source_options={"request_sleep_seconds": 0})
        assert result.row_count == 4
        assert connection.exec_driver_sql('SELECT count(*) FROM pg_temp.migration_od WHERE "statsYm"=\'202607\'').scalar_one() == 4
        assert connection.rows("migration_od", where='"statsYm"=\'202606\'') == [r for r in before["migration_od"] if '202606' in r]


@pytest.mark.parametrize(("source", "variable"), (
    ("household", "household"), ("local_currency", "payment_amount"),
))
def test_clean_revision_controls_real_redis_cache_without_deleting_previous_result(recovery_engine, monkeypatch, source, variable):
    redis_url = os.getenv("RBI_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set RBI_TEST_REDIS_URL for the isolated Redis cache test")
    from redis import Redis
    from rural_basic_income.analysis import cache
    from rural_basic_income.analysis.specification import parse_analysis_request
    from rural_basic_income.analysis.tasks import prepare_analysis_run

    client = Redis.from_url(redis_url, decode_responses=True, socket_timeout=3)
    client.ping()
    monkeypatch.setattr(cache, "RESULT_KEY_PREFIX", f"rbi:recovery-test:{uuid.uuid4()}:")
    engine = recovery_engine
    connection = engine.connection
    for period in ("202606", "202607"):
        publish(engine, period, 10, source=source)
    clean(engine, source=source)
    payload = dict(
        outcome=dict(table=f"clean.clean_{source}", variable=variable, filters={}),
        period=dict(start="202606", end="202607", normalization_base="202606"),
        treatments=[dict(region_sido="광주", region_sigungu="서구", treatment_period="202607")],
        controls=[dict(region_sido="전남", region_sigungu="고흥군")], force=False,
    )
    request = parse_analysis_request(payload)
    loads = []
    def panel_loader(*args):
        loads.append(True)
        return object()
    def prepare():
        return prepare_analysis_run(payload=payload, request=request, connection=connection,
            cache_client=client, panel_loader=panel_loader)
    def revision():
        return cache.fetch_analysis_data_revision(connection, outcome_table=request.outcome.table)
    created = []
    def store(key, result):
        created.append(cache.result_cache_key(key))
        cache.write_cached_result(client, key, result, ttl_seconds=60)
    try:
        original_revision = revision()
        original_key = cache.make_analysis_cache_key(payload, data_revision=original_revision)
        store(original_key, {"previous": True})
        assert prepare().cached_result == {"previous": True}
        assert loads == []
        publish(engine, "202607", 200, force=True, source=source)
        assert revision() == original_revision
        assert not clean(engine, source=source).revision_changed
        assert prepare().cache_key == original_key
        clean(engine, rebuild=True, source=source)
        refreshed = prepare()
        assert refreshed.cache_key != original_key
        assert refreshed.data_revision != original_revision
        assert refreshed.cached_result is None and len(loads) == 1
        assert cache.read_cached_result(client, original_key) == {"previous": True}
        store(refreshed.cache_key, {"refreshed": True})
        assert prepare().cached_result == {"refreshed": True}
        publish(engine, "202607", 300, force=True, source=source)
        bump = clean_orchestrator.bump_clean_dataset_revision
        def fail(*args, **kwargs):
            bump(*args, **kwargs)
            raise RuntimeError("failed clean after revision bump")
        with monkeypatch.context() as scoped:
            scoped.setattr(clean_orchestrator, "bump_clean_dataset_revision", fail)
            with pytest.raises(RuntimeError):
                clean(engine, rebuild=True, source=source)
        assert prepare().cache_key == refreshed.cache_key
        assert prepare().cached_result == {"refreshed": True}
        publish(engine, "202607", 10, source="electricity")
        clean(engine, source="electricity")
        assert prepare().cache_key == refreshed.cache_key
        assert cache.read_cached_result(client, original_key) == {"previous": True}
    finally:
        if created:
            client.delete(*created)
        client.close()
