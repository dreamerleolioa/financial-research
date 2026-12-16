from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import select

from ai_stock_sentinel.calibration import price_provider
from ai_stock_sentinel.daily_radar.research_validation import (
    RESEARCH_VALIDATION_VERSION, evaluate_research_window,
)


def price(day, open_=110, close=115, **extra):
    return {"date": day, "open": open_, "close": close,
            "high": max(open_, close) + 2, "low": min(open_, close) - 5,
            "price_basis": "unadjusted_price", "price_source": "yfinance",
            "corporate_actions_checked": True, "stock_splits": 0, "dividends": 0,
            **extra}


def evaluate(prices=None, benchmark=None, *, as_of=date(2026, 6, 9)):
    return evaluate_research_window(
        {"candidate_id": 1, "symbol": "2330.TW", "record_date": "2026-06-05",
         "data_dates": {"ohlcv": "2026-06-05"},
         "input_snapshot": {"ohlcv": {"close": 50}}},
        price_series=prices if prices is not None else [
            price("2026-06-05", 100, 100), price("2026-06-08"), price("2026-06-09", 115, 121)],
        benchmark_prices=benchmark if benchmark is not None else [
            price("2026-06-05", 1000, 1000), price("2026-06-08", 1100, 1100),
            price("2026-06-09", 1100, 1122)],
        window_days=2, as_of_date=as_of, benchmark_symbol="TAIEX")


def test_next_open_excludes_signal_to_entry_gap_and_aligns_benchmark():
    row = evaluate()
    assert row["validation_version"] == RESEARCH_VALIDATION_VERSION
    assert row["status"] == "validated"
    assert row["target_date"] == "2026-06-09"
    data = row["outcome"]
    assert data["entry_date"] == "2026-06-08"
    assert data["entry_price"] == 110
    assert data["forward_return_pct"] == 10
    assert data["benchmark_return_pct"] == 2
    assert data["excess_return_vs_benchmark_pct"] == 8
    assert data["max_adverse_excursion_pct"] == pytest.approx(-4.5455)
    assert data["cost_scenarios"]["0.5"]["net_return_pct"] == 9.5
    assert data["cost_scenarios"]["1"]["net_excess_return_pct"] == 7
    assert data["dividends_included"] is False


@pytest.mark.parametrize("open_", [None, 0, float("nan")])
def test_real_entry_open_is_required(open_):
    prices = [price("2026-06-05"), price("2026-06-08", open=open_), price("2026-06-09")]
    assert evaluate(prices)["skip_reason"] == "missing_entry_open"


@pytest.mark.parametrize("change,reason", [
    ({"price_basis": "auto_adjust"}, "price_basis_mismatch"),
    ({"price_source": None}, "price_provenance_missing"),
    ({"corporate_actions_checked": False}, "corporate_action_provenance_missing"),
    ({"stock_splits": 2}, "stock_split_in_window"),
    ({"ohlc_conflict_fields": ["low"]}, "conflicting_price_records"),
    ({"low": None}, "invalid_research_ohlc"),
])
def test_new_basis_rejects_ambiguous_or_conflicting_data(change, reason):
    prices = [price("2026-06-05"), price("2026-06-08", **change), price("2026-06-09")]
    assert evaluate(prices)["skip_reason"] == reason


def test_cash_dividend_is_disclosed_but_not_added_to_price_return():
    prices = [price("2026-06-05"), price("2026-06-08", dividends=3), price("2026-06-09", 115, 121)]
    row = evaluate(prices)
    assert row["outcome"]["forward_return_pct"] == 10
    assert row["outcome"]["cash_dividends_excluded"] == 3
    assert row["outcome"]["cash_dividend_in_window"] == 0
    assert row["outcome"]["total_return_pct"] == 10


def test_immaturity_and_missing_prices_are_distinct_and_future_rows_are_ignored():
    row = evaluate(as_of=date(2026, 6, 8))
    assert row["status"] == "pending"
    assert row["skip_reason"] == "window_not_mature"
    row = evaluate([price("2026-06-05"), price("2026-06-09")])
    assert row["skip_reason"] == "missing_future_price"


def test_a_missing_target_does_not_hide_a_known_price_conflict():
    row = evaluate([price("2026-06-08", ohlc_conflict_fields=["open"])])
    assert row["status"] == "skipped"
    assert row["skip_reason"] == "conflicting_price_records"
    assert row["outcome"]["missing_dates"] == ["2026-06-09"]


def test_a_missing_stock_target_does_not_hide_a_benchmark_price_conflict():
    row = evaluate([price("2026-06-08")], benchmark=[price("2026-06-05"),
        price("2026-06-08", ohlc_conflict_fields=["open"]), price("2026-06-09")])
    assert row["skip_reason"] == "conflicting_price_records"


@pytest.mark.parametrize("missing_day", ["2026-06-05", "2026-06-09"])
def test_saved_calendar_preserves_known_stock_conflict_when_benchmark_has_a_gap(missing_day):
    row = evaluate_research_window(
        {"candidate_id": 1, "symbol": "2330.TW", "record_date": "2026-06-05",
         "data_dates": {"ohlcv": "2026-06-05"}},
        price_series=[price("2026-06-08", ohlc_conflict_fields=["open"])],
        benchmark_prices=[price(day) for day in ["2026-06-05", "2026-06-08", "2026-06-09"] if day != missing_day],
        window_days=2, as_of_date=date(2026, 6, 9), benchmark_symbol="TAIEX",
        trading_calendar=[date(2026, 6, 8), date(2026, 6, 9)])
    assert row["skip_reason"] == "conflicting_price_records"
    assert "2026-06-09" in row["outcome"]["missing_dates"]


def test_benchmark_requires_real_open_and_matching_price_basis():
    benchmark = [price("2026-06-05"), price("2026-06-08", open=None), price("2026-06-09")]
    assert evaluate(benchmark=benchmark)["skip_reason"] == "missing_benchmark_entry_open"
    benchmark[1] = price("2026-06-08", price_basis="auto_adjust")
    assert evaluate(benchmark=benchmark)["skip_reason"] == "price_basis_mismatch"


def test_reference_calendar_catches_missing_index_session_instead_of_shifting_target():
    row = evaluate_research_window(
        {"candidate_id": 1, "symbol": "2330.TW", "record_date": "2026-06-05", "data_dates": {"ohlcv": "2026-06-05"}},
        price_series=[price("2026-06-08"), price("2026-06-09"), price("2026-06-10")],
        benchmark_prices=[price("2026-06-05"), price("2026-06-09"), price("2026-06-10")],
        window_days=2, as_of_date=date(2026, 6, 10), benchmark_symbol="TAIEX",
        trading_calendar=[date(2026, 6, 5), date(2026, 6, 8), date(2026, 6, 9), date(2026, 6, 10)])
    assert row["skip_reason"] == "missing_benchmark"


def test_research_provider_explicitly_requests_unadjusted_prices_and_preserves_missing_open(monkeypatch):
    calls = []
    def history(ticker, **kwargs):
        calls.append(kwargs)
        return pd.DataFrame({"Open": [float("nan")], "High": [105], "Low": [95],
                             "Close": [100], "Dividends": [2], "Stock Splits": [0]},
                            index=pd.to_datetime(["2026-06-08"]))
    monkeypatch.setattr(price_provider.yf.Ticker, "history", history)
    rows = price_provider.get_research_price_provider().fetch(
        ["2330.TW"], start_date=date(2026, 6, 5), end_date=date(2026, 6, 9))["2330.TW"]
    assert calls[0]["auto_adjust"] is False
    assert calls[0]["actions"] is True
    assert calls[0]["raise_errors"] is True
    assert rows[0]["open"] is None
    assert rows[0]["price_basis"] == "unadjusted_price"
    assert rows[0]["corporate_actions_checked"] is True
    assert rows[0]["dividends"] == 2


def test_old_incomplete_benchmark_is_missing_data_rather_than_immature():
    row = evaluate(as_of=date(2026, 7, 1), benchmark=[price("2026-06-05"), price("2026-06-08")])
    assert row["status"] == "skipped"
    assert row["skip_reason"] == "missing_benchmark"


def test_radar_request_defaults_cover_medium_term_without_changing_shared_analysis():
    from ai_stock_sentinel.daily_radar.schemas import DailyRadarForwardValidationRunRequest
    from ai_stock_sentinel.calibration.forward_validation import DEFAULT_FORWARD_WINDOWS
    assert DailyRadarForwardValidationRunRequest().windows == [5, 10, 20, 40, 60]
    assert DEFAULT_FORWARD_WINDOWS == (5, 10, 20)


@pytest.mark.parametrize("window", [20, 40, 60])
def test_medium_term_targets_count_trading_sessions_and_wait_for_maturity(window):
    days = [date(2026, 6, 5) + timedelta(days=i) for i in range(110)
            if (date(2026, 6, 5) + timedelta(days=i)).weekday() < 5]
    prices = [price(day.isoformat(), 100, 100 + i / 10) for i, day in enumerate(days)]
    kwargs = dict(candidate={"candidate_id": 1, "symbol": "2330.TW", "record_date": days[0].isoformat(),
                             "data_dates": {"ohlcv": days[0].isoformat()}},
                  price_series=prices, benchmark_prices=prices, window_days=window, benchmark_symbol="TAIEX")
    mature = evaluate_research_window(**kwargs, as_of_date=days[window])
    assert mature["status"] == "validated"
    assert mature["target_date"] == days[window].isoformat()
    pending = evaluate_research_window(**kwargs, as_of_date=days[window - 1])
    assert pending["status"] == "pending"


def test_api_keeps_legacy_results_and_research_retry_is_idempotent(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import maintenance_router
    from ai_stock_sentinel.calibration.price_provider import get_research_price_provider
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult, DailyRadarPreparedRun
    from ai_stock_sentinel.db.session import get_db
    from test_forward_validation_memory import engine_with_tables
    from test_daily_radar_forward_validation import _add_candidate, _add_run

    engine = engine_with_tables()
    with Session(engine) as session:
        session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 9), market='TW',
            selected_symbols=[], universe=[], symbol_count=0, step_statuses={}))
        candidate = _add_candidate(session, _add_run(session, run_date=date(2026, 6, 5)))
        candidate_id = candidate.id
        session.add(DailyRadarForwardValidationResult(
            candidate_id=candidate_id, window_days=2, validation_version=FORWARD_VALIDATION_VERSION,
            status="validated", signal_date=date(2026, 6, 5), target_date=date(2026, 6, 9),
            benchmark_symbol="TAIEX", evaluation_as_of_date=date(2026, 6, 9),
            outcome={"forward_return_pct": 999, "observation_diagnostic": {"status": "confirmed"}}))
        session.commit()
    class Provider:
        calls = []
        diagnostics = ([{"symbol": f"{2400 + i}.TW", "stage": "recovery", "recovered_dates": ["2026-06-09"]}
                        for i in range(70)] +
                       [{"symbol": "1727.TW", "stage": "official_prices", "error_type": "ValueError",
                         "reason": "research_official_price_conflict"},
                        {"symbol": "2890.TW", "stage": "corporate_actions", "error_type": "TimeoutError",
                         "reason": "research_recovery_budget_exhausted"}])
        def fetch(self, symbols, *, start_date, end_date):
            self.calls.append(symbols)
            return {s: [price("2026-06-05", 100, 100), price("2026-06-08"),
                        price("2026-06-09", 115, 121)] for s in symbols}
    provider = Provider()
    app = FastAPI()
    app.include_router(maintenance_router.router)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "research-test")
    app.dependency_overrides[get_db] = lambda: Session(engine)
    from ai_stock_sentinel.daily_radar.trading_calendar import get_trading_calendar_provider
    from tests.radar_calendar_support import calendar as fake_calendar
    app.dependency_overrides[get_trading_calendar_provider] = lambda: type("CalendarProvider",(),{
        "fetch": lambda self, *, start_date, end_date: fake_calendar(start_date,end_date)})()
    app.dependency_overrides[get_research_price_provider] = lambda: provider
    try:
        with TestClient(app) as client:
            args = dict(json={"mode": "due", "windows": [2], "as_of_date": "2026-06-09",
                              "return_basis": "next_open"},
                        headers={"Authorization": "Bearer research-test"})
            response = client.post("/internal/daily-radar/forward-validation/run", **args)
            assert response.status_code == 200, response.text
            assert response.json()["records_written"] == 1
            assert response.json()["report"]["validation_version"] == RESEARCH_VALIDATION_VERSION
            report = response.json()["report"]
            assert report["source_recovery_summary"]["total_count"] == 72
            assert report["source_recovery_summary"]["error_count"] == 2
            assert report["source_recovery_summary"]["truncated"] is True
            assert report["source_recovery_summary"]["error_reasons"] == {
                "research_official_price_conflict": 1, "research_recovery_budget_exhausted": 1}
            assert [row["symbol"] for row in report["source_recovery"][:2]] == ["1727.TW", "2890.TW"]
            calls = list(provider.calls)
            response = client.post("/internal/daily-radar/forward-validation/run", **args)
            assert response.status_code == 200, response.text
            assert response.json()["records_written"] == 0
            assert provider.calls == calls
    finally:
        app.dependency_overrides.clear()
    with Session(engine) as session:
        rows = list(session.scalars(select(DailyRadarForwardValidationResult).order_by(
            DailyRadarForwardValidationResult.validation_version)))
        assert len(rows) == 2
        legacy = next(r for r in rows if r.validation_version == FORWARD_VALIDATION_VERSION)
        assert legacy.outcome["forward_return_pct"] == 999
        saved = next(r for r in rows if r.validation_version == RESEARCH_VALIDATION_VERSION)
        assert saved.outcome["entry_date"] == "2026-06-08"
        assert saved.outcome["cost_scenarios"]["0.5"]["net_return_pct"] == 9.5
    engine.dispose()


def test_research_fetch_is_batched_and_provider_failure_writes_nothing():
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar.schemas import DailyRadarForwardValidationRunRequest
    from ai_stock_sentinel.daily_radar.research_validation import run_research_validation
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
    from test_forward_validation_memory import engine_with_tables
    from test_daily_radar_forward_validation import _add_candidate, _add_run
    engine = engine_with_tables()
    with Session(engine) as session:
        run = _add_run(session, run_date=date(2026, 6, 5))
        run.candidate_count = 35
        for i in range(35):
            _add_candidate(session, run, symbol=f"{2400 + i}.TW")
        session.commit()
        class Provider:
            calls = []
            fail = True
            def fetch(self, symbols, *, start_date, end_date):
                assert len(symbols) <= 32
                self.calls.append(len(symbols))
                if self.fail and len(symbols) == 3:
                    raise RuntimeError("provider_transport_failed")
                return {s: [price("2026-06-05"), price("2026-06-08"), price("2026-06-09")]
                        for s in symbols}
        provider = Provider()
        request = DailyRadarForwardValidationRunRequest(windows=[2], return_basis="next_open")
        with pytest.raises(RuntimeError, match="provider_transport_failed"):
            run_research_validation(session, request, as_of_date=date(2026, 6, 9), price_provider=provider)
        assert session.scalar(select(func.count()).select_from(DailyRadarForwardValidationResult)) == 0
        provider.fail = False
        result = run_research_validation(session, request, as_of_date=date(2026, 6, 9), price_provider=provider)
        assert result["validated_count"] == 35
        assert provider.calls == [1, 32, 3, 1, 32, 3]
    engine.dispose()


def test_retryable_missing_open_recovers_and_split_skip_is_terminal():
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar.schemas import DailyRadarForwardValidationRunRequest
    from ai_stock_sentinel.daily_radar.research_validation import run_research_validation
    from test_forward_validation_memory import engine_with_tables
    from test_daily_radar_forward_validation import _add_candidate, _add_run
    for bad, terminal in (({"open": None}, False), ({"stock_splits": 2}, True)):
        engine = engine_with_tables()
        with Session(engine) as session:
            _add_candidate(session, _add_run(session, run_date=date(2026, 6, 5)))
            session.commit()
            class Provider:
                issue = bad
                calls = 0
                def fetch(self, symbols, *, start_date, end_date):
                    self.calls += 1
                    return {s: [price("2026-06-05"), price("2026-06-08", **(self.issue if s != "TAIEX" else {})),
                                price("2026-06-09")] for s in symbols}
            provider = Provider()
            request = DailyRadarForwardValidationRunRequest(windows=[2], return_basis="next_open")
            result = run_research_validation(session, request, as_of_date=date(2026, 6, 9), price_provider=provider)
            assert result["terminal_skipped_count"] == int(terminal)
            assert result["retryable_skipped_count"] == int(not terminal)
            # The router commits each completed request before another retry.
            session.commit()
            calls = provider.calls
            provider.issue = {}
            result = run_research_validation(session, request, as_of_date=date(2026, 6, 9), price_provider=provider)
            assert result["records_written"] == int(not terminal)
            assert result["validated_count"] == int(not terminal)
            assert (provider.calls == calls) is terminal
            session.commit()
            from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
            saved = session.scalar(select(DailyRadarForwardValidationResult))
            assert saved.status == ("skipped" if terminal else "validated")
        engine.dispose()
