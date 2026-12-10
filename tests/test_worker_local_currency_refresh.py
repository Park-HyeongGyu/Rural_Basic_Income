from __future__ import annotations

import copy
import io
import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from rural_basic_income.worker import cli, raw_orchestrator, raw_writer
from rural_basic_income.worker.download import SourcePeriodUnavailable
from rural_basic_income.worker.sources import local_currency


class AtomicEngine:
    def __init__(self):
        self.state = {"raw": ["old raw"], "payloads": ["old payload"], "success": 7}
        self.active = False
        self.begins = self.commits = self.rollbacks = 0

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
            self.state["payloads"].extend(
                json.loads(p["response_payload"]) for p in parameters
            )
        elif 'INSERT INTO raw."local_currency"' in query:
            self.state["raw"].extend(parameters)
        elif "INSERT INTO metadata.download_status" in query:
            self.state["success"] = parameters["row_count"]
        else:
            raise AssertionError(query)


def set_clock(monkeypatch, value):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return value.astimezone(tz)

    monkeypatch.setattr(local_currency, "datetime", Clock)


@pytest.fixture
def publisher(monkeypatch):
    engine = AtomicEngine()
    requests, unavailable = [], []
    pages = [dict(
        page=page, perPage=1, currentCount=1, matchCount=2, totalCount=999,
        data=[dict(
            crtr_ym="202609", usage_rgn_cd="29140", emd_cd=f"29140{page:03d}",
            emd_nm=None, par_ag="02", par_gend="F", stlm_amt=page * 100,
            stlm_nocs=page, card_use_amt=page * 100, mbl_use_amt=0, mbl_user_cnt=0,
        )],
    ) for page in (1, 2)]

    def fetch(base_url, params, **kwargs):
        assert not engine.active, "Network fetch must finish before publication"
        requests.append(dict(params))
        result = pages[int(params["page"]) - 1]
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)

    def delete(connection, download):
        assert engine.active
        assert len(requests) == 2
        engine.state = {"raw": [], "payloads": [], "success": None}

    monkeypatch.setattr(local_currency, "fetch_json_payload", fetch)
    monkeypatch.setattr(raw_orchestrator, "source_period_success_row_count", lambda *a, **k: engine.state["success"])
    monkeypatch.setattr(raw_writer, "successful_row_count", lambda *a, **k: engine.state["success"])
    monkeypatch.setattr(raw_writer, "create_writer_tables", lambda *a: None)
    monkeypatch.setattr(raw_writer, "ensure_raw_table", lambda *a: None)
    monkeypatch.setattr(raw_writer, "acquire_source_period_lock", lambda *a: None)
    monkeypatch.setattr(raw_writer, "delete_existing_source_period", delete)
    monkeypatch.setattr(raw_writer, "mark_source_period_unavailable", lambda **k: unavailable.append(k))
    set_clock(monkeypatch, datetime(2026, 10, 5, tzinfo=UTC))
    return engine, pages, requests, unavailable


def refresh(engine, *, force=False):
    return raw_orchestrator.refresh_source_period(
        "local_currency", "202609", engine=engine, force=force,
        source_options={"request_sleep_seconds": 0},
    )


def test_success_is_skipped_without_network_or_write_transaction(publisher):
    engine, _, requests, unavailable = publisher
    before = copy.deepcopy(engine.state)
    assert refresh(engine).status == "skipped_existing"
    assert engine.state == before
    assert engine.begins == 0
    assert requests == unavailable == []


def test_force_publishes_all_pages_then_skips_next_run(publisher):
    engine, _, requests, unavailable = publisher
    result = refresh(engine, force=True)
    assert result.status == "downloaded_written"
    assert result.row_count == engine.state["success"] == 2
    assert len(engine.state["payloads"]) == len(engine.state["raw"]) == 2
    assert [r["col_9"] for r in engine.state["raw"]] == ["100", "200"]
    assert engine.begins == engine.commits == 1
    assert unavailable == []
    assert refresh(engine).status == "skipped_existing"
    assert len(requests) == 2


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["unavailable", "count", "html"])
def test_partial_download_never_reaches_writer_or_unavailable_status(publisher, existing, failure):
    engine, pages, _, unavailable = publisher
    if not existing:
        engine.state = {"raw": [], "payloads": [], "success": None}
    before = copy.deepcopy(engine.state)
    if failure == "unavailable":
        pages[1] = SourcePeriodUnavailable("no data")
    elif failure == "count":
        pages[1]["matchCount"] = 3
    else:
        pages[1] = local_currency.DataGoKrApiError("response was not valid JSON")
    with pytest.raises(local_currency.LocalCurrencyIncompleteError) as caught:
        refresh(engine, force=existing)
    assert raw_orchestrator.source_period_unavailable_message(caught.value) is None
    assert engine.state == before
    assert engine.begins == 0
    assert unavailable == []


def test_failed_publish_rolls_back_forced_delete(publisher, monkeypatch):
    engine, _, _, unavailable = publisher
    before = copy.deepcopy(engine.state)

    def fail(*args):
        assert engine.active
        assert engine.state["success"] is None
        assert len(engine.state["payloads"]) == 2
        raise RuntimeError("insert failed")

    monkeypatch.setattr(raw_writer, "insert_raw_rows", fail)
    with pytest.raises(RuntimeError, match="insert failed"):
        refresh(engine, force=True)
    assert engine.state == before
    assert engine.rollbacks == 1
    assert unavailable == []


@pytest.mark.parametrize("existing", [False, True])
def test_before_fifth_waits_and_preserves_existing_success(publisher, monkeypatch, existing):
    engine, _, requests, unavailable = publisher
    if not existing:
        engine.state = {"raw": [], "payloads": [], "success": None}
    before = copy.deepcopy(engine.state)
    set_clock(monkeypatch, datetime(2026, 10, 4, 14, 59, tzinfo=UTC))
    result = refresh(engine, force=True)
    assert result.status == ("skipped_unavailable_existing" if existing else "skipped_unavailable")
    assert engine.state == before
    assert requests == []
    assert engine.begins == 0
    assert len(unavailable) == (0 if existing else 1)
    if unavailable:
        assert "2026-10-05T00:00:00+09:00" in unavailable[0]["error_message"]
    set_clock(monkeypatch, datetime(2026, 10, 4, 15, tzinfo=UTC))
    assert refresh(engine, force=existing).status == "downloaded_written"


def test_waiting_month_does_not_block_other_sources(publisher, monkeypatch):
    engine, _, requests, unavailable = publisher
    engine.state = {"raw": [], "payloads": [], "success": None}
    set_clock(monkeypatch, datetime(2026, 10, 4, 14, 59, tzinfo=UTC))
    calls = []

    def other_source(period, **kwargs):
        calls.append(period)
        raise SourcePeriodUnavailable("not published yet")

    monkeypatch.setitem(raw_orchestrator.SOURCE_DOWNLOADERS, "electricity", other_source)
    results = raw_orchestrator.refresh_raw_period(
        "202609", sources=("local_currency", "electricity"), engine=engine,
    )
    assert [r.source_name for r in results] == ["local_currency", "electricity"]
    assert all(r.unavailable for r in results)
    assert calls == ["202609"]
    assert requests == []


def test_latest_flow_publishes_then_cleans_and_next_run_skips_raw(publisher):
    engine, _, requests, _ = publisher
    engine.state = {"raw": [], "payloads": [], "success": None}
    clean_calls = []

    def clean(datasets, **kwargs):
        assert engine.state["success"] == 2
        assert engine.commits == 1
        clean_calls.append(datasets)
        return ()

    def latest(**kwargs):
        return raw_orchestrator.refresh_raw_latest(
            **kwargs, source_options={"local_currency": {"request_sleep_seconds": 0}},
        )

    for expected in ("downloaded_written", "skipped_existing"):
        result = cli.run_update_latest(
            sources=("local_currency",), datasets=("local_currency",),
            fallback_start_period="202609", end_period="202609",
            engine=engine, lock_update=False, raw_latest_runner=latest,
            clean_runner=clean, output=io.StringIO(),
        )
        assert result.raw_results[0].status == expected
    assert clean_calls == [("local_currency",), ("local_currency",)]
    assert len(requests) == 2


def test_incomplete_collection_reaches_failure_alert_and_stops_clean(publisher, monkeypatch):
    engine, pages, _, _ = publisher
    engine.state = {"raw": [], "payloads": [], "success": None}
    pages[1] = SourcePeriodUnavailable("no data")
    alerts, clean_calls = [], []

    def run(args):
        cli.run_update_latest(
            engine=engine, lock_update=False,
            raw_latest_runner=lambda **kwargs: (refresh(engine),),
            clean_runner=lambda *a, **k: clean_calls.append(True),
        )
        return 0

    monkeypatch.setattr(cli, "configure_logging", lambda *a: None)
    monkeypatch.setattr(cli, "run_update_command", run)
    monkeypatch.setattr(cli.worker_notify, "notify_worker_command_success", lambda **k: alerts.append(("success", k)))
    monkeypatch.setattr(cli.worker_notify, "notify_worker_command_failure", lambda **k: alerts.append(("failure", k)))
    with pytest.raises(local_currency.LocalCurrencyIncompleteError):
        cli.main(("update", "--latest"))
    assert clean_calls == []
    assert len(alerts) == 1
    assert alerts[0][0] == "failure"
    assert "period=202609 page=2" in str(alerts[0][1]["error"])
