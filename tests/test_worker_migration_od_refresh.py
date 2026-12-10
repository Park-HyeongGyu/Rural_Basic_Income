from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from tempfile import TemporaryDirectory

import pytest

from rural_basic_income.worker import raw_writer
from rural_basic_income.worker import cli, clean_orchestrator, raw_orchestrator
from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import migration_od


CODES = (
    migration_od.SidoCode("1100000000", "서울", 1),
    migration_od.SidoCode("1200000000", "전남광주통합특별시", 2),
)


class AtomicEngine:
    """Record publication and model rollback independently of the downloader."""

    def __init__(self, *, existing=True):
        self.state = {
            "rows": [{"previous": "raw"}] if existing else [],
            "payloads": [{"previous": "payload"}] if existing else [],
            "status": 1 if existing else None,
            "row_count": 7 if existing else None,
        }
        self.active = False
        self.begins = 0
        self.commits = 0
        self.rollbacks = 0
        self.deletes = 0
        self.marks = 0
        self.requests = []

    @contextmanager
    def connect(self):
        yield self

    @contextmanager
    def begin(self):
        previous = copy.deepcopy(self.state)
        self.begins += 1
        self.active = True
        try:
            yield self
        except Exception:
            self.state = previous
            self.rollbacks += 1
            raise
        else:
            self.commits += 1
        finally:
            self.active = False

    def execute(self, statement, parameters):
        assert self.active
        query = str(statement)
        if "INSERT INTO raw_json.payloads" in query:
            self.state["payloads"].append({
                "request": json.loads(parameters["request_params"]),
                "response": json.loads(parameters["response_payload"]),
            })
        elif "INSERT INTO metadata.download_status" in query:
            self.state["status"] = parameters["status"]
            self.state["row_count"] = parameters["row_count"]
            self.marks += 1
        else:
            raise AssertionError(query)


@pytest.fixture
def publisher(monkeypatch, tmp_path):
    engine = AtomicEngine()
    monkeypatch.setattr(migration_od, "load_sido_codes", lambda *args, **kwargs: CODES)
    monkeypatch.setattr(raw_writer, "table_exists", lambda *args: True)
    monkeypatch.setattr(raw_writer, "create_writer_tables", lambda connection: None)
    monkeypatch.setattr(raw_writer, "ensure_raw_table", lambda *args: None)
    monkeypatch.setattr(raw_writer, "acquire_source_period_name_lock", lambda *args: None)
    monkeypatch.setattr(
        raw_writer, "successful_row_count",
        lambda connection, download: (
            engine.state["row_count"] if engine.state["status"] == 1 else None
        ),
    )

    def delete(connection, download):
        assert engine.active
        assert len(engine.requests) == 4
        engine.deletes += 1
        engine.state.update(rows=[], payloads=[], status=None, row_count=None)

    def insert(connection, download):
        assert engine.active
        engine.state["rows"].extend(download.raw_rows)

    monkeypatch.setattr(raw_writer, "delete_existing_source_period", delete)
    monkeypatch.setattr(raw_writer, "insert_raw_rows", insert)
    monkeypatch.setattr(
        migration_od, "TemporaryDirectory",
        lambda **kwargs: TemporaryDirectory(dir=tmp_path, **kwargs),
    )

    def fetch(params, **kwargs):
        assert not engine.active, "network call during publication transaction"
        engine.requests.append(dict(params))
        row = {column: "0" for column in migration_od.RAW_COLUMNS if column != "downloaded_at"}
        row.update({
            "statsYm": "202607",
            "mvinAdmmCd": params["mvinAdmmCd"][:2] + "11051500",
            "mvtAdmmCd": params["mvtAdmmCd"][:2] + "11051500",
            "totNmprCnt": "1", "maleNmprCnt": "1", "femlNmprCnt": "0",
            "male0AgeNmprCnt": "1",
        })
        return {"Response": {
            "head": {
                "pageNo": "1", "numOfRows": "1", "totalCount": "1",
                "resultCode": "0", "resultMsg": "NORMAL_SERVICE",
            },
            "items": {"item": [row]},
        }}

    monkeypatch.setattr(migration_od, "fetch_json_payload", fetch)
    return engine, fetch, tmp_path


def test_existing_success_skips_network_and_write_transaction(publisher):
    engine, _, temporary_root = publisher
    previous = copy.deepcopy(engine.state)
    result = migration_od.write_migration_od_source_period("202607", engine=engine)
    assert result.status == "skipped"
    assert result.row_count == 7
    assert engine.state == previous
    assert engine.requests == []
    assert engine.begins == 0
    assert not list(temporary_root.iterdir())


@pytest.mark.parametrize("force", [False, True])
def test_publish_waits_for_complete_download_and_preserves_payloads(publisher, force):
    engine, _, temporary_root = publisher
    if not force:
        engine.state.update(rows=[], payloads=[], status=None, row_count=None)
    result = migration_od.write_migration_od_source_period(
        "202607", engine=engine, force=force, request_sleep_seconds=0,
    )
    assert result.status == "written"
    assert result.row_count == 4
    assert engine.commits == engine.begins == engine.marks == 1
    assert engine.deletes == int(force)
    assert engine.state["status"] == 1
    assert engine.state["row_count"] == 4
    assert len(engine.state["rows"]) == len(engine.state["payloads"]) == 4
    assert {tuple(row) for row in engine.state["rows"]} == {migration_od.RAW_COLUMNS}
    for saved in engine.state["payloads"]:
        assert "serviceKey" not in saved["request"]
        assert len(saved["response"]) == 1
        assert saved["response"][0]["head"]["totalCount"] == "1"
        assert saved["response"][0]["items"][0]["statsYm"] == "202607"
    assert not list(temporary_root.iterdir())


@pytest.mark.parametrize("missing", ["destination", "origin", "both", "all"])
def test_incomplete_force_download_never_opens_write_transaction(
    publisher, monkeypatch, missing,
):
    engine, fetch, temporary_root = publisher
    previous = copy.deepcopy(engine.state)

    def incomplete(params, **kwargs):
        payload = fetch(params, **kwargs)
        absent = missing == "all" or (
            missing in {"destination", "both"} and params["mvinAdmmCd"].startswith("12")
        ) or (
            missing in {"origin", "both"} and params["mvtAdmmCd"].startswith("12")
        )
        if absent:
            payload["Response"]["head"].update(resultCode="3", totalCount="0")
            payload["Response"]["items"] = ""
        return payload

    monkeypatch.setattr(migration_od, "fetch_json_payload", incomplete)
    expected_error = SourcePeriodUnavailable if missing == "all" else migration_od.MigrationOdIncompleteError
    with pytest.raises(expected_error):
        migration_od.write_migration_od_source_period(
            "202607", engine=engine, force=True, request_sleep_seconds=0,
        )
    assert engine.state == previous
    assert engine.begins == engine.deletes == engine.marks == 0
    assert not list(temporary_root.iterdir())


def test_unavailable_scope_after_data_is_reported_as_incomplete(publisher, monkeypatch):
    engine, fetch, temporary_root = publisher
    previous = copy.deepcopy(engine.state)

    def unavailable(params, **kwargs):
        if engine.requests:
            raise SourcePeriodUnavailable("INVALID_REQUEST_PARAMETER_ERROR")
        return fetch(params, **kwargs)

    monkeypatch.setattr(migration_od, "fetch_json_payload", unavailable)
    with pytest.raises(migration_od.MigrationOdIncompleteError, match="202607"):
        migration_od.write_migration_od_source_period(
            "202607", engine=engine, force=True, request_sleep_seconds=0,
        )
    assert engine.state == previous
    assert engine.begins == 0
    assert not list(temporary_root.iterdir())


def test_individual_empty_pair_is_allowed_when_both_sidos_remain(publisher, monkeypatch):
    engine, fetch, _ = publisher

    def one_empty(params, **kwargs):
        payload = fetch(params, **kwargs)
        if params["mvinAdmmCd"].startswith("11") and params["mvtAdmmCd"].startswith("12"):
            payload["Response"]["head"].update(resultCode="3", totalCount="0")
            payload["Response"]["items"] = ""
        return payload

    monkeypatch.setattr(migration_od, "fetch_json_payload", one_empty)
    result = migration_od.write_migration_od_source_period(
        "202607", engine=engine, force=True, request_sleep_seconds=0,
    )
    assert result.row_count == 3
    assert len(engine.state["payloads"]) == 4
    assert any(p["response"][0]["head"]["resultCode"] == "3" for p in engine.state["payloads"])


def test_failed_publish_rolls_back_deletes_and_new_rows(publisher, monkeypatch):
    engine, _, temporary_root = publisher
    previous = copy.deepcopy(engine.state)

    def fail_insert(connection, download):
        if engine.state["rows"]:
            raise RuntimeError("database insert failed")
        engine.state["rows"].extend(download.raw_rows)

    monkeypatch.setattr(raw_writer, "insert_raw_rows", fail_insert)
    with pytest.raises(RuntimeError, match="database insert failed"):
        migration_od.write_migration_od_source_period(
            "202607", engine=engine, force=True, request_sleep_seconds=0,
        )
    assert engine.state == previous
    assert engine.deletes == engine.rollbacks == 1
    assert engine.commits == engine.marks == 0
    assert not list(temporary_root.iterdir())


def test_success_created_during_download_is_rechecked_before_publish(publisher, monkeypatch):
    engine, fetch, _ = publisher
    engine.state.update(rows=[], payloads=[], status=None, row_count=None)

    def other_writer_finishes(params, **kwargs):
        payload = fetch(params, **kwargs)
        if len(engine.requests) == 4:
            engine.state.update(rows=[{"other": "writer"}], status=1, row_count=9)
        return payload

    monkeypatch.setattr(migration_od, "fetch_json_payload", other_writer_finishes)
    result = migration_od.write_migration_od_source_period(
        "202607", engine=engine, request_sleep_seconds=0,
    )
    assert result.status == "skipped"
    assert result.row_count == 9
    assert engine.state["rows"] == [{"other": "writer"}]
    assert engine.deletes == engine.marks == 0


def test_latest_publishes_new_od_then_cleans_and_skips_download_on_next_run(
    publisher, monkeypatch,
):
    engine, _, _ = publisher
    engine.state.update(rows=[], payloads=[], status=None, row_count=None)
    monkeypatch.setattr(
        raw_orchestrator, "source_period_success_row_count",
        lambda *args, **kwargs: (
            engine.state["row_count"] if engine.state["status"] == 1 else None
        ),
    )
    clean_calls = []

    def clean(datasets, **kwargs):
        assert not engine.active
        assert engine.commits == 1
        assert engine.state["status"] == 1
        assert engine.state["row_count"] == 4
        selected = datasets or clean_orchestrator.DEFAULT_CLEAN_DATASETS
        assert selected.index("migration_od") < selected.index("migration_web")
        clean_calls.append(True)
        return ()

    options = dict(
        sources=("migration_od",), fallback_start_period="202607", end_period="202607",
        engine=engine, lock_update=False, clean_runner=clean,
    )
    first = cli.run_update_latest(**options)
    assert first.raw_results[0].status == "downloaded_written"
    assert len(engine.requests) == 4
    second = cli.run_update_latest(**options)
    assert second.raw_results[0].status == "skipped_existing"
    assert len(engine.requests) == 4
    assert len(clean_calls) == 2
