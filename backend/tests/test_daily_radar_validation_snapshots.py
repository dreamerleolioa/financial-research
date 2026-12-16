from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from io import BytesIO
import re
import sys
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import pytest

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, event, func, select, update
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar import maintenance_router, validation_snapshots as snapshots
from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.validation_read import read_observation_validation
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarForwardValidationResult, DailyRadarPreparedRun, DailyRadarRun,
    daily_radar_validation_read_snapshots as table,
)
from ai_stock_sentinel.db.session import Base, get_db
from ai_stock_sentinel.operations import schema
from radar_calendar_support import calendar
from test_daily_radar_validation_read import add_calendar, add_candidate, add_result, add_run, storage
from test_gcp_migration import pg17  # noqa: F401

AS_OF = date(2026, 6, 30)
SCOPE = dict(market="TW", as_of_date=AS_OF, lookback_days=90)
WARM_ENDPOINT = "/internal/daily-radar/validation/warm-snapshots"


def test_snapshot_revision_is_online_eligible():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    report = schema.classify(scripts, ["f07b8c9d0e1f"])
    assert report["status"] == "migration_required"
    assert report["online_eligible"] is True
    assert report["expected_revisions"] == ["a1b2c3d4e5f7"]
    assert report["pending_revisions"] == ["a1b2c3d4e5f7"]


def test_public_snapshot_hit_and_source_change(storage):
    session, client, engine = storage
    table.create(session.connection())
    candidate = add_candidate(session, add_run(session))
    session.commit()
    expected = read_observation_validation(session, **SCOPE).model_dump(mode="json")
    before = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert snapshots.warm_validation_read_snapshots(session, as_of_date=AS_OF, lookback_days_list=[90])["warmed"] == [90]
    session.commit()

    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, p, ctx, many: statements.append(sql.lower()))
    with patch.object(snapshots, "read_observation_validation", side_effect=AssertionError("snapshot missed")):
        response = client.get("/daily-radar/validation")
    assert response.status_code == 200 and response.json() == expected
    assert any("daily_radar_validation_read_snapshots.payload" in sql for sql in statements)
    assert all("daily_radar_forward_validation_results.outcome" not in sql
               and not re.search(r"(?:select|,)\s+daily_radar_prepared_runs\.step_statuses\b(?!\s*(?:->|\[))", sql) for sql in statements)
    assert not any(sql.lstrip().startswith(("insert", "update", "delete")) for sql in statements)

    add_result(session, candidate)
    session.commit()
    after_result = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert after_result != before
    add_calendar(session)
    session.commit()
    assert snapshots.compute_validation_source_watermark(session, **SCOPE) != after_result
    current = read_observation_validation(session, **SCOPE).model_dump(mode="json")
    statements.clear()
    assert client.get("/daily-radar/validation").json() == current != expected
    assert not any(sql.lstrip().startswith(("insert", "update", "delete")) for sql in statements)
    assert session.scalar(select(table.c.source_watermark)) == before


@pytest.mark.parametrize("version", ["v2", "v3", "v4"])
def test_legacy_snapshot_is_bypassed_and_v5_preserves_recent_examples(storage, version):
    session, client, _ = storage
    table.create(session.connection())
    add_result(session, add_candidate(session, add_run(session)))
    add_calendar(session)
    session.commit()

    legacy = read_observation_validation(session, **SCOPE).model_dump(mode="json")
    legacy["cohorts"][0].pop("recent_examples", None)
    old_version = f"daily-radar-validation-read-{version}"
    session.execute(table.insert().values(
        snapshot_key=f"TW:{AS_OF}:90:{old_version}", market="TW", as_of_date=str(AS_OF), lookback_days=90,
        schema_version=old_version, source_watermark=snapshots.compute_validation_source_watermark(session, **SCOPE),
        payload=legacy, updated_at=datetime(2026, 6, 30),
    ))
    session.commit()
    live = client.get("/daily-radar/validation").json()
    example, = live["cohorts"][0]["recent_examples"]["5"]
    assert example["symbol"] == "2330.TW" and example["status"] == "confirmed"
    warm = snapshots.warm_validation_read_snapshots(session, as_of_date=AS_OF, lookback_days_list=[90])
    assert warm["warmed"] == [90]
    session.commit()
    assert session.scalar(select(table.c.payload).where(table.c.schema_version == "daily-radar-validation-read-v5")) == live
    with patch.object(snapshots, "read_observation_validation", side_effect=AssertionError("snapshot missed")):
        assert client.get("/daily-radar/validation").json() == live


def test_same_second_calendar_extension_invalidates_snapshot(storage):
    session, client, _ = storage
    table.create(session.connection())
    add_calendar(session)
    session.flush()
    scope = dict(as_of_date=AS_OF, lookback_days_list=[90])
    timestamp = datetime(2026, 6, 30, 12)

    def set_calendar_end(end):
        payload = calendar(date(2026, 6, 1), end).payload()
        session.execute(update(DailyRadarPreparedRun).where(DailyRadarPreparedRun.run_date == AS_OF).values(
            updated_at=timestamp, step_statuses={"validation-calendar": payload}))
        session.commit()

    set_calendar_end(date(2026, 6, 29))
    before = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert snapshots.warm_validation_read_snapshots(session, **scope)["warmed"] == [90]
    session.commit()
    assert client.get("/daily-radar/validation").json()["effective_as_of_date"] == "2026-06-29"

    set_calendar_end(AS_OF)
    after = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert after != before
    assert client.get("/daily-radar/validation").json()["effective_as_of_date"] == "2026-06-30"
    result = snapshots.warm_validation_read_snapshots(session, **scope)
    assert result["warmed"] == [90] and result["reused"] == []
    assert session.scalar(select(table.c.source_watermark)) == after


def add_mixed_calendars(session):
    add_calendar(session)
    for day, malformed in (
        (27, {"covered_from": {"bad": 1}, "covered_through": []}),
        (28, {"sessions": None}),
        (29, {"sessions": {"bad": 1}}),
    ):
        through = date(2026, 6, day)
        payload = calendar(date(2026, 6, 1), through).payload() | malformed
        session.add(DailyRadarPreparedRun(run_date=through, market="TW", selected_symbols=[], universe=[],
            step_statuses={"validation-calendar": payload}))


def test_malformed_calendar_rows_allow_live_and_warmed_reads(storage):
    session, client, _ = storage
    table.create(session.connection())
    add_mixed_calendars(session)
    session.commit()
    watermark = snapshots.compute_validation_source_watermark(session, **SCOPE)
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    assert response.json()["effective_as_of_date"] == AS_OF.isoformat()
    result = snapshots.warm_validation_read_snapshots(session, as_of_date=AS_OF, lookback_days_list=[90])
    assert result["warmed"] == [90]
    assert session.scalar(select(table.c.source_watermark)) == watermark
    assert session.scalar(select(table.c.payload)) == response.json()


def test_candidate_score_swap_updates_top_three_and_rebuilds_snapshot(storage):
    session, client, _ = storage
    table.create(session.connection())
    add_calendar(session)
    run = add_run(session, count=4)
    candidates = [add_candidate(session, run, f"{2300 + i}.TW", score=90 - i) for i in range(4)]
    for candidate in candidates[:3]:
        add_result(session, candidate)
    session.commit()
    scope = dict(as_of_date=AS_OF, lookback_days_list=[90])
    before = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert snapshots.warm_validation_read_snapshots(session, **scope)["warmed"] == [90]
    session.commit()

    def top_three():
        response = client.get("/daily-radar/validation")
        assert response.status_code == 200
        return response.json()["cohorts"][0]["windows"]["5"]["top_3"]

    assert top_three()["evaluated_observation_count"] == 3
    third, fourth = candidates[2:]
    third.observation_score, fourth.observation_score = fourth.observation_score, third.observation_score
    session.commit()
    after = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert after != before
    stats = top_three()
    assert stats["evaluated_observation_count"] == 2
    assert stats["data_gap_count"] == 1
    result = snapshots.warm_validation_read_snapshots(session, **scope)
    assert result["warmed"] == [90] and result["reused"] == []
    assert session.scalar(select(table.c.source_watermark)) == after


def test_result_watermark_only_tracks_public_candidates_and_supported_versions_in_window(storage):
    session, _, _ = storage
    start = AS_OF - timedelta(days=SCOPE["lookback_days"] - 1)
    earlier = start - timedelta(days=1)
    visible = add_candidate(session, add_run(session, start))
    historical = add_candidate(session, add_run(session, earlier))
    other_market = add_candidate(session, add_run(session, start, market="TWO"))
    private = add_candidate(session, add_run(session, AS_OF, status="running"))
    session.commit()

    def watermark():
        return snapshots.compute_validation_source_watermark(session, **SCOPE)

    def save_result(candidate, signal, version):
        session.add(DailyRadarForwardValidationResult(candidate_id=candidate.id, signal_date=signal,
            window_days=5, validation_version=version, status="skipped", benchmark_symbol="TAIEX",
            evaluation_as_of_date=AS_OF, outcome={}))
        session.commit()

    before = watermark()
    for candidate, signal, version in (
        (other_market, start, FORWARD_VALIDATION_VERSION), (private, AS_OF, FORWARD_VALIDATION_VERSION),
        (historical, start, FORWARD_VALIDATION_VERSION), (visible, earlier, FORWARD_VALIDATION_VERSION),
        (visible, AS_OF + timedelta(days=1), RESEARCH_VALIDATION_VERSION), (visible, start, "unrelated"),
    ):
        save_result(candidate, signal, version)
    assert watermark() == before
    for signal, version in ((start, FORWARD_VALIDATION_VERSION), (AS_OF, RESEARCH_VALIDATION_VERSION)):
        # Move the existing result across the date boundary without changing its candidate.
        session.execute(update(DailyRadarForwardValidationResult).where(
            DailyRadarForwardValidationResult.candidate_id == visible.id,
            DailyRadarForwardValidationResult.validation_version == version).values(signal_date=signal))
        session.commit()
        after = watermark()
        assert after != before
        before = after
    historical.selection_status = "shadow"
    historical.shadow_cohort = "comparable"
    session.commit()
    assert watermark() != before


def test_same_second_mid_calendar_closure_invalidates_snapshot(storage):
    session, client, _ = storage
    table.create(session.connection())
    add_candidate(session, add_run(session, date(2026, 6, 23)))
    add_calendar(session)
    session.flush()
    scope = dict(as_of_date=AS_OF, lookback_days_list=[90])

    def persist_calendar(closed=()):
        payload = calendar(date(2026, 6, 1), AS_OF, closed=closed).payload()
        session.execute(update(DailyRadarPreparedRun).where(DailyRadarPreparedRun.run_date == AS_OF).values(
            updated_at=datetime(2026, 6, 30, 12), step_statuses={"validation-calendar": payload}))
        session.commit()

    def immature_count():
        response = client.get("/daily-radar/validation")
        assert response.status_code == 200
        return response.json()["cohorts"][0]["windows"]["5"]["all_selected"]["immature_observation_count"]

    persist_calendar()
    before = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert snapshots.warm_validation_read_snapshots(session, **scope)["warmed"] == [90]
    session.commit()
    assert immature_count() == 0

    # Removing June 25 leaves only four trading sessions after the June 23 signal.
    persist_calendar(closed=(date(2026, 6, 25),))
    after = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert after != before
    assert immature_count() == 1
    result = snapshots.warm_validation_read_snapshots(session, **scope)
    assert result["warmed"] == [90] and result["reused"] == []
    assert session.scalar(select(table.c.source_watermark)) == after


def test_candidate_moved_to_comparable_shadow_invalidates_snapshot(storage):
    session, client, _ = storage
    table.create(session.connection())
    candidate = add_candidate(session, add_run(session))
    session.commit()
    scope = dict(as_of_date=AS_OF, lookback_days_list=[90])
    before = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert snapshots.warm_validation_read_snapshots(session, **scope)["warmed"] == [90]
    session.commit()
    assert len(client.get("/daily-radar/validation").json()["cohorts"]) == 1

    candidate.selection_status = "shadow"
    candidate.shadow_cohort = "comparable"
    session.commit()
    after = snapshots.compute_validation_source_watermark(session, **SCOPE)
    assert after != before
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    assert response.json()["cohorts"] == []

    result = snapshots.warm_validation_read_snapshots(session, **scope)
    assert result["warmed"] == [90]
    assert result["reused"] == []
    assert session.scalar(select(table.c.source_watermark)) == after


def test_snapshot_endpoint_auth_reuse_and_retention(storage, monkeypatch):
    session, _, _ = storage
    table.create(session.connection())
    session.commit()
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "unit-test-token")
    app = FastAPI()
    app.include_router(maintenance_router.router)
    app.dependency_overrides[get_db] = lambda: session
    with TestClient(app) as client:
        body = {"lookback_days": [90, 180]}
        auth = {"Authorization": "Bearer unit-test-token"}
        assert client.post(WARM_ENDPOINT, json=body).status_code == 401
        assert client.post(WARM_ENDPOINT, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 403
        for age in [8, 7, 0]:
            day = (AS_OF - timedelta(days=age)).isoformat()
            result = client.post(WARM_ENDPOINT, json={**body, "as_of_date": day}, headers=auth)
            assert result.status_code == 200
            assert result.json() == dict(status="completed", market="TW", as_of_date=day, warmed=[90, 180], reused=[])
        with patch.object(snapshots, "read_observation_validation", side_effect=AssertionError("recomputed")):
            result = client.post(WARM_ENDPOINT, json=body, headers=auth)
        assert result.json()["reused"] == [90, 180] and result.json()["warmed"] == []
    assert session.scalar(select(func.count()).select_from(table)) == 4
    assert set(session.scalars(select(table.c.as_of_date))) == {str(AS_OF), str(AS_OF - timedelta(days=7))}


def test_public_read_without_snapshot_table_and_with_dirty_session(storage):
    session, client, engine = storage
    pending = add_run(session)
    session.commit()
    pending.status = "invalidated"
    assert pending in session.dirty
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, p, ctx, many: statements.append(sql.lower()))
    result = client.get("/daily-radar/validation")
    assert result.status_code == 200
    assert result.json() == read_observation_validation(session, **SCOPE).model_dump(mode="json")
    assert pending in session.dirty
    assert not any(sql.lstrip().startswith(("insert", "update", "delete")) for sql in statements)


def test_pg_concurrent_writers_and_process_cache(pg17):
    env, raw = pg17()
    raw.close()
    engine = create_engine(URL.create("postgresql+psycopg2", database=env["PGDATABASE"],
                                      query={"host": env["PGHOST"], "port": env["PGPORT"]}))
    try:
        Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
                                                DailyRadarForwardValidationResult.__table__,
                                                DailyRadarPreparedRun.__table__, table])
        with Session(engine) as db:
            candidate = add_candidate(db, add_run(db))
            add_mixed_calendars(db)
            db.commit()
            candidate_id = candidate.id

        def warm():
            with Session(engine) as db, db.begin():
                return snapshots.warm_validation_read_snapshots(db, as_of_date=AS_OF, lookback_days_list=(90,))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [task.result() for task in (pool.submit(warm), pool.submit(warm))]
        assert sorted([first["warmed"], second["warmed"]]) == [[], [90]]
        assert sorted([first["reused"], second["reused"]]) == [[], [90]]
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(table)) == 1
            response = snapshots.read_cached_observation_validation(db, **SCOPE)
            assert response.effective_as_of_date == AS_OF
            db.execute(table.delete())
            db.commit()
            with patch.object(snapshots, "read_observation_validation", side_effect=AssertionError("cache miss")):
                assert snapshots.read_cached_observation_validation(db, **SCOPE) == response
            candidate = db.get(DailyRadarCandidate, candidate_id)
            candidate.selection_status = "shadow"
            candidate.shadow_cohort = "comparable"
            db.commit()
            assert snapshots.read_cached_observation_validation(db, **SCOPE) != response
    finally:
        snapshots.clear_validation_read_cache()
        engine.dispose()


@pytest.mark.parametrize("runner", ["legacy", "durable"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_cli_warm_failure_keeps_validation_exit_code(runner, exit_code, monkeypatch, capsys, tmp_path):
    import run_daily_radar_validation as legacy
    import run_daily_radar_jobs as durable

    monkeypatch.setenv("ZEABUR_BACKEND_URL", "https://backend.invalid/")
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "fixture")
    post = Mock(side_effect=TimeoutError("private detail"))
    monkeypatch.setattr(legacy, "post", post)
    args = ["runner", "--run-date", str(AS_OF), "--output-dir", str(tmp_path)]
    if runner == "legacy":
        monkeypatch.setattr(legacy, "run", Mock(return_value=exit_code))
        main = legacy.main
    else:
        args += ["--owner", "validation"]
        result = dict(run_date=str(AS_OF), status="failed" if exit_code else "recorded_or_advanced",
                      advanced_requests=1, settled_windows=0, validation_flow={}, stop_reason="idle",
                      validation_alerts={}, readiness_deadline_passed=not exit_code)
        monkeypatch.setattr(durable, "run", Mock(return_value=result))
        main = durable.main
    monkeypatch.setattr(sys, "argv", args)
    assert main() == exit_code
    assert post.call_args_list == [
        call("https://backend.invalid" + WARM_ENDPOINT, "fixture",
             {"market": "TW", "as_of_date": str(AS_OF), "lookback_days": [days]}, timeout=120)
        for days in (90, 180, 365, 1095)
    ]
    output = capsys.readouterr().out
    assert "Warning" in output and "private detail" not in output


@pytest.mark.parametrize("failure", [None, "TimeoutError", "HTTPError", "ValueError"])
def test_warm_snapshots_requests_each_lookback_independently(failure, monkeypatch, capsys):
    import run_daily_radar_validation as runner

    completed = {"status": "completed"}
    body = BytesIO(b"private detail")
    second_response = {
        None: completed,
        "TimeoutError": TimeoutError("private detail"),
        "HTTPError": HTTPError("https://backend.invalid", 503, "private detail", {}, body),
        "ValueError": {"status": "incomplete"},
    }[failure]
    post = Mock(side_effect=[completed, second_response, completed, completed])
    deadline = Mock(side_effect=lambda seconds: nullcontext())
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", deadline)

    runner.warm_snapshots("https://backend.invalid/", "fixture", None)

    assert post.call_args_list == [
        call("https://backend.invalid" + WARM_ENDPOINT, "fixture",
             {"market": "TW", "lookback_days": [days]}, timeout=120)
        for days in (90, 180, 365, 1095)
    ]
    assert deadline.call_args_list == [call(120)] * 4
    output = capsys.readouterr().out.splitlines()
    assert output == ([f"Warning: validation snapshot warm failed lookback_days=180 ({failure})"]
                      if failure else [])
    if failure == "HTTPError":
        assert body.closed


def test_warm_snapshots_uses_requested_lookbacks_and_timeout(monkeypatch):
    import run_daily_radar_validation as runner

    post = Mock(return_value={"status": "completed"})
    deadline = Mock(return_value=nullcontext())
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", deadline)
    runner.warm_snapshots("https://backend.invalid/", "fixture", str(AS_OF),
                          lookback_days_list=(365,), timeout_seconds=45)
    post.assert_called_once_with("https://backend.invalid" + WARM_ENDPOINT, "fixture",
                                 {"market": "TW", "as_of_date": str(AS_OF), "lookback_days": [365]}, timeout=45)
    deadline.assert_called_once_with(45)


@pytest.mark.parametrize("run_date,settled_windows,should_warm", [
    (None, 0, False), (None, 1, True), (str(AS_OF), 0, True),
])
def test_jobs_validation_warms_dated_or_newly_settled_windows(
        run_date, settled_windows, should_warm, monkeypatch, tmp_path):
    import run_daily_radar_jobs as durable
    import run_daily_radar_validation as legacy

    monkeypatch.setenv("ZEABUR_BACKEND_URL", "https://backend.invalid/")
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "fixture")
    mode = ["--run-date", run_date] if run_date else ["--resume"]
    monkeypatch.setattr(sys, "argv", ["runner", "--owner", "validation", "--output-dir", str(tmp_path), *mode])
    result = dict(run_date=run_date, status="recorded_or_advanced", advanced_requests=1,
                  settled_windows=settled_windows, validation_flow={}, stop_reason="idle",
                  validation_alerts={}, readiness_deadline_passed=None)
    monkeypatch.setattr(durable, "run", Mock(return_value=result))
    warm = Mock()
    monkeypatch.setattr(legacy, "warm_snapshots", warm)

    assert durable.main() == 0
    if should_warm:
        warm.assert_called_once_with("https://backend.invalid/", "fixture", run_date)
    else:
        warm.assert_not_called()


def test_failed_warm_rolls_back_only_its_own_transaction(storage, monkeypatch, caplog):
    session, _, _ = storage
    table.create(session.connection())
    session.commit()

    def validate(db, request, *, as_of_date, **providers):
        add_run(db, as_of_date)
        return dict(status="completed", mode=request.mode, market=request.market, as_of_date=as_of_date,
                    candidate_count=0, records_written=0, validated_count=0, skipped_count=0,
                    retryable_skipped_count=0, terminal_skipped_count=0, report={})

    def failed_warm(db, **scope):
        db.execute(table.insert().values(snapshot_key="incomplete"))
        raise RuntimeError("warm failed")

    monkeypatch.setattr(maintenance_router, "run_research_validation", validate)
    monkeypatch.setattr(maintenance_router, "warm_validation_read_snapshots", failed_warm)
    request = maintenance_router.DailyRadarForwardValidationRunRequest(return_basis="next_open", as_of_date=AS_OF)
    result = maintenance_router.run_daily_radar_forward_validation_endpoint(request, db=session)
    assert result.status == "completed"
    assert session.scalar(select(DailyRadarRun.run_date)) == AS_OF
    assert session.scalar(select(func.count()).select_from(table)) == 0
    assert "Validation snapshot warm failed" in caplog.text


def test_historical_stop_replay_batches_final_bars_and_leaves_saved_rows_untouched(storage):
    from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
    from ai_stock_sentinel.db.models import TaiwanDailyBar
    from test_daily_radar_validation_read import certify_results

    session, _, engine = storage
    TaiwanDailyBar.__table__.create(session.connection())
    add_calendar(session)
    run = add_run(session, count=2)
    saved = []
    bars = []
    for symbol in ("2330.TW", "2331.TW"):
        candidate = add_candidate(session, run, symbol)
        candidate.input_snapshot = candidate.input_snapshot | {
            "ohlcv": {"close": 100}, "indicators": {"support_level": 98}}
        session.flush()
        row = add_result(session, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
        row.outcome = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
            "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1,
            "cash_dividends_excluded": 0, "corporate_action_sources": ["official_reports"],
            "excess_return_vs_benchmark_pct": 1}
        saved.append(row)
        for day in (1, 2, 3, 4, 5, 8):
            bar = TaiwanDailyBar(symbol=symbol, market="TW", trade_date=date(2026, 6, day),
                open=100, high=104, low=97 if day == 3 else 99, close=102 if day == 8 else 100, volume=100,
                dataset=DEFAULT_MARKET_BAR_DATASET, adjustment_mode="unadjusted", is_final=True,
                source_provider="fixture", source_dataset="fixture")
            session.add(bar)
            bars.append(bar)
    certify_results(session, saved)
    session.commit()

    def read():
        return read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    queries = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, p, ctx, many: queries.append(sql.lower()))
    comparison = read()
    assert len([q for q in queries if "from taiwan_daily_bars" in q]) == 1
    stop = comparison.stop_loss_scenarios["0"].selected
    assert stop.stop_triggered_count == 2 and stop.stop_triggered_rate == 1
    assert stop.median_return_pct == -2
    assert comparison.total_return_scenarios["0"].selected.median_return_pct == 2
    assert not session.dirty and all("stop_loss_simulation" not in row.outcome for row in saved)
    # Price-only locks exclude entry cash from earned dividends. The official event
    # still shifts the support reference, for this symbol and this window only.
    saved[0].outcome = saved[0].outcome | {
        "entry_date": "2026-06-02", "validation_price_evidence": {"events": [
            {"family": "rights", "notice": "息", "effective_date": "2026-06-02", "cash_dividend": 2}]}}
    session.commit()
    comparison = read()
    assert comparison.total_return_scenarios["0"].selected.evaluated_count == 2
    assert comparison.total_return_scenarios["0"].selected.median_return_pct == 2
    replay = comparison.stop_loss_scenarios["0"].selected
    assert replay.stop_triggered_count == 1 and replay.median_return_pct == 0
    watermark = snapshots.compute_validation_source_watermark(session, **SCOPE)
    bars[0].close = 101
    bars[-1].is_final = False
    session.commit()
    assert snapshots.compute_validation_source_watermark(session, **SCOPE) != watermark
    stop = read().stop_loss_scenarios["0"].selected
    assert stop.missing_reasons == {"stop_basis_mismatch": 1, "missing_stop_simulation_bars": 1}
    assert stop.coverage_status == "insufficient" and stop.stop_triggered_rate is None
    saved[0].outcome = saved[0].outcome | {"cash_dividends_excluded": 2}
    session.commit()
    comparison = read()
    total = comparison.total_return_scenarios["0"].selected
    assert total.evaluated_count == 1 and total.median_return_pct is None
    assert total.missing_reasons == {"missing_total_return_dividend_dates": 1, "missing_risk_metric": 1}
    assert comparison.stop_loss_scenarios["0"].selected.missing_reasons["missing_stop_dividend_dates"] == 1


@pytest.mark.parametrize("dividend_day,expected", [(3, -4), (4, -4), (5, -6)])
def test_historical_cash_replay_earns_only_through_the_gap_stop(storage, dividend_day, expected):
    from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
    from ai_stock_sentinel.db.models import TaiwanDailyBar

    session, _, _ = storage
    TaiwanDailyBar.__table__.create(session.connection())
    add_calendar(session)
    candidate = add_candidate(session, add_run(session))
    candidate.input_snapshot = candidate.input_snapshot | {
        "ohlcv": {"close": 100}, "indicators": {"support_level": 98}}
    session.flush()
    row = add_result(session, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    row.outcome = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
        "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1, "cash_dividends_excluded": 2,
        "validation_price_evidence": {"events": [{"family": "rights", "notice": "除息",
            "effective_date": str(date(2026, 6, dividend_day)), "cash_dividend": 2}]}}
    for day in (1, 2, 3, 4, 5, 8):
        # On June 3 only an ex-dividend candle trades below the original support.
        low = 93 if day == 4 else 97 if day == dividend_day == 3 else 99
        session.add(TaiwanDailyBar(symbol=candidate.symbol, market="TW", trade_date=date(2026, 6, day),
            open=94 if day == 4 else 100, high=104, low=low, close=102 if day == 8 else 100, volume=100,
            dataset=DEFAULT_MARKET_BAR_DATASET, adjustment_mode="unadjusted", is_final=True,
            source_provider="fixture", source_dataset="fixture"))
    session.commit()
    comparison = read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    stop = comparison.stop_loss_scenarios["0"].selected
    assert stop.stop_triggered_count == 1 and stop.median_return_pct == expected
    assert comparison.total_return_scenarios["0"].selected.median_return_pct == 4
    assert "stop_loss_simulation" not in row.outcome and not session.dirty


@pytest.mark.parametrize("excluded,dividends", [
    (None, []), (-1, []), (0, [(3, 2)]), (0, [(2, 2)]), (3, [(2, 2), (3, 1)]),
])
def test_historical_stop_reconciles_legacy_cash_before_replay(storage, excluded, dividends):
    from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
    from ai_stock_sentinel.db.models import TaiwanDailyBar

    session, _, _ = storage
    TaiwanDailyBar.__table__.create(session.connection())
    add_calendar(session)
    candidate = add_candidate(session, add_run(session))
    candidate.input_snapshot = candidate.input_snapshot | {
        "ohlcv": {"close": 100}, "indicators": {"support_level": 98}}
    session.flush()
    row = add_result(session, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    events = [{"family": "rights", "notice": "息", "effective_date": str(date(2026, 6, day)),
               "cash_dividend": cash} for day, cash in dividends]
    row.outcome = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
        "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1,
        "corporate_action_sources": ["yfinance"], "validation_price_evidence": {"events": events}}
    if excluded is not None:
        row.outcome = row.outcome | {"cash_dividends_excluded": excluded}
    for day in (1, 2, 3, 4, 5, 8):
        session.add(TaiwanDailyBar(symbol=candidate.symbol, market="TW", trade_date=date(2026, 6, day),
            open=100, high=104, low=96 if day == 3 else 99, close=102 if day == 8 else 100, volume=100,
            dataset=DEFAULT_MARKET_BAR_DATASET, adjustment_mode="unadjusted", is_final=True,
            source_provider="fixture", source_dataset="fixture"))
    session.commit()
    comparison = read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    stop = comparison.stop_loss_scenarios["0"].selected
    if excluded == 3:
        # Both dividends shift support to 95, but only the second is earned.
        assert comparison.total_return_scenarios["0"].selected.median_return_pct == 3
        assert stop.stop_triggered_count == 0 and stop.median_return_pct == 3
    else:
        assert stop.missing_reasons == {"missing_stop_dividend_dates": 1}
        assert stop.median_return_pct is None
        total = comparison.total_return_scenarios["0"].selected
        assert total.missing_reasons == {"missing_total_return_dividend_dates": 1}
        assert total.median_return_pct is None
    assert "stop_loss_simulation" not in row.outcome and not session.dirty


def test_legacy_non_official_cash_reconciles_entry_and_holding_dates_without_overwriting_stop(storage):
    session, _, _ = storage
    add_calendar(session)
    row = add_result(session, add_candidate(session, add_run(session)),
                     version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    row.outcome = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
        "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1, "cash_dividends_excluded": 3,
        "corporate_action_sources": ["yfinance"], "stop_loss_simulation": {"status": "reference_missing"},
        "validation_price_evidence": {"events": [
            {"family": "rights", "notice": "息", "effective_date": "2026-06-02", "cash_dividend": 2},
            {"family": "rights", "notice": "息", "effective_date": "2026-06-03", "cash_dividend": 1}]}}
    session.commit()
    comparison = read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    assert comparison.total_return_scenarios["0"].selected.median_return_pct == 3
    assert comparison.stop_loss_scenarios["0"].selected.missing_reasons == {"reference_missing": 1}
    assert "cash_dividend_in_window" not in row.outcome and not session.dirty


@pytest.mark.parametrize("replay", [True, False])
@pytest.mark.parametrize("proof,reason", [
    ({"events": [{"family": "rights", "notice": "權息", "effective_date": "2026-06-02",
                  "cash_dividend": 2, "stock_dividend": .1}]}, "stop_basis_mismatch"),
    ({"factors": [1.05]}, "stop_basis_mismatch"),
    ({"rights_terms": [{"kind": "cash_rights_issue"}]}, "stop_basis_mismatch"),
    ({"events": [{"family": "rights", "notice": "息", "effective_date": "2026-06-06",
                  "cash_dividend": 2}]}, "missing_stop_dividend_dates"),
])
def test_historical_stop_rejects_non_cash_or_non_session_evidence(storage, proof, reason, replay):
    session, _, _ = storage
    add_calendar(session)
    row = add_result(session, add_candidate(session, add_run(session)),
                     version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    row.outcome = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
        "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1, "cash_dividends_excluded": 2,
        "cash_dividend_in_window": 0, "validation_price_evidence": proof}
    if not replay:
        row.outcome = row.outcome | {"stop_loss_simulation": {"status": "evaluated", "triggered": False}}
    session.commit()
    comparison = read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    assert comparison.stop_loss_scenarios["0"].selected.missing_reasons == {reason: 1}
    total = comparison.total_return_scenarios["0"].selected
    assert total.missing_reasons == {"missing_total_return_dividend_dates": 1}
    assert total.median_return_pct is None and not session.dirty
    assert "total_return_dividend_status" not in row.outcome


@pytest.mark.parametrize("replay", [True, False])
@pytest.mark.parametrize("excluded,event_day,official,valid", [
    (0, 2, True, True), (0, 2, False, False), (0, 3, True, False),
    (None, None, True, False), (-1, None, True, False), (2, None, True, False),
    (1, 3, True, False), (0, None, False, True),
])
def test_historical_total_checks_locked_cash_even_with_saved_stop(storage, replay, excluded, event_day, official, valid):
    session, _, _ = storage
    add_calendar(session)
    row = add_result(session, add_candidate(session, add_run(session)),
                     version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    events = [] if event_day is None else [{"family": "rights", "notice": "息",
        "effective_date": str(date(2026, 6, event_day)), "cash_dividend": 2}]
    data = row.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
        "entry_price": 100, "target_price": 102, "benchmark_return_pct": 1,
        "cash_dividends_excluded": excluded, "corporate_action_sources": ["official_reports" if official else "yfinance"],
        "validation_price_evidence": {"events": events}}
    if not replay:
        data["stop_loss_simulation"] = {"status": "evaluated", "triggered": False,
            "return_pct": 2, "excess_return_vs_benchmark_pct": 1, "max_adverse_excursion_pct": -1}
    row.outcome = data
    session.commit()
    comparison = read_observation_validation(session, **SCOPE).cohorts[0].research_pool_comparison["5"]
    total = comparison.total_return_scenarios["0"].selected
    stop = comparison.stop_loss_scenarios["0"].selected
    if valid:
        assert total.median_return_pct == 2
        if not replay:
            assert stop.median_return_pct == 2
    else:
        assert total.missing_reasons == {"missing_total_return_dividend_dates": 1}
        assert total.median_return_pct is None
        assert stop.missing_reasons == {"missing_stop_dividend_dates": 1}
    assert not session.dirty and row.outcome == data
