from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from functools import partial
from io import BytesIO
import json
import re
import sys
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

import pytest

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, event, func, select, text, update
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar import maintenance_router, validation_snapshots as snapshots
from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.validation_read import _replay_support_stops, read_observation_validation
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarForwardValidationResult, DailyRadarPreparedRun, DailyRadarRun, TaiwanDailyBar,
    daily_radar_validation_read_snapshots as table,
)
from ai_stock_sentinel.db.session import Base, get_db
from ai_stock_sentinel.operations import schema
from radar_calendar_support import calendar
from test_daily_radar_validation_read import add_calendar, add_candidate, add_result, add_run, storage
from test_gcp_migration import pg17  # noqa: F401
from test_radar_job_postgres import pg_engine  # noqa: F401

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


@pytest.fixture
def pg_snapshot_db(pg_engine):
    Base.metadata.create_all(pg_engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
        DailyRadarForwardValidationResult.__table__, DailyRadarPreparedRun.__table__, TaiwanDailyBar.__table__, table])
    with pg_engine.connect() as connection, Session(connection) as db:
        yield db


def test_pg_warm_timeouts_are_local_to_endpoint_transaction(pg_snapshot_db, monkeypatch):
    db = pg_snapshot_db
    settings = text("SELECT current_setting('lock_timeout')::interval, current_setting('statement_timeout')::interval")
    before = db.execute(settings).one()
    db.commit()
    observed = []

    def warm(session, **kwargs):
        observed.append(session.execute(settings).one())
        return snapshots.warm_validation_read_snapshots(session, **kwargs)

    monkeypatch.setattr(maintenance_router, "warm_validation_read_snapshots", warm)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "unit-test-token")
    app = FastAPI()
    app.include_router(maintenance_router.router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        result = client.post(WARM_ENDPOINT, headers={"Authorization": "Bearer unit-test-token"},
                             json={"as_of_date": str(AS_OF), "lookback_days": [90]})
    assert result.status_code == 200 and result.json()["warmed"] == [90]
    assert observed == [(timedelta(seconds=60), timedelta(seconds=110))]
    assert not db.in_transaction()
    # The session stays on the same physical connection across the endpoint commit.
    assert db.execute(settings).one() == before


def test_pg_watermark_uses_canonical_candidates_but_tracks_all_published_results(pg_snapshot_db):
    db = pg_snapshot_db
    old = AS_OF - timedelta(days=100)
    replaced_old = add_candidate(db, add_run(db, old))
    original = add_candidate(db, add_run(db, old))
    replaced_current = add_candidate(db, add_run(db))
    current = add_candidate(db, add_run(db))
    db.commit()

    def watermark():
        return snapshots.compute_validation_source_watermark(db, **SCOPE)

    before = watermark()
    replaced_old.selection_status, replaced_old.shadow_cohort = "shadow", "comparable"
    replaced_current.observation_score = 80
    db.commit()
    assert watermark() == before
    original.symbol = "2331.TW"
    db.commit()
    after_history = watermark()
    assert after_history != before
    add_result(db, replaced_current)
    db.commit()
    after_result = watermark()
    assert after_result != after_history
    current.run.status = "invalidated"
    db.commit()
    assert watermark() != after_result


@pytest.mark.parametrize("database", ["sqlite", "postgresql"])
def test_large_stop_replay_uses_symbol_array_and_date_range_only_on_postgres(database, request):
    from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
    from ai_stock_sentinel.daily_radar.trading_calendar import CalendarEvidenceIndex

    if database == "postgresql":
        db = request.getfixturevalue("pg_snapshot_db")
    else:
        db, _, _ = request.getfixturevalue("storage")
        TaiwanDailyBar.__table__.create(db.connection())
    cal = calendar(date(2026, 3, 2), AS_OF)
    days = cal.sessions[:61]
    # 164 symbols x (signal + 60 sessions) = 10,004 distinct keys.
    candidates = [{"candidate_id": i, "symbol": f"{i}.TW", "validation_projection": {"close": 100, "support_level": 98}}
                  for i in range(1000, 1164)]
    rows = [{"candidate_id": c["candidate_id"], "signal_date": str(days[0]), "window_days": 60,
             "status": "validated", "outcome": {"return_basis": "next_open", "price_basis": "unadjusted_price",
                "entry_price": 100, "target_price": 100, "benchmark_return_pct": 0, "cash_dividends_excluded": 0}}
            for c in candidates]
    for day in days:
        db.add(TaiwanDailyBar(symbol="1000.TW", market="TW", trade_date=day, open=100, high=101,
            low=97 if day == days[2] else 99, close=100, volume=100, dataset=DEFAULT_MARKET_BAR_DATASET,
            adjustment_mode="unadjusted", is_final=True, source_provider="fixture", source_dataset="fixture"))
    db.flush()
    queries = []

    def capture(conn, cursor, sql, params, context, many):
        if "from taiwan_daily_bars" in sql.lower():
            queries.append((sql.lower(), context.execution_options.get("yield_per")))

    evidence = CalendarEvidenceIndex([cal])
    connection = db.connection()
    event.listen(connection, "before_cursor_execute", capture)
    try:
        _replay_support_stops(db, candidates[:1], rows[:1], evidence)
        small_stop = rows[0]["outcome"].pop("stop_loss_simulation")
        _replay_support_stops(db, candidates, rows, evidence)
    finally:
        event.remove(connection, "before_cursor_execute", capture)
    (small_sql, small_batch), (sql, batch_size) = queries
    assert "between" not in small_sql and small_batch == 2000
    if database == "postgresql":
        assert "symbol = any (" in sql and "trade_date between" in sql and batch_size is None
    else:
        assert "symbol in (" in sql and "trade_date in (" in sql and batch_size == 2000
    stop = rows[0]["outcome"]["stop_loss_simulation"]
    assert stop == small_stop
    assert stop["exit_date"] == str(days[2]) and stop["return_pct"] == -2
    assert rows[1]["outcome"]["stop_loss_simulation"]["status"] == "missing_stop_simulation_bars"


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
    post.assert_called_once_with("https://backend.invalid" + WARM_ENDPOINT, "fixture",
                                 {"market": "TW", "as_of_date": str(AS_OF), "lookback_days": [90]}, timeout=120)
    output = capsys.readouterr().out
    assert "Warning: validation snapshot warm failed lookback_days=90 (TimeoutError)" in output
    assert "private detail" not in output


@pytest.mark.parametrize("deadline", [None, 600])
@pytest.mark.parametrize("failure,stops", [
    (None, False), (503, False), ("ValueError", False),
    ("TimeoutError", True), ("URLError", True), (408, True), (504, True),
])
def test_warm_snapshots_requests_each_lookback_independently(failure, stops, deadline, monkeypatch, capsys):
    import run_daily_radar_validation as runner

    completed = {"status": "completed"}
    if isinstance(failure, int):
        body = BytesIO(b"private detail")
        second_response = HTTPError("https://backend.invalid", failure, "private detail", {}, body)
        error_type = "HTTPError"
    else:
        second_response = {
            None: completed,
            "TimeoutError": TimeoutError("private detail"),
            "URLError": URLError(TimeoutError("private detail")),
            "ValueError": {"status": "incomplete"},
        }[failure]
        error_type = failure
    post = Mock(side_effect=[completed, second_response, completed, completed])
    request_deadline = Mock(side_effect=lambda seconds: nullcontext())
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", request_deadline)

    runner.warm_snapshots("https://backend.invalid/", "fixture", None, deadline=deadline, clock=lambda: 10)

    lookbacks = (90, 180) if stops else (90, 180, 365, 1095)
    assert post.call_args_list == [
        call("https://backend.invalid" + WARM_ENDPOINT, "fixture",
             {"market": "TW", "lookback_days": [days]}, timeout=120)
        for days in lookbacks
    ]
    assert request_deadline.call_args_list == [call(120)] * len(lookbacks)
    output = capsys.readouterr().out.splitlines()
    assert output == ([f"Warning: validation snapshot warm failed lookback_days=180 ({error_type})"]
                      if error_type else [])
    if isinstance(failure, int):
        assert body.closed


def test_warm_snapshots_caps_each_request_to_remaining_budget(monkeypatch, capsys):
    import run_daily_radar_validation as runner

    post = Mock(return_value={"status": "completed"})
    request_deadline = Mock(return_value=nullcontext())
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", request_deadline)
    clock = Mock(side_effect=[0, 36.25, 45, 45.5])

    runner.warm_snapshots("https://backend.invalid/", "fixture", None, (90, 180, 365, 1095), 45,
                          deadline=60, clock=clock)

    assert request_deadline.call_args_list == [call(45), call(23.75), call(15)]
    assert post.call_args_list == [
        call("https://backend.invalid" + WARM_ENDPOINT, "fixture",
             {"market": "TW", "lookback_days": [days]}, timeout=timeout)
        for days, timeout in [(90, 45), (180, 23.75), (365, 15)]
    ]
    assert capsys.readouterr().out.splitlines() == [
        "Warning: validation snapshot warm skipped lookback_days=1095 (budget_exhausted)"
    ]


@pytest.mark.parametrize("timeout,remaining", [(120, -1), (120, 0), (120, 14.99), (5, 4.99)])
def test_warm_snapshots_skips_insufficient_budget(timeout, remaining, monkeypatch, capsys):
    import run_daily_radar_validation as runner

    post = Mock()
    request_deadline = Mock()
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", request_deadline)

    runner.warm_snapshots("https://backend.invalid/", "fixture", None, timeout_seconds=timeout,
                          deadline=remaining, clock=lambda: 0)

    post.assert_not_called()
    request_deadline.assert_not_called()
    assert capsys.readouterr().out.splitlines() == [
        "Warning: validation snapshot warm skipped lookback_days=90 (budget_exhausted)"
    ]


def test_warm_snapshots_stops_when_incomplete_request_uses_last_of_budget(monkeypatch, capsys):
    import run_daily_radar_validation as runner

    post = Mock(return_value={"status": "incomplete"})
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(runner, "request_deadline", Mock(return_value=nullcontext()))

    runner.warm_snapshots("https://backend.invalid/", "fixture", None, timeout_seconds=5,
                          deadline=10, clock=Mock(side_effect=[5, 10]))

    post.assert_called_once_with("https://backend.invalid" + WARM_ENDPOINT, "fixture",
                                 {"market": "TW", "lookback_days": [90]}, timeout=5)
    assert capsys.readouterr().out.splitlines() == [
        "Warning: validation snapshot warm failed lookback_days=90 (ValueError)"
    ]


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


@pytest.mark.parametrize("run_date,settled_windows,budget_exhausted,remaining,lookbacks", [
    (str(AS_OF), 0, False, 1100, (90, 180, 365, 1095)),
    (str(AS_OF), 0, False, 37, (90, 180, 365, 1095)),
    (str(AS_OF), 0, True, 60, (90, 180, 365, 1095)),
    (None, 1, False, 1100, (90,)),
    (None, 0, False, 1100, None),
    (None, 5, True, 1100, None),
])
def test_jobs_validation_warms_dated_or_newly_settled_windows(
        run_date, settled_windows, budget_exhausted, remaining, lookbacks, monkeypatch, tmp_path):
    import run_daily_radar_jobs as durable
    import run_daily_radar_validation as legacy

    monkeypatch.setenv("ZEABUR_BACKEND_URL", "https://backend.invalid/")
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "fixture")
    mode = ["--run-date", run_date] if run_date else ["--resume"]
    monkeypatch.setattr(sys, "argv", ["runner", "--owner", "validation", "--output-dir", str(tmp_path),
                                      "--max-seconds", "1200", *mode])
    result = dict(run_date=run_date, status="recorded_or_advanced", advanced_requests=1,
                  settled_windows=settled_windows, budget_exhausted=budget_exhausted,
                  validation_flow={}, stop_reason="idle",
                  validation_alerts={}, readiness_deadline_passed=None)
    clock = Mock(return_value=100.5)
    monkeypatch.setattr(durable, "time", Mock(monotonic=clock))

    def run(**kwargs):
        assert kwargs["max_seconds"] == 1200
        clock.return_value += kwargs["max_seconds"] - remaining
        return result

    monkeypatch.setattr(durable, "run", run)
    warm = Mock()
    monkeypatch.setattr(legacy, "warm_snapshots", warm)

    assert durable.main() == 0
    if lookbacks:
        warm.assert_called_once_with("https://backend.invalid/", "fixture", run_date,
                                     lookback_days_list=lookbacks, deadline=1300.5)
    else:
        warm.assert_not_called()


@pytest.mark.parametrize("exit_code,budget,elapsed,exhausted,errors", [
    (0, 60, 60, True, []),
    (1, 60, 60, True, []),
    (0, 1500, 1463, True, []),
    (0, 1500, 1441, True, []),
    (1, 1500, 1463, False, [{"code": "gap_report_pending"}]),
])
def test_jobs_dated_validation_skips_warm_http_when_run_uses_budget(
        exit_code, budget, elapsed, exhausted, errors, monkeypatch, capsys, tmp_path):
    import run_daily_radar_jobs as durable
    import run_daily_radar_validation as legacy

    monkeypatch.setenv("ZEABUR_BACKEND_URL", "https://backend.invalid/")
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "fixture")
    monkeypatch.setattr(sys, "argv", ["runner", "--owner", "validation", "--output-dir", str(tmp_path),
                                      "--max-seconds", str(budget), "--run-date", str(AS_OF)])
    summary = dict(run_date=str(AS_OF), status="failed" if exit_code else "recorded_or_advanced",
                   advanced_requests=1, settled_windows=5, validation_flow={},
                   stop_reason="time_budget" if exhausted else "request_error",
                   validation_alerts={}, readiness_deadline_passed=not exit_code)
    clock = Mock(return_value=100)
    monkeypatch.setattr(durable, "time", Mock(monotonic=clock))

    def run(**kwargs):
        assert kwargs["max_seconds"] == budget
        clock.return_value += elapsed
        return dict(summary, budget_exhausted=exhausted, errors=errors)

    monkeypatch.setattr(durable, "run", run)
    monkeypatch.setattr(legacy, "warm_snapshots", partial(legacy.warm_snapshots, clock=clock))
    post = Mock()
    monkeypatch.setattr(legacy, "post", post)

    assert durable.main() == exit_code
    post.assert_not_called()
    warning, output = capsys.readouterr().out.splitlines()
    assert warning == "Warning: validation snapshot warm skipped lookback_days=90 (budget_exhausted)"
    assert json.loads(output) == summary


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
