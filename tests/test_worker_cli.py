from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest

from rural_basic_income.config import get_settings
from rural_basic_income.worker import cli, clean_orchestrator
from rural_basic_income.worker import export as csv_export
from rural_basic_income.worker import raw_orchestrator
from rural_basic_income.worker.importers import living_population
from rural_basic_income import cli as root_cli


@pytest.fixture(autouse=True)
def disable_telegram_notifications(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENABLE_SUCCESS_TELEGRAM", "false")
    monkeypatch.setenv("ENABLE_FAILURE_TELEGRAM", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class LockingConnection:
    def __init__(self, *, lock_result: bool) -> None:
        self.lock_result = lock_result
        self.calls: list[tuple[str, object]] = []

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.calls.append((sql, parameters))
        if "pg_try_advisory_lock" in sql:
            return ScalarResult(self.lock_result)
        return ScalarResult(True)


class LockingConnectionContext:
    def __init__(self, connection: LockingConnection) -> None:
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, exc_type, exc, traceback):
        return False


class LockingEngine:
    def __init__(self, connection: LockingConnection) -> None:
        self.connection = connection

    def connect(self):
        return LockingConnectionContext(self.connection)


def make_export_result(base_dir: str = "/tmp/rbi-export") -> csv_export.ExportRunResult:
    return csv_export.ExportRunResult(
        csv=csv_export.ExportResult(
            export_dir=Path(base_dir) / "csv",
            tables=(
                csv_export.ExportTableResult(
                    schema_name="clean",
                    table_name="clean_population",
                    file_path=Path(base_dir) / "csv" / "clean_population.csv",
                    row_count=1,
                ),
            ),
        ),
    )


def test_split_option_values_accepts_commas_and_repeated_values() -> None:
    assert cli.split_option_values(
        ("population,mover", " electricity ", "local_currency,"),
    ) == (
        "population",
        "mover",
        "electricity",
        "local_currency",
    )


def test_main_normalizes_argv0_while_command_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_argv0: list[str] = []

    def status_command(args) -> int:
        observed_argv0.append(sys.argv[0])
        return 0

    monkeypatch.setattr(sys, "argv", ["/tmp/한글/rbi", "status"])
    monkeypatch.setattr(cli, "configure_logging", lambda log_level: None)
    monkeypatch.setattr(cli, "run_status_command", status_command)

    assert cli.main(prog="rbi") == 0
    assert observed_argv0 == ["rbi"]
    assert sys.argv[0] == "/tmp/한글/rbi"


def test_root_cli_normalizes_argv0_before_worker_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[tuple[str, tuple[str, ...], str]] = []

    def worker_main(argv, *, prog: str) -> int:
        observed.append((sys.argv[0], tuple(argv), prog))
        return 0

    monkeypatch.setattr(sys, "argv", ["/tmp/한글/rbi", "status"])
    monkeypatch.setattr(cli, "main", worker_main)

    assert root_cli.main() == 0
    assert observed == [("rbi", ("status",), "rbi")]
    assert sys.argv[0] == "/tmp/한글/rbi"


def test_run_update_runs_raw_then_clean_with_selected_options() -> None:
    calls: list[tuple[str, Any]] = []
    output = io.StringIO()
    engine = object()

    def raw_runner(
        start_period,
        end_period,
        *,
        sources=None,
        engine=None,
        force=False,
    ):
        calls.append(
            (
                "raw",
                start_period,
                end_period,
                tuple(sources or ()),
                engine,
                force,
            )
        )
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="population",
                period="202601",
                status="downloaded_written",
                row_count=10,
            ),
        )

    def clean_runner(datasets=None, *, engine=None):
        calls.append(("clean", tuple(datasets or ()), engine))
        return (
            clean_orchestrator.CleanDatasetResult(
                dataset_name="population",
                sql_file=Path("clean_population.sql"),
                statement_count=16,
            ),
        )

    result = cli.run_update(
        start_period="202601",
        end_period="202602",
        sources=("population",),
        datasets=("population",),
        force_raw=True,
        engine=engine,
        raw_runner=raw_runner,
        clean_runner=clean_runner,
        output=output,
        lock_update=False,
    )

    assert calls == [
        ("raw", "202601", "202602", ("population",), engine, True),
        ("clean", ("population",), engine),
    ]
    assert result.raw_results[0].row_count == 10
    assert result.clean_results[0].statement_count == 16
    assert "202601 population: downloaded_written rows=10" in output.getvalue()
    assert "population: clean_population.sql statements=16" in output.getvalue()


def test_run_update_exports_when_raw_was_written() -> None:
    calls: list[tuple[str, Any]] = []
    output = io.StringIO()
    engine = object()

    def raw_runner(*args, **kwargs):
        calls.append(("raw", kwargs["engine"]))
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="population",
                period="202601",
                status="downloaded_written",
                row_count=10,
            ),
        )

    def clean_runner(*args, **kwargs):
        calls.append(("clean", kwargs["engine"]))
        return ()

    def export_runner(**kwargs):
        calls.append(
            (
                "export",
                kwargs["engine"],
                kwargs["export_csv_dir"],
                kwargs["export_dta_dir"],
            )
        )
        return make_export_result()

    result = cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=engine,
        raw_runner=raw_runner,
        clean_runner=clean_runner,
        export_requested=True,
        export_csv_dir="/tmp/rbi-export",
        export_dta_dir="/tmp/rbi-export-dta",
        export_runner=export_runner,
        output=output,
        lock_update=False,
    )

    assert calls == [
        ("raw", engine),
        ("clean", engine),
        ("export", engine, "/tmp/rbi-export", "/tmp/rbi-export-dta"),
    ]
    assert result.export_result is not None
    assert "csv: /tmp/rbi-export/csv" in output.getvalue()
    assert "clean.clean_population: clean_population.csv rows=1" in output.getvalue()


def test_run_update_skips_export_when_nothing_was_written_and_csv_exists(
    tmp_path: Path,
) -> None:
    output = io.StringIO()
    csv_dir = tmp_path / "csv"
    dta_dir = tmp_path / "dta"
    csv_dir.mkdir()
    (csv_dir / "clean_population.csv").write_text("date,population\n", encoding="utf-8")

    def raw_runner(*args, **kwargs):
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="population",
                period="202601",
                status="skipped_existing",
                row_count=10,
            ),
        )

    def fail_export_runner(**kwargs):
        raise AssertionError("export should not run without raw writes")

    result = cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=object(),
        raw_runner=raw_runner,
        clean_runner=lambda *args, **kwargs: (),
        export_requested=True,
        export_csv_dir=str(csv_dir),
        export_dta_dir=str(dta_dir),
        export_runner=fail_export_runner,
        output=output,
        lock_update=False,
    )

    assert result.export_result is None
    assert "skipped: no data changes and export files exist" in output.getvalue()


def test_run_update_exports_when_export_files_are_missing(tmp_path: Path) -> None:
    calls: list[str] = []
    output = io.StringIO()
    csv_dir = tmp_path / "csv"
    dta_dir = tmp_path / "dta"
    csv_dir.mkdir()
    dta_dir.mkdir()

    def raw_runner(*args, **kwargs):
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="population",
                period="202601",
                status="skipped_existing",
                row_count=10,
            ),
        )

    def export_runner(**kwargs):
        calls.append("export")
        assert kwargs["export_csv_dir"] == str(csv_dir)
        assert kwargs["export_dta_dir"] == str(dta_dir)
        return make_export_result(str(tmp_path))

    result = cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=object(),
        raw_runner=raw_runner,
        clean_runner=lambda *args, **kwargs: (),
        export_requested=True,
        export_csv_dir=str(csv_dir),
        export_dta_dir=str(dta_dir),
        export_runner=export_runner,
        output=output,
        lock_update=False,
    )

    assert calls == ["export"]
    assert result.export_result is not None
    assert f"csv: {csv_dir}" in output.getvalue()


def test_run_status_prints_raw_and_manual_import_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = io.StringIO()
    engine = LockingEngine(LockingConnection(lock_result=True))
    living_status = living_population.LivingPopulationImportStatus(
        status="clean_committed",
        original_filename="living.csv",
        min_period="202401",
        max_period="202603",
        period_count=27,
        raw_row_count=92448,
    )

    monkeypatch.setattr(
        raw_orchestrator,
        "source_last_success_period",
        lambda source_name, *, engine: "202606",
    )
    monkeypatch.setattr(
        living_population,
        "fetch_latest_import_status",
        lambda connection: living_status,
    )

    result = cli.run_status(
        sources=("population",),
        engine=engine,
        output=output,
    )

    assert result.source_statuses == (("population", "202606"),)
    assert result.living_population_status == living_status
    assert "population: last_success=202606" in output.getvalue()
    assert "living_population: status=clean_committed" in output.getvalue()


def test_run_update_exports_when_clean_changed(tmp_path: Path) -> None:
    calls: list[str] = []
    output = io.StringIO()
    csv_dir = tmp_path / "csv"
    dta_dir = tmp_path / "dta"
    csv_dir.mkdir()
    dta_dir.mkdir()
    (csv_dir / "clean_population.csv").write_text("date,population\n", encoding="utf-8")
    (dta_dir / "clean_population.dta").write_bytes(b"dta")

    def raw_runner(*args, **kwargs):
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="population",
                period="202601",
                status="skipped_existing",
                row_count=10,
            ),
        )

    def clean_runner(*args, **kwargs):
        return (
            clean_orchestrator.CleanDatasetResult(
                dataset_name="population",
                sql_file=Path("clean_population.sql"),
                statement_count=16,
                affected_row_count=3,
                revision=2,
                revision_changed=True,
            ),
        )

    def export_runner(**kwargs):
        calls.append("export")
        return make_export_result(str(tmp_path))

    result = cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=object(),
        raw_runner=raw_runner,
        clean_runner=clean_runner,
        export_requested=True,
        export_csv_dir=str(csv_dir),
        export_dta_dir=str(dta_dir),
        export_runner=export_runner,
        output=output,
        lock_update=False,
    )

    assert calls == ["export"]
    assert result.export_result is not None


def test_run_update_skips_export_when_only_web_clean_changed(
    tmp_path: Path,
) -> None:
    output = io.StringIO()
    csv_dir = tmp_path / "csv"
    dta_dir = tmp_path / "dta"
    csv_dir.mkdir()
    dta_dir.mkdir()
    (csv_dir / "clean_population.csv").write_text("date,population\n", encoding="utf-8")
    (dta_dir / "clean_population.dta").write_bytes(b"dta")

    def raw_runner(*args, **kwargs):
        return (
            raw_orchestrator.RawRefreshResult(
                source_name="migration_od",
                period="202601",
                status="skipped_existing",
                row_count=10,
            ),
        )

    def clean_runner(*args, **kwargs):
        return (
            clean_orchestrator.CleanDatasetResult(
                dataset_name="migration_web",
                sql_file=Path("clean_migration_web.sql"),
                statement_count=22,
                affected_row_count=14144,
                revision=1,
                revision_changed=True,
            ),
        )

    def fail_export_runner(**kwargs):
        raise AssertionError("web-only clean changes should not trigger export")

    result = cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=object(),
        raw_runner=raw_runner,
        clean_runner=clean_runner,
        export_requested=True,
        export_csv_dir=str(csv_dir),
        export_dta_dir=str(dta_dir),
        export_runner=fail_export_runner,
        output=output,
        lock_update=False,
    )

    assert result.export_result is None
    assert "skipped: no data changes and export files exist" in output.getvalue()


def test_run_import_living_population_runs_importer_and_export() -> None:
    calls: list[tuple[str, Any]] = []
    output = io.StringIO()
    engine = object()

    def importer(file_path, **kwargs):
        calls.append(("importer", file_path, kwargs["engine"], kwargs["force_raw"]))
        return living_population.LivingPopulationImportResult(
            source_name="living_population",
            file_path=Path(file_path),
            sha256="abcdef1234567890",
            periods=("202401", "202402"),
            raw_row_count=16,
            raw_status="raw_committed",
            clean_results=(
                clean_orchestrator.CleanDatasetResult(
                    dataset_name="living_population",
                    sql_file=Path("clean_living_population.sql"),
                    statement_count=8,
                    affected_row_count=4,
                    revision=1,
                    revision_changed=True,
                ),
            ),
        )

    def export_runner(**kwargs):
        calls.append(("export", kwargs["engine"]))
        return make_export_result()

    result = cli.run_import_living_population(
        file_path="/imports/living.csv",
        force_raw=True,
        engine=engine,
        importer=importer,
        export_requested=True,
        export_runner=export_runner,
        output=output,
        lock_update=False,
    )

    assert result.export_result is not None
    assert calls == [
        ("importer", "/imports/living.csv", engine, True),
        ("export", engine),
    ]
    assert "living_population: raw_committed periods=202401-202402" in output.getvalue()


def test_run_update_latest_uses_configured_default_start_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        raw_orchestrator,
        "default_latest_start_period",
        lambda: "202401",
    )

    def raw_latest_runner(**kwargs):
        calls.append(kwargs)
        return ()

    cli.run_update_latest(
        engine=object(),
        raw_latest_runner=raw_latest_runner,
        clean_runner=lambda *args, **kwargs: (),
        output=io.StringIO(),
        lock_update=False,
    )

    assert calls[0]["fallback_start_period"] == "202401"


def test_run_update_latest_start_period_overrides_configured_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        raw_orchestrator,
        "default_latest_start_period",
        lambda: "202401",
    )

    def raw_latest_runner(**kwargs):
        calls.append(kwargs)
        return ()

    cli.run_update_latest(
        fallback_start_period="202405",
        engine=object(),
        raw_latest_runner=raw_latest_runner,
        clean_runner=lambda *args, **kwargs: (),
        output=io.StringIO(),
        lock_update=False,
    )

    assert calls[0]["fallback_start_period"] == "202405"


def test_run_update_uses_update_overlap_lock() -> None:
    calls: list[str] = []
    connection = LockingConnection(lock_result=True)
    engine = LockingEngine(connection)

    def raw_runner(*args, **kwargs):
        calls.append("raw")
        return ()

    def clean_runner(*args, **kwargs):
        calls.append("clean")
        return ()

    cli.run_update(
        start_period="202601",
        end_period="202601",
        engine=engine,
        raw_runner=raw_runner,
        clean_runner=clean_runner,
        output=io.StringIO(),
    )

    assert calls == ["raw", "clean"]
    assert any("pg_try_advisory_lock" in call[0] for call in connection.calls)
    assert any("pg_advisory_unlock" in call[0] for call in connection.calls)


def test_run_update_rejects_overlapping_update() -> None:
    connection = LockingConnection(lock_result=False)
    engine = LockingEngine(connection)

    def fail_raw_runner(*args, **kwargs):
        raise AssertionError("raw runner should not start without update lock")

    with pytest.raises(cli.WorkerCliError, match="already running"):
        cli.run_update(
            start_period="202601",
            end_period="202601",
            engine=engine,
            raw_runner=fail_raw_runner,
            output=io.StringIO(),
        )


def test_update_command_parses_sources_and_datasets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_update(**kwargs):
        calls.append(kwargs)
        return cli.WorkerUpdateResult(raw_results=(), clean_results=())

    monkeypatch.setattr(cli, "run_update", fake_run_update)
    exit_code = cli.main(
        (
            "update",
            "--start-period",
            "202601",
            "--end-period",
            "202602",
            "--sources",
            "population,mover",
            "--sources",
            "electricity",
            "--datasets",
            "population",
            "--datasets",
            "electricity,local_currency",
            "--force-raw",
            "--export",
            "--export-csv-dir",
            "/tmp/rbi-export",
            "--export-dta-dir",
            "/tmp/rbi-export-dta",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "start_period": "202601",
            "end_period": "202602",
            "sources": ("population", "mover", "electricity"),
            "datasets": ("population", "electricity", "local_currency"),
            "force_raw": True,
            "export_requested": True,
            "export_csv_dir": "/tmp/rbi-export",
            "export_dta_dir": "/tmp/rbi-export-dta",
        }
    ]


def test_update_command_uses_default_sources_and_datasets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_update(**kwargs):
        calls.append(kwargs)
        return cli.WorkerUpdateResult(raw_results=(), clean_results=())

    monkeypatch.setattr(cli, "run_update", fake_run_update)
    exit_code = cli.main(
        (
            "update",
            "--start-period",
            "202601",
            "--end-period",
            "202601",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "start_period": "202601",
            "end_period": "202601",
            "sources": None,
            "datasets": None,
            "force_raw": False,
            "export_requested": False,
            "export_csv_dir": None,
            "export_dta_dir": None,
        }
    ]


def test_update_command_accepts_legacy_force_as_raw_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_update(**kwargs):
        calls.append(kwargs)
        return cli.WorkerUpdateResult(raw_results=(), clean_results=())

    monkeypatch.setattr(cli, "run_update", fake_run_update)
    exit_code = cli.main(
        (
            "update",
            "--start-period",
            "202601",
            "--end-period",
            "202601",
            "--force",
        )
    )

    assert exit_code == 0
    assert calls[0]["force_raw"] is True
    assert calls[0]["export_requested"] is False


def test_update_latest_command_calls_latest_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_update_latest(**kwargs):
        calls.append(kwargs)
        return cli.WorkerUpdateResult(raw_results=(), clean_results=())

    monkeypatch.setattr(cli, "run_update_latest", fake_run_update_latest)
    exit_code = cli.main(
        (
            "update",
            "--latest",
            "--start-period",
            "202501",
            "--end-period",
            "202606",
            "--sources",
            "population",
            "--datasets",
            "population",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "sources": ("population",),
            "datasets": ("population",),
            "fallback_start_period": "202501",
            "end_period": "202606",
            "force_raw": False,
            "export_requested": False,
            "export_csv_dir": None,
            "export_dta_dir": None,
        }
    ]


def test_update_command_requires_periods_without_latest() -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(("update", "--sources", "population"))

    assert exc_info.value.code == 2


@pytest.mark.parametrize("latest", [False, True])
def test_raw_only_skips_clean_and_still_exports(latest):
    calls = []
    raw_result = (raw_orchestrator.RawRefreshResult(
        "housing_apartment_sale", "202401", "downloaded_written", 2,
    ),)
    def raw(*args, **kwargs):
        calls.append("raw")
        return raw_result
    def clean(*args, **kwargs):
        raise AssertionError("raw-only must not run clean")
    def export(**kwargs):
        calls.append("export")
        return make_export_result()
    kwargs = dict(engine=object(), raw_only=True, clean_runner=clean,
                  export_requested=True, export_runner=export,
                  output=io.StringIO(), lock_update=False)
    if latest:
        result = cli.run_update_latest(raw_latest_runner=raw, **kwargs)
    else:
        result = cli.run_update(start_period="202401", end_period="202401", raw_runner=raw, **kwargs)
    assert result.raw_results == raw_result and result.clean_results == ()
    assert calls == ["raw", "export"]


def test_update_housing_group_and_raw_only_cli(monkeypatch):
    from rural_basic_income.worker.sources import housing
    calls = []
    monkeypatch.setattr(cli, "run_update_latest", lambda **kwargs: calls.append(kwargs))
    assert cli.main(("update", "--latest", "--sources", "housing", "--raw-only", "--export")) == 0
    assert calls[0]["sources"] == housing.SOURCE_NAMES
    assert calls[0]["raw_only"] and calls[0]["export_requested"]


def test_raw_only_rejects_clean_selection_before_database(monkeypatch):
    monkeypatch.setattr(cli, "get_engine", lambda: pytest.fail("no database"))
    with pytest.raises(cli.WorkerCliError, match="cannot be combined"):
        cli.run_update_latest(raw_only=True, datasets=("population",))


def test_main_sends_success_notification_for_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    monkeypatch.setattr(cli, "configure_logging", lambda log_level: None)
    monkeypatch.setattr(cli, "run_update_command", lambda args: 0)
    monkeypatch.setattr(
        cli.worker_notify,
        "notify_worker_command_success",
        lambda **kwargs: calls.append(("success", kwargs)),
    )
    monkeypatch.setattr(
        cli.worker_notify,
        "notify_worker_command_failure",
        lambda **kwargs: calls.append(("failure", kwargs)),
    )

    assert cli.main(("update", "--latest")) == 0

    assert len(calls) == 1
    assert calls[0][0] == "success"
    assert calls[0][1]["command"] == "update"
    assert calls[0][1]["argv"] == ("update", "--latest")
    assert calls[0][1]["duration_seconds"] >= 0


def test_main_sends_failure_notification_for_unexpected_update_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    error = RuntimeError("boom")

    def fail_update_command(args):
        raise error

    monkeypatch.setattr(cli, "configure_logging", lambda log_level: None)
    monkeypatch.setattr(cli, "run_update_command", fail_update_command)
    monkeypatch.setattr(
        cli.worker_notify,
        "notify_worker_command_success",
        lambda **kwargs: calls.append(("success", kwargs)),
    )
    monkeypatch.setattr(
        cli.worker_notify,
        "notify_worker_command_failure",
        lambda **kwargs: calls.append(("failure", kwargs)),
    )

    with pytest.raises(RuntimeError, match="boom"):
        cli.main(("update", "--latest"))

    assert len(calls) == 1
    assert calls[0][0] == "failure"
    assert calls[0][1]["command"] == "update"
    assert calls[0][1]["argv"] == ("update", "--latest")
    assert calls[0][1]["error"] is error


def test_latest_incomplete_od_reaches_failure_alert_and_stops_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = []
    clean_calls = []
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)
    monkeypatch.setattr(
        raw_orchestrator, "source_period_success_row_count", lambda *args, **kwargs: None,
    )

    def incomplete(period, **kwargs):
        try:
            raise raw_orchestrator.SourcePeriodUnavailable("temporary API failure")
        except raw_orchestrator.SourcePeriodUnavailable as exc:
            raise raw_orchestrator.migration_od.MigrationOdIncompleteError(
                f"period={period} missing_destination_sidos=['전남광주통합특별시(1200000000)']"
            ) from exc

    monkeypatch.setattr(
        raw_orchestrator.migration_od, "write_migration_od_source_period", incomplete,
    )

    def run(args):
        cli.run_update_latest(
            engine=object(), lock_update=False,
            raw_latest_runner=lambda **kwargs: (
                raw_orchestrator.refresh_source_period("migration_od", "202607", engine=object()),
            ),
            clean_runner=lambda *args, **kwargs: clean_calls.append(True),
        )
        return 0

    monkeypatch.setattr(cli, "run_update_command", run)
    monkeypatch.setattr(
        cli.worker_notify, "notify_worker_command_success",
        lambda **kwargs: alerts.append(("success", kwargs)),
    )
    monkeypatch.setattr(
        cli.worker_notify, "notify_worker_command_failure",
        lambda **kwargs: alerts.append(("failure", kwargs)),
    )
    with pytest.raises(raw_orchestrator.migration_od.MigrationOdIncompleteError):
        cli.main(("update", "--latest"))
    assert clean_calls == []
    assert len(alerts) == 1
    assert alerts[0][0] == "failure"
    assert "202607" in str(alerts[0][1]["error"])
    assert "1200000000" in str(alerts[0][1]["error"])


def test_clean_command_parses_rebuild_periods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_clean(**kwargs):
        calls.append(kwargs)
        return ()

    monkeypatch.setattr(cli, "run_clean", fake_run_clean)
    exit_code = cli.main(
        (
            "clean",
            "--datasets",
            "electricity,local_currency",
            "--rebuild",
            "--start-period",
            "202601",
            "--end-period",
            "202602",
            "--export",
            "--export-csv-dir",
            "/tmp/rbi-export",
            "--export-dta-dir",
            "/tmp/rbi-export-dta",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "datasets": ("electricity", "local_currency"),
            "rebuild": True,
            "start_period": "202601",
            "end_period": "202602",
            "export_requested": True,
            "export_csv_dir": "/tmp/rbi-export",
            "export_dta_dir": "/tmp/rbi-export-dta",
        }
    ]


def test_export_command_runs_current_db_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_export(**kwargs):
        calls.append(kwargs)
        return make_export_result()

    monkeypatch.setattr(cli, "run_export", fake_run_export)
    exit_code = cli.main(
        (
            "export",
            "--export-csv-dir",
            "/tmp/rbi-export",
            "--export-dta-dir",
            "/tmp/rbi-export-dta",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "export_csv_dir": "/tmp/rbi-export",
            "export_dta_dir": "/tmp/rbi-export-dta",
        }
    ]


def test_import_living_population_command_parses_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_import_living_population(**kwargs):
        calls.append(kwargs)
        return cli.WorkerImportResult(
            import_result=living_population.LivingPopulationImportResult(
                source_name="living_population",
                file_path=Path(kwargs["file_path"]),
                sha256="abcdef123456",
                periods=("202401",),
                raw_row_count=8,
                raw_status="raw_committed",
                clean_results=(),
            )
        )

    monkeypatch.setattr(
        cli,
        "run_import_living_population",
        fake_run_import_living_population,
    )
    exit_code = cli.main(
        (
            "import",
            "living-population",
            "--file",
            "/imports/living.csv",
            "--force-raw",
            "--export",
            "--export-csv-dir",
            "/tmp/rbi-export",
            "--export-dta-dir",
            "/tmp/rbi-export-dta",
        )
    )

    assert exit_code == 0
    assert calls == [
        {
            "file_path": "/imports/living.csv",
            "force_raw": True,
            "export_requested": True,
            "export_csv_dir": "/tmp/rbi-export",
            "export_dta_dir": "/tmp/rbi-export-dta",
        }
    ]


def test_status_command_parses_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_run_status(**kwargs):
        calls.append(kwargs)
        return cli.WorkerStatusResult(
            source_statuses=(),
            living_population_status=living_population.LivingPopulationImportStatus(),
        )

    monkeypatch.setattr(cli, "run_status", fake_run_status)
    exit_code = cli.main(("status", "--sources", "population,mover"))

    assert exit_code == 0
    assert calls == [{"sources": ("population", "mover")}]
