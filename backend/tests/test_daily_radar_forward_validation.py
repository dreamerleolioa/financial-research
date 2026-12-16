from __future__ import annotations

import json
import importlib.util
from datetime import date, datetime, timezone
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pandas as pd
from fastapi.testclient import TestClient
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ai_stock_sentinel import api
from ai_stock_sentinel.analysis.calibration import GENERAL_ANALYSIS_FORWARD_ADAPTER
from ai_stock_sentinel.calibration.forward_validation import (
    evaluate_forward_window as evaluate_shared_forward_window,
)
from ai_stock_sentinel.calibration.forward_validation_planning import (
    evaluation_ready_windows_by_candidate,
    prepare_due_forward_validation,
)
from ai_stock_sentinel.calibration.price_provider import _price_rows, get_forward_price_provider
from ai_stock_sentinel.daily_radar.forward_validation import (
    DAILY_RADAR_FORWARD_ADAPTER,
    FORWARD_VALIDATION_VERSION,
    build_forward_validation_report,
    build_forward_validation_report_from_outcomes,
    evaluate_forward_window,
    exclude_persisted_daily_radar_windows,
    forward_validation_candidates_from_runs,
    forward_validation_fixture_inputs,
    load_benchmark_prices_from_prepared_market_context,
    load_price_series_from_raw_data,
    merge_price_series,
    persisted_forward_validation_outcomes,
    symbols_requiring_forward_price_refresh,
    upsert_forward_validation_results,
    validate_forward_validation_benchmark,
)
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate,
    DailyRadarForwardValidationResult,
    DailyRadarPreparedRun,
    DailyRadarRun,
    StockRawData,
)
from ai_stock_sentinel.db.session import Base, get_db


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "daily_radar"

@pytest.fixture(autouse=True)
def official_calendar_fixture():
    from tests.radar_calendar_support import FixtureCalendarProvider
    from ai_stock_sentinel.daily_radar.trading_calendar import get_trading_calendar_provider
    provider = FixtureCalendarProvider((date(2026,9,25),date(2026,9,28)))
    api.app.dependency_overrides[get_trading_calendar_provider] = lambda: provider
    yield provider
    api.app.dependency_overrides.pop(get_trading_calendar_provider,None)



def test_forward_window_calculates_return_mfe_mae_and_benchmark_excess() -> None:
    candidate = _candidate_snapshot()
    outcome = evaluate_forward_window(
        candidate,
        price_series=[
            _price("2026-06-01", 100, 101, 99, 100),
            _price("2026-06-02", 101, 104, 98, 102),
            _price("2026-06-03", 102, 106, 101, 104),
            _price("2026-06-04", 104, 108, 103, 106),
            _price("2026-06-05", 106, 110, 105, 108),
            _price("2026-06-08", 108, 112, 107, 110),
        ],
        benchmark_prices=[
            _price("2026-06-01", 1000, 1005, 995, 1000),
            _price("2026-06-02", 1002, 1010, 1000, 1004),
            _price("2026-06-03", 1004, 1012, 1001, 1008),
            _price("2026-06-04", 1008, 1016, 1004, 1012),
            _price("2026-06-05", 1012, 1020, 1008, 1016),
            _price("2026-06-08", 1016, 1026, 1010, 1020),
        ],
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="unit-validation",
        hit_threshold_pct=0.0,
    )

    assert outcome["status"] == "validated"
    assert outcome["target_date"] == "2026-06-08"
    assert outcome["outcome"]["forward_return_pct"] == 10.0
    assert outcome["outcome"]["benchmark_return_pct"] == 2.0
    assert outcome["outcome"]["excess_return_vs_benchmark_pct"] == 8.0
    assert outcome["outcome"]["max_favorable_excursion_pct"] == 12.0
    assert outcome["outcome"]["max_adverse_excursion_pct"] == -2.0
    assert outcome["outcome"]["close_below_defense_reference"] is False
    assert outcome["outcome"]["hit_above_threshold"] is True


def test_forward_window_uses_benchmark_trading_dates_for_both_series() -> None:
    daily_candidate = _candidate_snapshot()
    general_candidate = {
        "candidate_id": daily_candidate["candidate_id"],
        "symbol": daily_candidate["symbol"],
        "record_date": daily_candidate["record_date"],
        "data_dates": daily_candidate["data_dates"],
        "input_snapshot": {
            "ohlcv": {
                "close": daily_candidate["input_snapshot"]["ohlcv"]["close"],
            },
        },
    }
    candidate_prices = [
        _price("2026-06-01", 100, 101, 99, 100),
        _price("2026-06-02", 101, 102, 100, 101),
        _price("2026-06-03", 102, 103, 101, 102),
        _price("2026-06-04", 999, 999, 999, 999),  # provider-only row on a market closure
        _price("2026-06-05", 103, 104, 102, 103),
    ]
    benchmark_prices = [
        _price("2026-06-01", 1000, 1001, 999, 1000),
        _price("2026-06-02", 1001, 1002, 1000, 1001),
        _price("2026-06-03", 1002, 1003, 1001, 1002),
        _price("2026-06-05", 1003, 1004, 1002, 1003),
    ]

    daily = evaluate_forward_window(
        daily_candidate,
        price_series=candidate_prices,
        benchmark_prices=benchmark_prices,
        window_days=3,
        as_of_date=date(2026, 6, 5),
        benchmark_symbol="TAIEX",
        validation_version="aligned-calendar-v1",
        hit_threshold_pct=0.0,
    )
    general = evaluate_shared_forward_window(
        general_candidate,
        price_series=candidate_prices,
        benchmark_prices=benchmark_prices,
        adapter=GENERAL_ANALYSIS_FORWARD_ADAPTER,
        window_days=3,
        as_of_date=date(2026, 6, 5),
        benchmark_symbol="TAIEX",
        validation_version="aligned-calendar-v1",
        hit_threshold_pct=0.0,
    )

    assert daily["status"] == general["status"] == "validated"
    assert daily["target_date"] == general["target_date"] == "2026-06-05"
    assert daily["outcome"]["target_price"] == general["outcome"]["target_price"] == 103.0
    assert daily["outcome"]["max_favorable_excursion_pct"] == 4.0
    assert daily["outcome"]["max_adverse_excursion_pct"] == 0.0


def test_forward_window_records_explicit_skip_reasons_for_missing_inputs() -> None:
    candidate = _candidate_snapshot()

    missing_future = evaluate_forward_window(
        candidate,
        price_series=[_price("2026-06-01", 100, 101, 99, 100)],
        benchmark_prices=[_price("2026-06-01", 1000, 1005, 995, 1000)],
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="unit-validation",
        hit_threshold_pct=0.0,
    )
    missing_benchmark = evaluate_forward_window(
        candidate,
        price_series=[
            _price("2026-06-01", 100, 101, 99, 100),
            _price("2026-06-02", 101, 104, 98, 102),
            _price("2026-06-03", 102, 106, 101, 104),
            _price("2026-06-04", 104, 108, 103, 106),
            _price("2026-06-05", 106, 110, 105, 108),
            _price("2026-06-08", 108, 112, 107, 110),
        ],
        benchmark_prices=[],
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="unit-validation",
        hit_threshold_pct=0.0,
    )
    stale_candidate = evaluate_forward_window(
        _candidate_snapshot(data_dates={"ohlcv": "2026-05-30"}),
        price_series=[_price("2026-06-01", 100, 101, 99, 100)],
        benchmark_prices=[_price("2026-06-01", 1000, 1005, 995, 1000)],
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="unit-validation",
        hit_threshold_pct=0.0,
    )

    assert missing_future["skip_reason"] == "missing_future_price"
    assert missing_benchmark["skip_reason"] == "missing_benchmark"
    assert stale_candidate["skip_reason"] == "stale_candidate_price"


def test_shared_forward_core_keeps_daily_and_general_outcomes_equivalent() -> None:
    daily_candidate = _candidate_snapshot()
    general_candidate = {
        "candidate_id": daily_candidate["candidate_id"],
        "symbol": daily_candidate["symbol"],
        "record_date": daily_candidate["record_date"],
        "data_dates": daily_candidate["data_dates"],
        "input_snapshot": {
            "ohlcv": {
                "close": daily_candidate["input_snapshot"]["ohlcv"]["close"],
            },
        },
    }
    prices = [
        _price("2026-06-01", 100, 101, 99, 100),
        _price("2026-06-02", 101, 104, 98, 102),
        _price("2026-06-03", 102, 106, 101, 104),
        _price("2026-06-04", 104, 108, 103, 106),
        _price("2026-06-05", 106, 110, 105, 108),
        _price("2026-06-08", 108, 112, 107, 110),
    ]
    benchmark = [
        _price("2026-06-01", 1000, 1005, 995, 1000),
        _price("2026-06-02", 1002, 1010, 1000, 1004),
        _price("2026-06-03", 1004, 1012, 1001, 1008),
        _price("2026-06-04", 1008, 1016, 1004, 1012),
        _price("2026-06-05", 1012, 1020, 1008, 1016),
        _price("2026-06-08", 1016, 1026, 1010, 1020),
    ]
    daily = evaluate_forward_window(
        daily_candidate,
        price_series=prices,
        benchmark_prices=benchmark,
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="parity-v1",
        hit_threshold_pct=0.0,
    )
    general = evaluate_shared_forward_window(
        general_candidate,
        price_series=prices,
        benchmark_prices=benchmark,
        adapter=GENERAL_ANALYSIS_FORWARD_ADAPTER,
        window_days=5,
        as_of_date=date(2026, 6, 8),
        benchmark_symbol="TAIEX",
        validation_version="parity-v1",
        hit_threshold_pct=0.0,
    )

    assert daily["status"] == general["status"]
    assert daily["target_date"] == general["target_date"]
    assert daily["skip_reason"] == general["skip_reason"]
    for key in (
        "forward_return_pct",
        "benchmark_return_pct",
        "excess_return_vs_benchmark_pct",
        "max_favorable_excursion_pct",
        "max_adverse_excursion_pct",
        "hit_above_threshold",
        "entry_price",
        "target_price",
        "target_date",
    ):
        assert daily["outcome"][key] == general["outcome"][key]


def test_forward_validation_fixture_report_is_deterministic_and_grouped() -> None:
    candidates, prices_by_symbol, benchmark_prices, benchmark_symbol = forward_validation_fixture_inputs(
        fixture_dir=FIXTURE_DIR,
        run_date=date(2026, 5, 29),
        market="TW",
    )

    first = build_forward_validation_report(
        candidates,
        price_series_by_symbol=prices_by_symbol,
        benchmark_prices=benchmark_prices,
        market="TW",
        sample_source="fixture",
        as_of_date=date(2026, 6, 26),
        windows=[5, 10, 20],
        benchmark_symbol=benchmark_symbol,
    ).report
    second = build_forward_validation_report(
        candidates,
        price_series_by_symbol=prices_by_symbol,
        benchmark_prices=benchmark_prices,
        market="TW",
        sample_source="fixture",
        as_of_date=date(2026, 6, 26),
        windows=[5, 10, 20],
        benchmark_symbol=benchmark_symbol,
    ).report

    assert first == second
    assert json.dumps(first, ensure_ascii=False, sort_keys=True)
    assert first["metadata"]["positioning"] == "rule_quality_calibration_diagnostic_not_performance_marketing"
    assert first["sample_summary"]["candidate_count"] == 4
    assert first["sample_summary"]["validated_by_window"] == {"5": 4, "10": 4, "20": 4}
    assert first["skip_reasons"] == {}
    assert "institutional_accumulation" in first["bucket_outcomes"]
    assert "price_volume_expanded_participation" in first["rule_outcomes"]
    assert first["version_manifest"]["live_scoring_changed"] is False
    assert first["version_manifest"]["live_ranking_changed"] is False


def test_forward_validation_reports_precision_recall_and_false_negative_from_shadow_pool() -> None:
    candidates, prices_by_symbol, benchmark_prices, benchmark_symbol = forward_validation_fixture_inputs(
        fixture_dir=FIXTURE_DIR,
        run_date=date(2026, 5, 29),
        market="TW",
    )
    candidates[0]["selection_status"] = "shadow"
    candidates[0]["prefilter_status"] = "rejected"
    candidates[0]["prefilter_reasons"] = [{"code": "overextended"}]

    evaluation = build_forward_validation_report(
        candidates,
        price_series_by_symbol=prices_by_symbol,
        benchmark_prices=benchmark_prices,
        market="TW",
        sample_source="fixture_with_shadow",
        as_of_date=date(2026, 6, 26),
        windows=[5],
        benchmark_symbol=benchmark_symbol,
    )

    rows = [row for row in evaluation.outcomes if row["status"] == "validated"]
    selected_rows = [row for row in rows if row["candidate_snapshot"]["selection_status"] == "selected"]
    shadow_rows = [row for row in rows if row["candidate_snapshot"]["selection_status"] == "shadow"]
    selected_hits = sum(row["outcome"]["hit_above_threshold"] is True for row in selected_rows)
    shadow_hits = sum(row["outcome"]["hit_above_threshold"] is True for row in shadow_rows)
    diagnostics = evaluation.report["selection_diagnostics"]["5"]

    assert diagnostics["selected_validation"]["validated_count"] == len(selected_rows)
    assert diagnostics["comparable_shadow_validation"]["validated_count"] == len(shadow_rows) == 1
    absolute = diagnostics["absolute_positive"]
    assert absolute["selected_hit_count"] == selected_hits
    assert absolute["comparable_shadow_hit_count"] == shadow_hits
    assert absolute["conditional_selected_precision"] == round(selected_hits / len(selected_rows), 4)
    assert absolute["observed_comparable_shadow_miss_share"] == round(
        shadow_hits / (selected_hits + shadow_hits),
        4,
    )
    assert evaluation.report["metadata"]["aggregation_scope"] == "evaluation_batch"
    selected_bucket_samples = sum(
        metrics["5"]["sample_count"]
        for metrics in evaluation.report["bucket_outcomes"].values()
    )
    assert selected_bucket_samples == len(selected_rows)


def test_forward_validation_separates_absolute_hit_from_benchmark_outperformance() -> None:
    candidate = _candidate_snapshot()
    candidate["selection_status"] = "selected"
    outcome = evaluate_forward_window(
        candidate,
        price_series=[
            _price("2026-06-01", 100, 100, 100, 100),
            _price("2026-06-02", 105, 105, 105, 105),
        ],
        benchmark_prices=[
            _price("2026-06-01", 1000, 1000, 1000, 1000),
            _price("2026-06-02", 1100, 1100, 1100, 1100),
        ],
        window_days=1,
        as_of_date=date(2026, 6, 2),
        benchmark_symbol="TAIEX",
        validation_version=FORWARD_VALIDATION_VERSION,
        hit_threshold_pct=0,
    )

    report = build_forward_validation_report_from_outcomes(
        [candidate],
        [outcome],
        market="TW",
        sample_source="unit",
        as_of_date=date(2026, 6, 2),
        windows=[1],
    )

    diagnostics = report["selection_diagnostics"]["1"]
    assert diagnostics["absolute_positive"]["selected_hit_count"] == 1
    assert diagnostics["benchmark_outperformance"]["selected_hit_count"] == 0


def test_forward_validation_selection_diagnostics_disclose_skips_and_zero_denominators() -> None:
    selected = _candidate_snapshot()
    selected["selection_status"] = "selected"
    shadow = _candidate_snapshot()
    shadow["candidate_id"] = 2
    shadow["symbol"] = "2454.TW"
    shadow["selection_status"] = "shadow"
    shadow["shadow_cohort"] = "comparable"
    skipped = {
        "candidate_id": 2,
        "symbol": "2454.TW",
        "signal_date": "2026-06-01",
        "window_days": 5,
        "validation_version": FORWARD_VALIDATION_VERSION,
        "benchmark_symbol": "TAIEX",
        "candidate_snapshot": DAILY_RADAR_FORWARD_ADAPTER.candidate_snapshot(shadow),
        "status": "skipped",
        "target_date": None,
        "skip_reason": "missing_future_price",
        "outcome": {},
    }

    report = build_forward_validation_report_from_outcomes(
        [selected, shadow],
        [skipped],
        market="TW",
        sample_source="unit",
        as_of_date=date(2026, 6, 30),
        windows=[5],
    )

    diagnostics = report["selection_diagnostics"]["5"]
    assert diagnostics["selected_validation"]["attempted_count"] == 0
    assert diagnostics["comparable_shadow_validation"] == {
        "attempted_count": 1,
        "validated_count": 0,
        "skipped_count": 1,
        "validation_rate": 0.0,
        "skip_rate": 1.0,
        "skip_reasons": {"missing_future_price": 1},
    }
    assert diagnostics["absolute_positive"]["conditional_selected_precision"] is None
    assert diagnostics["absolute_positive"]["conditional_recall_within_observed_comparable_pool"] is None


def test_persisted_skipped_outcome_is_not_visible_before_its_evaluation_as_of_date() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session)
        candidate = _add_candidate(session, run)
        snapshot = forward_validation_candidates_from_runs(session, market="TW")[0]
        skipped = {
            "candidate_id": candidate.id,
            "symbol": candidate.symbol,
            "signal_date": run.run_date.isoformat(),
            "window_days": 5,
            "validation_version": FORWARD_VALIDATION_VERSION,
            "benchmark_symbol": "TAIEX",
            "evaluation_as_of_date": "2026-06-08",
            "candidate_snapshot": DAILY_RADAR_FORWARD_ADAPTER.candidate_snapshot(snapshot),
            "status": "skipped",
            "target_date": None,
            "skip_reason": "missing_future_price",
            "outcome": {},
        }
        upsert_forward_validation_results(session, [skipped])

        assert persisted_forward_validation_outcomes(
            session,
            [snapshot],
            windows=[5],
            as_of_date=date(2026, 6, 2),
        ) == []
        visible = persisted_forward_validation_outcomes(
            session,
            [snapshot],
            windows=[5],
            as_of_date=date(2026, 6, 8),
        )

    assert len(visible) == 1
    assert visible[0]["skip_reason"] == "missing_future_price"


def test_forward_validation_internal_api_writes_idempotent_results(monkeypatch) -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 6, 8))
        run = _add_run(session)
        _add_candidate(session, run)
        for row_date, close in [
            (date(2026, 6, 1), 100),
            (date(2026, 6, 2), 102),
            (date(2026, 6, 3), 104),
            (date(2026, 6, 4), 106),
            (date(2026, 6, 5), 108),
            (date(2026, 6, 8), 110),
        ]:
            _add_raw(session, "2330.TW", row_date, close)
        for row_date, close in [
            (date(2026, 6, 1), 1000),
            (date(2026, 6, 2), 1004),
            (date(2026, 6, 3), 1008),
            (date(2026, 6, 4), 1012),
            (date(2026, 6, 5), 1016),
            (date(2026, 6, 8), 1020),
        ]:
            _add_raw(session, "TAIEX", row_date, close)
        session.commit()

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    try:
        client = TestClient(api.app)
        payload = {
            "mode": "due",
            "market": "TW",
            "as_of_date": "2026-06-08",
            "windows": [5],
            "benchmark_symbol": "TAIEX",
        }
        first = client.post(
            "/internal/daily-radar/forward-validation/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        second = client.post(
            "/internal/daily-radar/forward-validation/run",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["records_written"] == 1
    assert first.json()["validated_count"] == 1
    assert second.json()["records_written"] == 0
    assert second.json()["validated_count"] == 0
    assert first.json()["report"] == second.json()["report"]
    assert first.json()["report"]["metadata"]["aggregation_scope"] == "persisted_fixed_date_cohort"

    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(DailyRadarForwardValidationResult)) == 1
        row = session.execute(select(DailyRadarForwardValidationResult)).scalar_one()
        candidates = forward_validation_candidates_from_runs(session, market="TW")
        assert persisted_forward_validation_outcomes(
            session,
            candidates,
            windows=[5],
            as_of_date=date(2026, 6, 7),
        ) == []

    assert row.status == "validated"
    assert row.window_days == 5
    assert row.outcome["forward_return_pct"] == 10.0


def test_forward_validation_due_mode_only_writes_matured_windows(monkeypatch) -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 6, 8))
        matured_run = _add_run(session, run_date=date(2026, 6, 1))
        matured_candidate = _add_candidate(session, matured_run, symbol="2330.TW", close=100)
        recent_run = _add_run(session, run_date=date(2026, 6, 5))
        recent_candidate = _add_candidate(session, recent_run, symbol="2454.TW", close=200)
        matured_candidate_id = matured_candidate.id
        recent_candidate_id = recent_candidate.id
        for row_date, close in [
            (date(2026, 6, 1), 100),
            (date(2026, 6, 2), 102),
            (date(2026, 6, 3), 104),
            (date(2026, 6, 4), 106),
            (date(2026, 6, 5), 108),
            (date(2026, 6, 8), 110),
        ]:
            _add_raw(session, "2330.TW", row_date, close)
        for row_date, close in [
            (date(2026, 6, 5), 200),
            (date(2026, 6, 8), 202),
        ]:
            _add_raw(session, "2454.TW", row_date, close)
        for row_date, close in [
            (date(2026, 6, 1), 1000),
            (date(2026, 6, 2), 1004),
            (date(2026, 6, 3), 1008),
            (date(2026, 6, 4), 1012),
            (date(2026, 6, 5), 1016),
            (date(2026, 6, 8), 1020),
        ]:
            _add_raw(session, "TAIEX", row_date, close)
        session.commit()

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    try:
        client = TestClient(api.app)
        resp = client.post(
            "/internal/daily-radar/forward-validation/run",
            json={
                "mode": "due",
                "market": "TW",
                "as_of_date": "2026-06-08",
                "windows": [5],
                "benchmark_symbol": "TAIEX",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    data = resp.json()
    assert data["candidate_count"] == 2
    assert data["records_written"] == 1
    assert data["validated_count"] == 1
    assert data["skipped_count"] == 0
    assert data["retryable_skipped_count"] == 0
    assert data["terminal_skipped_count"] == 0
    assert data["report"]["skip_reasons"] == {}

    with Session(engine) as session:
        rows = session.execute(select(DailyRadarForwardValidationResult)).scalars().all()

    assert [row.candidate_id for row in rows] == [matured_candidate_id]
    assert recent_candidate_id not in [row.candidate_id for row in rows]


def test_forward_validation_due_mode_uses_official_sessions_not_weekdays(monkeypatch, official_calendar_fixture) -> None:
    official_calendar_fixture.closed_dates = {date(2026,6,4)}
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 6, 8))
        run = _add_run(session, run_date=date(2026, 6, 1))
        _add_candidate(session, run, symbol="2330.TW", close=100)
        # 2026-06-04 is intentionally absent from both series. Weekday count reaches
        # five by 2026-06-08, but the market-data trading rows only contain four
        # forward rows, so a 5-day window is not due yet.
        for row_date, close in [
            (date(2026, 6, 1), 100),
            (date(2026, 6, 2), 102),
            (date(2026, 6, 3), 104),
            (date(2026, 6, 5), 108),
            (date(2026, 6, 8), 110),
        ]:
            _add_raw(session, "2330.TW", row_date, close)
        for row_date, close in [
            (date(2026, 6, 1), 1000),
            (date(2026, 6, 2), 1004),
            (date(2026, 6, 3), 1008),
            (date(2026, 6, 5), 1016),
            (date(2026, 6, 8), 1020),
        ]:
            _add_raw(session, "TAIEX", row_date, close)
        session.commit()

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    try:
        resp = TestClient(api.app).post(
            "/internal/daily-radar/forward-validation/run",
            json={
                "mode": "due",
                "market": "TW",
                "as_of_date": "2026-06-08",
                "windows": [5],
                "benchmark_symbol": "TAIEX",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    data = resp.json()
    assert data["candidate_count"] == 1
    assert data["records_written"] == 0
    assert data["validated_count"] == 0
    assert data["skipped_count"] == 0
    assert data["retryable_skipped_count"] == 0
    assert data["terminal_skipped_count"] == 0
    assert data["report"]["skip_reasons"] == {}

    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(DailyRadarForwardValidationResult)) == 0


def test_due_windows_do_not_mark_recent_missing_price_series_as_mature() -> None:
    from ai_stock_sentinel.daily_radar.forward_validation import due_windows_by_candidate

    due = due_windows_by_candidate(
        [_candidate_snapshot()],
        as_of_date=date(2026, 6, 2),
        windows=[5, 10, 20],
        price_series_by_symbol={},
        benchmark_prices=[],
    )

    assert due == {}


def test_complete_due_windows_require_both_candidate_and_benchmark_rows() -> None:
    from ai_stock_sentinel.daily_radar.forward_validation import due_windows_by_candidate

    candidate = _candidate_snapshot()
    candidate_prices = [
        _price(f"2026-06-{day:02d}", 100 + day, 100 + day, 100 + day, 100 + day)
        for day in range(1, 22)
    ]
    benchmark_prices = [
        _price(f"2026-06-{day:02d}", 1000 + day, 1000 + day, 1000 + day, 1000 + day)
        for day in range(1, 21)
    ]

    discovery = due_windows_by_candidate(
        [candidate],
        as_of_date=date(2026, 6, 21),
        windows=[20],
        price_series_by_symbol={"2330.TW": candidate_prices},
        benchmark_prices=benchmark_prices,
    )
    complete = evaluation_ready_windows_by_candidate(
        [candidate],
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=date(2026, 6, 21),
        pending_windows_by_candidate={"id:1": [20]},
        price_series_by_symbol={"2330.TW": candidate_prices},
        benchmark_prices=benchmark_prices,
    )
    overdue = evaluation_ready_windows_by_candidate(
        [candidate],
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=date(2026, 7, 11),
        pending_windows_by_candidate={"id:1": [20]},
        price_series_by_symbol={"2330.TW": candidate_prices},
        benchmark_prices=benchmark_prices,
    )

    assert discovery == {"id:1": [20]}
    assert complete == {}
    assert overdue == {"id:1": [20]}


def test_complete_due_windows_require_candidate_rows_on_benchmark_dates() -> None:
    candidate = _candidate_snapshot()
    candidate_prices = [
        _price("2026-06-01", 100, 100, 100, 100),
        _price("2026-06-02", 101, 101, 101, 101),
        _price("2026-06-03", 102, 102, 102, 102),
        _price("2026-06-04", 999, 999, 999, 999),  # not a benchmark trading date
    ]
    benchmark_prices = [
        _price("2026-06-01", 1000, 1000, 1000, 1000),
        _price("2026-06-02", 1001, 1001, 1001, 1001),
        _price("2026-06-03", 1002, 1002, 1002, 1002),
        _price("2026-06-05", 1003, 1003, 1003, 1003),
    ]

    incomplete = evaluation_ready_windows_by_candidate(
        [candidate],
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=date(2026, 6, 5),
        pending_windows_by_candidate={"id:1": [3]},
        price_series_by_symbol={"2330.TW": candidate_prices},
        benchmark_prices=benchmark_prices,
    )
    complete = evaluation_ready_windows_by_candidate(
        [candidate],
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=date(2026, 6, 5),
        pending_windows_by_candidate={"id:1": [3]},
        price_series_by_symbol={
            "2330.TW": [
                *candidate_prices,
                _price("2026-06-05", 103, 103, 103, 103),
            ],
        },
        benchmark_prices=benchmark_prices,
    )

    assert incomplete == {}
    assert complete == {"id:1": [3]}


def test_forward_validation_uses_latest_public_rerun_for_each_run_date() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
        ],
    )
    with Session(engine) as session:
        first_run = _add_run(session, run_date=date(2026, 6, 1))
        first_run.created_at = datetime(2026, 6, 1, 10, tzinfo=timezone.utc)
        _add_candidate(session, first_run, symbol="2330.TW", close=100)
        latest_run = _add_run(session, run_date=date(2026, 6, 1))
        latest_run.created_at = datetime(2026, 6, 2, 1, tzinfo=timezone.utc)
        _add_candidate(session, latest_run, symbol="2454.TW", close=100)
        session.commit()

        candidates = forward_validation_candidates_from_runs(
            session,
            market="TW",
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 1),
        )

    assert [candidate["symbol"] for candidate in candidates] == ["2454.TW"]


def test_observation_origin_uses_history_before_requested_range_and_separates_policy():
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__])
    with Session(engine) as session:
        first = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 1)))
        repeated = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 2)))
        changed = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 3)))
        for row, policy in [(first, "s1"), (repeated, "s1"), (changed, "s2")]:
            row.input_snapshot = dict(row.input_snapshot) | {
                "versions": {"scoring_version": "v1", "rule_version": "r1", "config_version": "c1"},
                "selection_version": policy,
            }
        session.commit()
        snapshots = forward_validation_candidates_from_runs(
            session, market="TW", start_date=date(2026, 6, 2), end_date=date(2026, 6, 3))
        assert snapshots[0]["observation_origin"]["first_seen_date"] == "2026-06-01"
        assert snapshots[0]["observation_origin"]["candidate_id"] == first.id
        assert snapshots[1]["observation_origin"]["first_seen_date"] == "2026-06-03"


def test_v31_starts_a_new_first_observation_for_the_same_stock():
    from ai_stock_sentinel.daily_radar.observation_validation import observation_report
    from ai_stock_sentinel.daily_radar.pool_quality import strategy_cohort
    from ai_stock_sentinel.daily_radar.scoring import RULE_VERSION, SCORING_CONFIG_VERSION, SCORING_VERSION

    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__])
    old = {"scoring_version": "daily-radar-scoring-v3.0", "rule_version": "daily-radar-rules-v3.0"}
    live = {"scoring_version": SCORING_VERSION, "rule_version": RULE_VERSION}
    with Session(engine) as session:
        for day, versions in enumerate((old, live, live), start=1):
            row = _add_candidate(session, _add_run(session, run_date=date(2026, 6, day)))
            row.input_snapshot = row.input_snapshot | {
                "versions": versions | {"config_version": SCORING_CONFIG_VERSION},
                "selection_version": "quality-selection-v2",
            }
        session.commit()
        snapshots = forward_validation_candidates_from_runs(session, market="TW")

    first, changed, repeated = snapshots
    assert strategy_cohort(first) != strategy_cohort(changed) == strategy_cohort(repeated)
    assert [s["observation_origin"]["first_seen_date"] for s in snapshots] == [
        "2026-06-01", "2026-06-02", "2026-06-02",
    ]
    report = observation_report(snapshots, [], [5], as_of_date=date(2026, 6, 30))
    stats = [cohort["windows"]["5"]["all_selected"] for cohort in report["cohorts"]]
    assert [(s["selected_count"], s["excluded_repeat_count"]) for s in stats] == [(1, 0), (2, 1)]


def test_forward_validation_does_not_resurrect_old_candidates_when_latest_public_run_is_empty():
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__])
    with Session(engine) as session:
        _add_candidate(session, _add_run(session))
        latest = _add_run(session)
        latest.candidate_count = 0
        session.commit()
        assert forward_validation_candidates_from_runs(session, market="TW") == []


@pytest.mark.parametrize("old_status", ["shadow", "superseded", "failed"])
def test_observation_origin_does_not_resurrect_shadow_failed_or_superseded_signal(old_status):
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__])
    with Session(engine) as session:
        old_run = _add_run(session, run_date=date(2026, 6, 1))
        old = _add_candidate(session, old_run)
        if old_status == "shadow":
            old.selection_status, old.shadow_cohort = "shadow", "comparable"
        elif old_status == "failed":
            old_run.status = "failed"
        else:
            # The latest public revision removed this symbol altogether.
            _add_run(session, run_date=date(2026, 6, 1))
        current = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 2)))
        future = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 3)))
        session.commit()
        snapshot = forward_validation_candidates_from_runs(
            session, market="TW", start_date=date(2026, 6, 2), end_date=date(2026, 6, 2))[0]
        assert snapshot["observation_origin"]["candidate_id"] == current.id
        assert snapshot["observation_origin"]["candidate_id"] != future.id


def test_observation_diagnostic_persists_idempotently_without_changing_return_values():
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
                                           DailyRadarForwardValidationResult.__table__])
    with Session(engine) as session:
        row = _add_candidate(session, _add_run(session))
        row.input_snapshot = dict(row.input_snapshot) | {
            "indicators": {"support_level": 95, "resistance_level": 105}}
        session.flush()
        candidates = forward_validation_candidates_from_runs(session, market="TW")
        rows = [_price("2026-06-01", 100, 101, 99, 100),
                *[_price(day, close, close + 1, close - 1, close) for day, close in [
                    ("2026-06-02", 103), ("2026-06-03", 106), ("2026-06-04", 107),
                    ("2026-06-05", 108), ("2026-06-08", 109)]]]
        evaluation = build_forward_validation_report(
            candidates, price_series_by_symbol={row.symbol: rows}, benchmark_prices=rows,
            market="TW", sample_source="test", as_of_date=date(2026, 6, 8), windows=[5])
        upsert_forward_validation_results(session, evaluation.outcomes)
        upsert_forward_validation_results(session, evaluation.outcomes)
        persisted = persisted_forward_validation_outcomes(
            session, candidates, windows=[5], as_of_date=date(2026, 6, 8))
        assert session.scalar(select(func.count()).select_from(DailyRadarForwardValidationResult)) == 1
        assert persisted[0]["outcome"] == evaluation.outcomes[0]["outcome"]
        assert persisted[0]["outcome"]["forward_return_pct"] == 9
        assert persisted[0]["outcome"]["observation_diagnostic"]["confirmation_date"] == "2026-06-04"


@pytest.mark.parametrize("refresh", [False, True])
def test_overlapping_final_snapshots_keep_conflict_through_due_planning_and_persistence(refresh):
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
                                           DailyRadarForwardValidationResult.__table__, StockRawData.__table__])
    with Session(engine) as session:
        row = _add_candidate(session, _add_run(session))
        row.input_snapshot = dict(row.input_snapshot) | {
            "indicators": {"support_level": 95, "resistance_level": 105}}
        days = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05", "2026-06-08"]
        latest = [_price(day, close, close + 1, close - 1, close)
                  for day, close in zip(days, [100, 106, 107, 108, 109, 110], strict=True)]
        old = [dict(item) for item in latest[:-1]]
        old[2] = _price(days[2], 94, 95, 93, 94)
        for record_day, history in [(date(2026, 6, 5), old), (date(2026, 6, 8), latest)]:
            session.add(StockRawData(symbol=row.symbol, record_date=record_day, raw_data_is_final=True,
                                     technical={"price_history": history}, institutional={}, fundamental={}))
        session.flush()
        candidates = forward_validation_candidates_from_runs(session, market="TW")
        loaded = load_price_series_from_raw_data(session, symbols=[row.symbol],
                                                start_date=date(2026, 6, 1), end_date=date(2026, 6, 8))
        if refresh:
            loaded[row.symbol] = loaded[row.symbol][:-1]
        benchmark = [_price(day, 1000, 1000, 1000, 1000) for day in days]
        fetched = []

        def fetch_prices(symbols, **kwargs):
            fetched.extend(symbols)
            return {row.symbol: latest}

        prepared = prepare_due_forward_validation(
            candidates, adapter=DAILY_RADAR_FORWARD_ADAPTER, pending_windows_by_candidate={f"id:{row.id}": [5]},
            price_series_by_symbol=loaded, benchmark_prices=benchmark, benchmark_symbol="TAIEX",
            as_of_date=date(2026, 6, 8), price_start_date=date(2026, 6, 1), fetch_prices=fetch_prices)
        assert fetched == ([row.symbol] if refresh else [])
        evaluation = build_forward_validation_report(
            candidates, price_series_by_symbol=prepared.price_series_by_symbol,
            benchmark_prices=prepared.benchmark_prices, market="TW", sample_source="test",
            as_of_date=date(2026, 6, 8), windows=[5],
            windows_by_candidate=prepared.evaluation_windows_by_candidate)
        outcome = evaluation.outcomes[0]
        assert outcome["status"] == "skipped"
        assert outcome["skip_reason"] == "conflicting_price_records"
        assert "forward_return_pct" not in outcome["outcome"]
        upsert_forward_validation_results(session, evaluation.outcomes)
        saved = persisted_forward_validation_outcomes(session, candidates, windows=[5], as_of_date=date(2026, 6, 8))
        report = build_forward_validation_report_from_outcomes(
            candidates, saved, market="TW", sample_source="test", as_of_date=date(2026, 6, 8),
            windows=[5], benchmark_prices=benchmark)
        assert saved[0]["skip_reason"] == "conflicting_price_records"
        assert report["skip_reasons"] == {"conflicting_price_records": 1}


def test_benchmark_prices_fall_back_to_latest_prepared_market_context() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarPreparedRun.__table__])
    with Session(engine) as session:
        session.add(
            DailyRadarPreparedRun(
                run_date=date(2026, 6, 8),
                market="TW",
                status="prepared",
                selected_symbols=[],
                universe=[],
                symbol_count=0,
                market_context={
                    "benchmark": {
                        "symbol": "TAIEX",
                        "price_history": [
                            {"date": "2026-06-05", "close": 1000},
                            {"date": "2026-06-08", "close": 1010},
                        ],
                    }
                },
                step_statuses={},
                errors=[],
            )
        )
        session.add(
            DailyRadarPreparedRun(
                run_date=date(2026, 6, 9),
                market="TW",
                status="prepared",
                selected_symbols=[],
                universe=[],
                symbol_count=0,
                market_context={},
                step_statuses={},
                errors=[],
            )
        )
        session.commit()
        prices = load_benchmark_prices_from_prepared_market_context(
            session,
            market="TW",
            benchmark_symbol="TAIEX",
            as_of_date=date(2026, 6, 9),
        )

    assert prices == [
        {"date": "2026-06-05", "open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        {"date": "2026-06-08", "open": 1010.0, "high": 1010.0, "low": 1010.0, "close": 1010.0},
    ]


def test_benchmark_price_loader_uses_older_complete_required_date_fallback() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarPreparedRun.__table__])
    with Session(engine) as session:
        for run_date, history in [
            (
                date(2026, 6, 8),
                [
                    {"date": "2026-06-05", "close": 1000},
                    {"date": "2026-06-08", "close": 1010},
                ],
            ),
            (
                date(2026, 6, 9),
                [{"date": "2026-06-08", "close": 1010}],
            ),
        ]:
            session.add(DailyRadarPreparedRun(
                run_date=run_date,
                market="TW",
                status="prepared",
                selected_symbols=[],
                universe=[],
                symbol_count=0,
                market_context={
                    "benchmark": {
                        "symbol": "TAIEX",
                        "price_history": history,
                    },
                },
                step_statuses={},
                errors=[],
            ))
        session.commit()

        prices = load_benchmark_prices_from_prepared_market_context(
            session,
            market="TW",
            benchmark_symbol="TAIEX",
            as_of_date=date(2026, 6, 9),
            required_dates=[date(2026, 6, 5), date(2026, 6, 8)],
        )

    assert [row["date"] for row in prices] == ["2026-06-05", "2026-06-08"]


def test_benchmark_price_loader_rejects_non_finite_newest_complete_run() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(engine, tables=[DailyRadarPreparedRun.__table__])
    with Session(engine) as session:
        for run_date, final_close in [
            (date(2026, 6, 8), 1010.0),
            (date(2026, 6, 9), float("inf")),
        ]:
            session.add(DailyRadarPreparedRun(
                run_date=run_date,
                market="TW",
                status="prepared",
                selected_symbols=[],
                universe=[],
                symbol_count=0,
                market_context={
                    "benchmark": {
                        "symbol": "TAIEX",
                        "price_history": [
                            {"date": "2026-06-05", "close": 1000},
                            {"date": "2026-06-08", "close": final_close},
                        ],
                    },
                },
                step_statuses={},
                errors=[],
            ))
        session.commit()

        prices = load_benchmark_prices_from_prepared_market_context(
            session,
            market="TW",
            benchmark_symbol="TAIEX",
            as_of_date=date(2026, 6, 9),
            required_dates=[date(2026, 6, 5), date(2026, 6, 8)],
        )

    assert prices[-1]["close"] == 1010.0


def test_retryable_and_unverified_calendar_windows_are_retried_but_stale_is_terminal() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session)
        candidate = _add_candidate(session, run)
        session.flush()
        retryable_summary = upsert_forward_validation_results(
            session,
            [
                {
                    "candidate_id": candidate.id,
                    "window_days": 5,
                    "validation_version": FORWARD_VALIDATION_VERSION,
                    "status": "skipped",
                    "signal_date": "2026-06-01",
                    "benchmark_symbol": "TAIEX",
                    "outcome": {},
                    "skip_reason": "missing_benchmark",
                }
            ],
        )

        pending = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
        )
        terminal_summary = upsert_forward_validation_results(
            session,
            [
                {
                    "candidate_id": candidate.id,
                    "window_days": 5,
                    "validation_version": FORWARD_VALIDATION_VERSION,
                    "status": "skipped",
                    "signal_date": "2026-06-01",
                    "benchmark_symbol": "TAIEX",
                    "evaluation_as_of_date": "2026-06-10",
                    "outcome": {},
                    "skip_reason": "stale_candidate_price",
                }
            ],
        )
        stale = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
        )
        result = session.execute(select(DailyRadarForwardValidationResult)).scalar_one()
        result.status = "validated"
        result.skip_reason = None
        session.flush()
        completed = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
        )

    assert retryable_summary["skipped_count"] == 1
    assert retryable_summary["retryable_skipped_count"] == 1
    assert retryable_summary["terminal_skipped_count"] == 0
    assert terminal_summary["skipped_count"] == 1
    assert terminal_summary["retryable_skipped_count"] == 0
    assert terminal_summary["terminal_skipped_count"] == 1
    assert pending == {f"id:{candidate.id}": [5]}
    assert stale == {}
    assert completed == {f"id:{candidate.id}": [5]}


def test_legacy_terminal_skip_without_evaluation_date_is_requeued() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session)
        candidate = _add_candidate(session, run)
        session.flush()
        session.add(
            DailyRadarForwardValidationResult(
                candidate_id=candidate.id,
                window_days=5,
                validation_version=FORWARD_VALIDATION_VERSION,
                status="skipped",
                signal_date=run.run_date,
                target_date=None,
                benchmark_symbol="TAIEX",
                evaluation_as_of_date=None,
                outcome={},
                skip_reason="stale_candidate_price",
            )
        )
        session.flush()

        pending = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
        )
        snapshot = forward_validation_candidates_from_runs(session, market="TW")[0]
        persisted = persisted_forward_validation_outcomes(
            session,
            [snapshot],
            windows=[5],
            as_of_date=date(2026, 6, 30),
        )

    assert pending == {f"id:{candidate.id}": [5]}
    assert persisted == []


def test_daily_radar_validation_rejects_and_requeues_identity_mismatches() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session)
        candidate = _add_candidate(session, run)
        candidate.input_snapshot = {
            **candidate.input_snapshot,
            "replay_input": {
                "market_context": {
                    "benchmark": {"symbol": "TAIEX"},
                }
            },
        }
        session.flush()

        with pytest.raises(ValueError, match="benchmark must match"):
            validate_forward_validation_benchmark(
                [
                    {
                        "candidate_id": candidate.id,
                        "input_snapshot": candidate.input_snapshot,
                    }
                ],
                benchmark_symbol="SPY",
            )
        with pytest.raises(ValueError, match="validation identity"):
            upsert_forward_validation_results(
                session,
                [
                    {
                        "candidate_id": candidate.id,
                        "window_days": 5,
                        "validation_version": FORWARD_VALIDATION_VERSION,
                        "status": "validated",
                        "signal_date": "2026-06-02",
                        "benchmark_symbol": "TAIEX",
                        "outcome": {"forward_return_pct": 1.0},
                        "skip_reason": None,
                    }
                ],
            )
        session.add(
            DailyRadarForwardValidationResult(
                candidate_id=candidate.id,
                window_days=5,
                validation_version=FORWARD_VALIDATION_VERSION,
                status="validated",
                signal_date=run.run_date,
                target_date=date(2026, 6, 8),
                benchmark_symbol="SPY",
                outcome={"forward_return_pct": 1.0},
                skip_reason=None,
            )
        )
        session.flush()

        pending = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
            benchmark_symbol="TAIEX",
        )

    assert pending == {f"id:{candidate.id}": [5]}


def test_legacy_v1_result_does_not_block_current_validation_version() -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session)
        candidate = _add_candidate(session, run)
        session.flush()
        session.add(
            DailyRadarForwardValidationResult(
                candidate_id=candidate.id,
                window_days=5,
                validation_version="daily-radar-forward-validation-v1",
                status="validated",
                signal_date=date(2026, 6, 1),
                target_date=date(2026, 6, 8),
                benchmark_symbol="TAIEX",
                outcome={"forward_return_pct": 1.0},
                skip_reason=None,
            )
        )
        session.flush()

        pending = exclude_persisted_daily_radar_windows(
            session,
            {f"id:{candidate.id}": [5]},
        )

    assert FORWARD_VALIDATION_VERSION == "daily-radar-forward-validation-v2"
    assert pending == {f"id:{candidate.id}": [5]}


def test_forward_price_refresh_only_targets_incomplete_due_symbols_and_merges_rows() -> None:
    candidates = [
        _candidate_snapshot() | {"candidate_id": 1, "symbol": "2330.TW"},
        _candidate_snapshot() | {"candidate_id": 2, "symbol": "2317.TW"},
    ]
    existing = {
        "2330.TW": [
            _price("2026-06-01", 100, 100, 100, 100),
            _price("2026-06-02", 101, 101, 101, 101),
            _price("2026-06-03", 102, 102, 102, 102),
            _price("2026-06-04", 103, 103, 103, 103),
            _price("2026-06-05", 104, 104, 104, 104),
            _price("2026-06-08", 105, 105, 105, 105),
        ],
        "2317.TW": [_price("2026-06-01", 100, 100, 100, 100)],
    }

    required = symbols_requiring_forward_price_refresh(
        candidates,
        windows_by_candidate={"id:1": [5], "id:2": [5]},
        price_series_by_symbol=existing,
        as_of_date=date(2026, 6, 8),
    )
    merged = merge_price_series(
        existing,
        {"2317.TW": [_price("2026-06-02", 101, 101, 101, 101)]},
    )

    assert required == ["2317.TW"]
    assert [row["date"] for row in merged["2317.TW"]] == ["2026-06-01", "2026-06-02"]


def test_forward_price_refresh_treats_close_only_rows_as_incomplete_ohlc() -> None:
    candidate = _candidate_snapshot() | {"candidate_id": 1, "symbol": "2330.TW"}
    rows = [
        _price("2026-06-01", 100, 100, 100, 100),
        {"date": "2026-06-02", "close": 101},
        _price("2026-06-03", 102, 102, 102, 102),
        _price("2026-06-04", 103, 103, 103, 103),
        _price("2026-06-05", 104, 104, 104, 104),
        _price("2026-06-08", 105, 105, 105, 105),
    ]

    required = symbols_requiring_forward_price_refresh(
        [candidate],
        windows_by_candidate={"id:1": [5]},
        price_series_by_symbol={"2330.TW": rows},
        as_of_date=date(2026, 6, 8),
    )

    assert required == ["2330.TW"]


@pytest.mark.parametrize(
    "invalid_high",
    [float("nan"), 10**1000],
    ids=["nan", "overflow"],
)
def test_forward_price_provider_does_not_fabricate_missing_high_low_from_close(
    invalid_high: float | int,
) -> None:
    frame_index = pd.to_datetime(["2026-06-02"])
    frame = pd.DataFrame(
        {
            "Open": [100.0],
            "High": pd.Series([invalid_high], index=frame_index, dtype=object),
            "Low": [float("nan")],
            "Close": [100.0],
        },
        index=frame_index,
    )

    assert _price_rows(frame) == [
        {"date": "2026-06-02", "open": 100.0, "high": None, "low": None, "close": 100.0, "open_observed": True},
    ]
    frame.loc[frame_index[0], "Open"] = float("nan")
    assert _price_rows(frame)[0]["open_observed"] is False
    assert _price_rows(frame)[0]["open"] == 100


def test_merge_price_series_does_not_erase_existing_ohlc_with_close_only_row() -> None:
    merged = merge_price_series(
        {"2330.TW": [_price("2026-06-02", 95, 110, 80, 100)]},
        {"2330.TW": [{"date": "2026-06-02", "close": 101}]},
    )

    assert merged["2330.TW"] == [
        {"date": "2026-06-02", "open": 95.0, "high": 110.0, "low": 80.0, "close": 101.0,
         "ohlc_conflict_fields": ["close"]},
    ]


@pytest.mark.parametrize(
    "invalid_high",
    [float("nan"), float("inf"), 0, -1, 10**1000],
    ids=["nan", "infinity", "zero", "negative", "overflow"],
)
def test_merge_price_series_keeps_valid_fallback_for_invalid_refresh_field(
    invalid_high: float,
) -> None:
    merged = merge_price_series(
        {"2330.TW": [_price("2026-06-02", 95, 110, 80, 100)]},
        {"2330.TW": [{
            "date": "2026-06-02",
            "open": 96,
            "high": invalid_high,
            "low": 81,
            "close": 101,
        }]},
    )

    assert merged["2330.TW"] == [
        {"date": "2026-06-02", "open": 96.0, "high": 110.0, "low": 81.0, "close": 101.0,
         "ohlc_conflict_fields": ["open", "low", "close"]},
    ]


def test_forward_price_refresh_targets_symbol_missing_a_benchmark_trading_date() -> None:
    candidate = _candidate_snapshot()
    required = symbols_requiring_forward_price_refresh(
        [candidate],
        windows_by_candidate={"id:1": [3]},
        price_series_by_symbol={
            "2330.TW": [
                _price("2026-06-01", 100, 100, 100, 100),
                _price("2026-06-02", 101, 101, 101, 101),
                _price("2026-06-03", 102, 102, 102, 102),
                _price("2026-06-04", 999, 999, 999, 999),
            ],
        },
        benchmark_prices=[
            _price("2026-06-01", 1000, 1000, 1000, 1000),
            _price("2026-06-02", 1001, 1001, 1001, 1001),
            _price("2026-06-03", 1002, 1002, 1002, 1002),
            _price("2026-06-05", 1003, 1003, 1003, 1003),
        ],
        as_of_date=date(2026, 6, 5),
    )

    assert required == ["2330.TW"]


def test_due_endpoint_fetches_missing_candidate_prices_from_provider(monkeypatch) -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            DailyRadarPreparedRun.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        run = _add_run(session, run_date=date(2026, 6, 1))
        _add_candidate(session, run, symbol="2330.TW", close=100)
        session.add(
            DailyRadarPreparedRun(
                run_date=date(2026, 6, 8),
                market="TW",
                status="prepared",
                selected_symbols=[],
                universe=[],
                symbol_count=0,
                market_context={
                    "benchmark": {
                        "symbol": "TAIEX",
                        "price_history": [
                            {"date": "2026-06-01", "close": 1000},
                            {"date": "2026-06-02", "close": 1001},
                            {"date": "2026-06-03", "close": 1002},
                            {"date": "2026-06-04", "close": 1003},
                            {"date": "2026-06-05", "close": 1004},
                            {"date": "2026-06-08", "close": 1005},
                        ],
                    }
                },
                step_statuses={},
                errors=[],
            )
        )
        session.commit()

    class FakePriceProvider:
        calls: list[list[str]] = []

        def fetch(self, symbols, *, start_date, end_date):
            self.calls.append(list(symbols))
            return {
                "2330.TW": [
                    _price("2026-06-01", 100, 100, 100, 100),
                    _price("2026-06-02", 101, 101, 101, 101),
                    _price("2026-06-03", 102, 102, 102, 102),
                    _price("2026-06-04", 103, 103, 103, 103),
                    _price("2026-06-05", 104, 104, 104, 104),
                    _price("2026-06-08", 105, 105, 105, 105),
                ]
            }

    provider = FakePriceProvider()
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    api.app.dependency_overrides[get_forward_price_provider] = lambda: provider
    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/forward-validation/run",
            json={
                "mode": "due",
                "market": "TW",
                "as_of_date": "2026-06-08",
                "windows": [5],
                "benchmark_symbol": "TAIEX",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_forward_price_provider, None)

    assert response.status_code == 200
    assert response.json()["validated_count"] == 1
    assert provider.calls == [["2330.TW"]]


def test_forward_validation_due_mode_waits_for_incomplete_benchmark_window(monkeypatch) -> None:
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 6, 8))
        run = _add_run(session, run_date=date(2026, 6, 1))
        _add_candidate(session, run, symbol="2330.TW", close=100)
        for row_date, close in [
            (date(2026, 6, 1), 100),
            (date(2026, 6, 2), 102),
            (date(2026, 6, 3), 104),
            (date(2026, 6, 4), 106),
            (date(2026, 6, 5), 108),
            (date(2026, 6, 8), 110),
        ]:
            _add_raw(session, "2330.TW", row_date, close)
        for row_date, close in [
            (date(2026, 6, 1), 1000),
            (date(2026, 6, 2), 1004),
            (date(2026, 6, 3), 1008),
            (date(2026, 6, 5), 1016),
            (date(2026, 6, 8), 1020),
        ]:
            _add_raw(session, "TAIEX", row_date, close)
        session.commit()

    class MissingBenchmarkProvider:
        def fetch(self, symbols, *, start_date, end_date):
            return {}

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    api.app.dependency_overrides[get_forward_price_provider] = lambda: MissingBenchmarkProvider()
    try:
        resp = TestClient(api.app).post(
            "/internal/daily-radar/forward-validation/run",
            json={
                "mode": "due",
                "market": "TW",
                "as_of_date": "2026-06-08",
                "windows": [5],
                "benchmark_symbol": "TAIEX",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_forward_price_provider, None)

    assert resp.status_code == 200
    data = resp.json()
    assert data["records_written"] == 1
    assert data["validated_count"] == 0
    assert data["skipped_count"] == 1
    assert data["retryable_skipped_count"] == 1
    assert data["terminal_skipped_count"] == 0
    assert data["report"]["skip_reasons"] == {"missing_benchmark": 1}

    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(DailyRadarForwardValidationResult)) == 1


def test_due_mode_recomputes_candidate_refresh_after_benchmark_expands(monkeypatch, official_calendar_fixture) -> None:
    official_calendar_fixture.closed_dates = {date(2026,6,4)}
    engine = _forward_validation_sqlite_engine()
    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            DailyRadarForwardValidationResult.__table__,
            StockRawData.__table__,
        ],
    )
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 6, 5))
        run = _add_run(session, run_date=date(2026, 6, 1))
        _add_candidate(session, run, symbol="2330.TW", close=100)
        for symbol, rows in {
            "2330.TW": [
                (date(2026, 6, 1), 100),
                (date(2026, 6, 2), 101),
                (date(2026, 6, 3), 102),
                (date(2026, 6, 4), 999),
            ],
            "TAIEX": [
                (date(2026, 6, 1), 1000),
                (date(2026, 6, 2), 1001),
                (date(2026, 6, 3), 1002),
            ],
        }.items():
            for row_date, close in rows:
                _add_raw(session, symbol, row_date, close)
        session.commit()

    class ExpandingBenchmarkProvider:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def fetch(self, symbols, *, start_date, end_date):
            ordered = list(symbols)
            self.calls.append(ordered)
            rows = {
                "TAIEX": [
                    _price("2026-06-01", 1000, 1002, 998, 1000),
                    _price("2026-06-02", 1001, 1003, 999, 1001),
                    _price("2026-06-03", 1002, 1004, 1000, 1002),
                    _price("2026-06-05", 1003, 1003, 1003, 1003),
                ],
                "2330.TW": [
                    _price("2026-06-01", 100, 102, 98, 100),
                    _price("2026-06-02", 101, 103, 99, 101),
                    _price("2026-06-03", 102, 104, 100, 102),
                    _price("2026-06-04", 999, 1001, 997, 999),
                    _price("2026-06-05", 103, 103, 103, 103),
                ],
            }
            return {symbol: rows[symbol] for symbol in ordered}

    provider = ExpandingBenchmarkProvider()
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    api.app.dependency_overrides[get_forward_price_provider] = lambda: provider
    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/forward-validation/run",
            json={
                "mode": "due",
                "market": "TW",
                "as_of_date": "2026-06-05",
                "windows": [3],
                "benchmark_symbol": "TAIEX",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_forward_price_provider, None)

    assert response.status_code == 200
    assert response.json()["validated_count"] == 1
    assert provider.calls == [["TAIEX"], ["2330.TW"]]

    with Session(engine) as session:
        result = session.execute(select(DailyRadarForwardValidationResult)).scalar_one()

    assert result.target_date == date(2026, 6, 5)


def test_forward_validation_migration_creates_idempotency_key_and_indexes() -> None:
    upgrade_sql = _render_forward_validation_migration_sql("upgrade")
    downgrade_sql = _render_forward_validation_migration_sql("downgrade")

    assert "CREATE TABLE daily_radar_forward_validation_results" in upgrade_sql
    assert "FOREIGN KEY(candidate_id) REFERENCES daily_radar_candidates (id)" in upgrade_sql
    assert "uq_daily_radar_forward_validation_candidate_window_version" in upgrade_sql
    assert "CREATE INDEX idx_daily_radar_forward_validation_candidate_id" in upgrade_sql
    assert "CREATE INDEX idx_daily_radar_forward_validation_window_days" in upgrade_sql
    assert "CREATE INDEX idx_daily_radar_forward_validation_status" in upgrade_sql
    assert "JSONB" in upgrade_sql
    assert "DROP TABLE daily_radar_forward_validation_results" in downgrade_sql


def _load_forward_validation_migration() -> ModuleType:
    migration_paths = sorted(
        Path(__file__).parents[1].joinpath("alembic", "versions").glob(
            "*_add_daily_radar_forward_validation_results.py"
        )
    )
    assert len(migration_paths) == 1
    spec = importlib.util.spec_from_file_location("daily_radar_forward_validation_migration", migration_paths[0])
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_forward_validation_migration_sql(direction: str) -> str:
    migration = _load_forward_validation_migration()
    buffer = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    operations = Operations(context)
    original_op = migration.op
    migration.op = operations
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op
    return buffer.getvalue()


def _forward_validation_sqlite_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    return engine


def test_due_api_persists_proven_terminal_but_keeps_unknown_gaps_retryable(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
        DailyRadarForwardValidationResult.__table__, StockRawData.__table__])
    days = ["2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24", "2026-09-29", "2026-09-30"]
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 10, 21))
        run = _add_run(session, run_date=date(2026, 9, 21))
        known = _add_candidate(session, run, symbol="8183.TWO")
        unknown = _add_candidate(session, run, symbol="9999.TWO")
        known_id, unknown_id = known.id, unknown.id
        for day in days:
            _add_raw(session, "TAIEX", date.fromisoformat(day), 1000)
        for symbol in ("8183.TWO", "9999.TWO"):
            for day in days[:2]:
                _add_raw(session, symbol, date.fromisoformat(day), 100)
        session.commit()
    calls = []

    class Prices:
        def fetch(self, symbols, *, start_date, end_date):
            calls.append(set(symbols))
            return {symbol: [_price(d, 100, 102, 98, 100) for d in days[:2]] for symbol in symbols}

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    api.app.dependency_overrides[get_forward_price_provider] = lambda: Prices()
    try:
        client = TestClient(api.app)
        request = {"mode": "due", "as_of_date": "2026-10-21", "windows": [5]}
        first = client.post("/internal/daily-radar/forward-validation/run", json=request,
                            headers={"Authorization": "Bearer test-token"})
        second = client.post("/internal/daily-radar/forward-validation/run", json=request,
                             headers={"Authorization": "Bearer test-token"})
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_forward_price_provider, None)
    assert first.status_code == second.status_code == 200
    assert first.json()["terminal_skipped_count"] == 1
    assert first.json()["retryable_skipped_count"] == 1
    assert first.json()["report"]["current_run_skip_reasons"] == {
        "trading_terminated_in_window": 1, "missing_future_price": 1}
    gap = next(g for g in first.json()["report"]["current_run_gaps"] if g["candidate_id"] == unknown_id)
    assert gap["missing_dates"] == days[2:]
    assert second.json()["records_written"] == 1
    assert second.json()["report"]["current_run_skip_reasons"] == {"missing_future_price": 1}
    assert second.json()["report"]["skip_reasons"] == {"trading_terminated_in_window": 1, "missing_future_price": 1}
    assert calls == [{"8183.TWO", "9999.TWO"}, {"9999.TWO"}]
    with Session(engine) as session:
        pending = {f"id:{known_id}": [5]}
        assert exclude_persisted_daily_radar_windows(session, pending, as_of_date=date(2026, 9, 30)) == pending
        row = session.scalar(select(DailyRadarForwardValidationResult).where(
            DailyRadarForwardValidationResult.candidate_id == known_id))
        row.outcome = {}
        session.flush()
        assert exclude_persisted_daily_radar_windows(session, pending, as_of_date=date(2026, 10, 21)) == pending
    engine.dispose()


def test_backdated_due_run_preserves_completed_window_evaluated_later(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__,
        DailyRadarForwardValidationResult.__table__, StockRawData.__table__])
    days = ["2026-09-11", "2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]
    with Session(engine) as session:
        _add_validation_checkpoint(session, date(2026, 10, 14))
        run = _add_run(session, run_date=date(2026, 9, 11))
        candidate = _add_candidate(session, run, symbol="8183.TWO")
        candidate_id = candidate.id
        snapshot = {**_candidate_snapshot(), "candidate_id": candidate_id, "symbol": "8183.TWO",
                    "record_date": "2026-09-11", "data_dates": {"ohlcv": "2026-09-11"}}
        outcome = evaluate_forward_window(snapshot,
            price_series=[_price(day, 100, 102, 98, 100) for day in days],
            benchmark_prices=[_price(day, 1000, 1002, 998, 1000) for day in days],
            window_days=5, as_of_date=date(2026, 10, 21), benchmark_symbol="TAIEX",
            validation_version=FORWARD_VALIDATION_VERSION, hit_threshold_pct=0,
        )
        assert outcome["status"] == "validated"
        upsert_forward_validation_results(session, [outcome])
        for day in days:
            _add_raw(session, "TAIEX", date.fromisoformat(day), 1000)
        session.commit()
    calls = []

    class EmptyPrices:
        def fetch(self, symbols, *, start_date, end_date):
            calls.append(symbols)
            return {}

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    api.app.dependency_overrides[get_db] = lambda: Session(engine)
    api.app.dependency_overrides[get_forward_price_provider] = lambda: EmptyPrices()
    try:
        response = TestClient(api.app).post("/internal/daily-radar/forward-validation/run",
            json={"mode": "due", "as_of_date": "2026-10-14", "windows": [5]},
            headers={"Authorization": "Bearer test-token"})
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_forward_price_provider, None)
    assert response.status_code == 200
    assert response.json()["records_written"] == 0
    assert calls == []
    with Session(engine) as session:
        stored = session.scalar(select(DailyRadarForwardValidationResult).where(
            DailyRadarForwardValidationResult.candidate_id == candidate_id))
        assert stored.status == "validated"
        assert stored.target_date == date(2026, 9, 18)
        assert stored.evaluation_as_of_date == date(2026, 10, 21)
        assert stored.outcome == outcome["outcome"]
    engine.dispose()


def _candidate_snapshot(*, data_dates: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "candidate_id": 1,
        "symbol": "2330.TW",
        "name": "TSMC",
        "record_date": "2026-06-01",
        "primary_bucket": "institutional_accumulation",
        "secondary_buckets": ["price_volume_strengthening"],
        "observation_score": 88,
        "risk_labels": [],
        "matched_rules": [{"rule_id": "institutional_consecutive_flow"}],
        "repeat_status": "new",
        "score_breakdown": {
            "market_context": {"details": {"regime": "constructive"}},
            "relative_strength": {"freshness": "fresh", "relative_value": 0.03},
        },
        "input_snapshot": {
            "ohlcv": {"close": 100},
            "indicators": {"support_level": 96, "ma20": 98},
            "market_context": {"regime": "constructive"},
        },
        "data_dates": data_dates or {"ohlcv": "2026-06-01"},
    }


def _price(row_date: str, open_: float, high: float, low: float, close: float) -> dict[str, Any]:
    return {"date": row_date, "open": open_, "high": high, "low": low, "close": close}


def _add_validation_checkpoint(session: Session, as_of_date: date) -> None:
    """Normal legacy workflow prepares this row before accepting validation."""
    DailyRadarPreparedRun.__table__.create(session.connection(), checkfirst=True)
    session.add(DailyRadarPreparedRun(run_date=as_of_date, market='TW', symbol_count=0,
        selected_symbols=[], universe=[], step_statuses={}))


def _add_run(session: Session, *, run_date: date = date(2026, 6, 1)) -> DailyRadarRun:
    run = DailyRadarRun(
        run_date=run_date,
        market="TW",
        status="completed",
        started_at=datetime.combine(run_date, datetime.min.time(), tzinfo=timezone.utc),
        finished_at=datetime.combine(run_date, datetime.min.time(), tzinfo=timezone.utc),
        universe_count=1,
        prefilter_count=1,
        candidate_count=1,
        errors=[],
        created_at=datetime.combine(run_date, datetime.min.time(), tzinfo=timezone.utc),
    )
    session.add(run)
    session.flush()
    return run


def _add_candidate(
    session: Session,
    run: DailyRadarRun,
    *,
    symbol: str = "2330.TW",
    close: float = 100,
) -> DailyRadarCandidate:
    candidate = DailyRadarCandidate(
        run_id=run.id,
        symbol=symbol,
        name="TSMC",
        primary_bucket="institutional_accumulation",
        secondary_buckets=[],
        observation_score=88,
        bucket_scores={"institutional_accumulation": 88},
        risk_labels=[],
        matched_rules=[{"rule_id": "institutional_consecutive_flow"}],
        explanation="Observation summary.",
        repeat_status="new",
        score_breakdown={"relative_strength": {"freshness": "fresh", "relative_value": 0.03}},
        input_snapshot={
            "ohlcv": {"close": close},
            "indicators": {"support_level": close * 0.96},
            "market_context": {"regime": "constructive"},
        },
        data_dates={"ohlcv": run.run_date.isoformat()},
    )
    session.add(candidate)
    session.flush()
    return candidate


def _add_raw(session: Session, symbol: str, row_date: date, close: float) -> None:
    session.add(
        StockRawData(
            symbol=symbol,
            record_date=row_date,
            technical={
                "ohlcv": {"open": close, "high": close + 2, "low": close - 2, "close": close},
                "data_dates": {"ohlcv": row_date.isoformat()},
            },
            institutional={},
            fundamental={},
            raw_data_is_final=True,
        )
    )


def _next_open_outcome(*, support=98, raw=102, anchor=None, day_two_open=98, day_two_low=95,
                       day_two_cash=1, later_cash=1, entry_source="official_reports"):
    from ai_stock_sentinel.daily_radar.research_validation import evaluate_research_window
    from test_daily_radar_research_validation import price

    candidate = {"candidate_id": 1, "symbol": "2330.TW", "record_date": "2026-06-05",
                 "data_dates": {"ohlcv": "2026-06-05"}, "input_snapshot": {},
                 "validation_projection": {"close": 102, "support_level": support}}
    if anchor is not None:
        candidate["input_snapshot"]["official_signal_anchor"] = {"raw_ohlcv": {"close": anchor}}
    stock = [
        price("2026-06-08", 100, 100, low=97, dividends=2, corporate_action_source=entry_source),
        price("2026-06-09", 99 if day_two_open is None else day_two_open, 99,
              open=day_two_open, low=day_two_low, dividends=day_two_cash),
        price("2026-06-10", 99, 103, low=96, dividends=later_cash),
    ]
    if raw is not None:
        stock.insert(0, price("2026-06-05", raw, raw))
    benchmark = [price(day, 100, 102) for day in ("2026-06-05", "2026-06-08", "2026-06-09", "2026-06-10")]
    row = evaluate_research_window(candidate, price_series=stock, benchmark_prices=benchmark,
        window_days=3, as_of_date=date(2026, 6, 10), benchmark_symbol="TAIEX")
    assert row["status"] == "validated"
    return row["outcome"]


@pytest.mark.parametrize("later_cash", [0, 1, 2.25])
def test_next_open_cash_moves_stop_and_only_dividends_until_exit_are_earned(later_cash):
    data = _next_open_outcome(later_cash=later_cash)
    assert data["forward_return_pct"] == 3 and data["dividends_included"] is False
    assert data["cash_dividend_in_window"] == data["cash_dividends_excluded"] == 1 + later_cash
    assert data["total_return_pct"] == 4 + later_cash
    assert data["total_excess_return_vs_benchmark_pct"] == 2 + later_cash
    assert data["stop_loss_simulation"] == {
        "status": "evaluated", "support_reference": 98, "triggered": True, "exit_date": "2026-06-09",
        "exit_price": 95, "exit_reason": "intraday_stop_hit", "earned_cash_dividend": 1,
        "return_pct": -4, "price_return_pct": -5, "excess_return_vs_benchmark_pct": -6,
        "max_adverse_excursion_pct": -4,
    }


def test_next_open_gap_uses_open_not_later_low_and_held_stop_matches_total():
    gap = _next_open_outcome(day_two_open=93, day_two_low=89)["stop_loss_simulation"]
    assert (gap["exit_reason"], gap["exit_price"], gap["max_adverse_excursion_pct"]) == ("gap_below_stop", 93, -6)
    for inputs in ({"raw": 102.005}, {"raw": None, "anchor": 102}, {"entry_source": "yfinance"}):
        data = _next_open_outcome(**inputs, day_two_low=96)
        held = data["stop_loss_simulation"]
        assert not held["triggered"] and held["exit_reason"] == "held_to_target"
        assert held["return_pct"] == data["total_return_pct"]
        assert held["max_adverse_excursion_pct"] == -3


@pytest.mark.parametrize("low", [92, 95])
def test_next_open_missing_open_at_or_below_adjusted_stop_keeps_only_hold_returns(low):
    data = _next_open_outcome(day_two_open=None, day_two_low=low)
    assert data["forward_return_pct"] == 3 and data["total_return_pct"] == 5
    assert data["stop_loss_simulation"] == {"status": "missing_stop_simulation_bars"}


def test_ex_dividend_stop_at_exact_decimal_open_is_an_open_trigger():
    # 96.1 - 2 - .2 is exactly 93.9 in quote units, just below 93.9 as binary floats.
    stop = _next_open_outcome(support=96.1, day_two_open=93.9, day_two_low=93.9,
                              day_two_cash=.2)["stop_loss_simulation"]
    assert stop["exit_reason"] == "gap_below_stop"
    assert stop["exit_price"] == 93.9 and stop["earned_cash_dividend"] == .2


@pytest.mark.parametrize("inputs,reason", [
    ({"raw": None}, "stop_basis_mismatch"),
    ({"entry_source": "twse_official_rights_window"}, "stop_basis_mismatch"),
    ({"raw": 102.006}, "stop_basis_mismatch"), ({"raw": None, "anchor": 105}, "stop_basis_mismatch"),
    ({"support": None}, "reference_missing"), ({"support": 102}, "reference_missing"),
    ({"support": 2}, "reference_missing"),
])
def test_next_open_bad_support_or_scale_does_not_suppress_total(inputs, reason):
    data = _next_open_outcome(**inputs)
    assert data["total_return_pct"] == 5
    assert data["stop_loss_simulation"] == {"status": reason}


def test_locked_official_entry_cash_shifts_support_without_altering_the_price_lock():
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceEvidence, PRICE_EVIDENCE
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
    from test_daily_radar_research_validation import price

    days = [date(2026, 6, d) for d in (5, 8, 9)]
    candidate = {"candidate_id": 1, "symbol": "2330.TW", "record_date": str(days[0]),
                 "data_dates": {"ohlcv": str(days[0])}, "input_snapshot": {
                     "ohlcv": {"close": 102}, "indicators": {"support_level": 98}}}
    bars = {str(d): price(str(d), 100, 102, low=97) for d in days}
    official = OfficialPriceEvidence(stock=bars, benchmark=bars, events=[
        {"effective_date": str(days[1]), "family": "rights", "notice": "息", "cash_dividend": 2}])
    row = _evaluate_locked_next_open(candidate, days, yahoo=[], benchmark=[], official=official,
        provider=object(), as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=SimpleNamespace(sessions=days))
    assert row["status"] == "validated"
    data = row["outcome"]
    assert data["cash_dividends_excluded"] == data["cash_dividend_in_window"] == 0
    assert data[PRICE_EVIDENCE]["stock"][1]["dividends"] == 0
    assert data["stop_loss_simulation"]["exit_reason"] == "held_to_target"
    assert data["stop_loss_simulation"]["return_pct"] == data["total_return_pct"] == 2


@pytest.mark.parametrize("raw_close,expected", [(100, "evaluated"), (103.5, "stop_basis_mismatch")])
def test_repair_entry_candle_preserves_signal_scale_when_signal_is_omitted(raw_close, expected):
    from copy import deepcopy
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.research_validation import _retain_replay_signal_closes, evaluate_research_window
    from test_daily_radar_research_validation import price

    days = [date(2026, 6, d) for d in (5, 8, 9)]
    candidate = {"candidate_id": 1, "symbol": "2330.TW", "record_date": str(days[0]),
                 "data_dates": {"ohlcv": str(days[0])}, "input_snapshot": {
                     "ohlcv": {"close": 100}, "indicators": {"support_level": 95}}}
    bars = [price(str(day), 100, raw_close if day == days[0] else 101) for day in days]
    tape = SimpleNamespace(fetched={"2330.TW": deepcopy(bars)}, repaired={})
    _retain_replay_signal_closes(tape, [candidate], SimpleNamespace(sessions=days))
    assert tape.fetched["2330.TW"] == bars
    args = dict(benchmark_prices=bars, window_days=2, as_of_date=days[-1], benchmark_symbol="TAIEX",
                trading_calendar=days, validate_signal_session=True)
    original = evaluate_research_window(candidate, price_series=bars, **args)
    replay = evaluate_research_window(candidate, price_series=tape.repaired["2330.TW"][1:], **args)
    assert original["outcome"]["stop_loss_simulation"]["status"] == expected
    assert replay == original
