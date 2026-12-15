from dataclasses import asdict
from datetime import date, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.analysis import router
from ai_stock_sentinel.analysis.application.analysis_cache import normalize_raw_technical_for_storage
from ai_stock_sentinel.analysis.application.response_builder import build_response, build_response_from_cache
from ai_stock_sentinel.analysis.schemas import AnalyzeResponse, CachedAnalyzeResponse
from ai_stock_sentinel.data_sources.yfinance_client import YFinanceCrawler
from ai_stock_sentinel.db.models import (
    Base, DailyRadarPreparedRun, DailyRadarRun, RadarInputManifest, RadarRunInput, StockAnalysisCache,
)


def snapshot(n=61):
    dates = pd.bdate_range("2026-01-01", periods=n).strftime("%Y-%m-%d").tolist()
    closes = list(range(100, 100 + n))
    return {
        "recent_closes": closes, "recent_opens": [v - 0.5 for v in closes],
        "recent_highs": [v + 2 for v in closes], "recent_lows": [v - 2 for v in closes],
        "recent_volumes": list(range(1, n + 1)), "current_price": 302,
        **{f"recent_{field}_dates": dates for field in ("open", "close", "high", "low", "volume")},
    }


def test_opens_from_one_history_request_survive_raw_cache():
    ticker = Mock(fast_info=SimpleNamespace(), history_metadata={})
    ticker.history.return_value = pd.DataFrame(
        {"Close": [15, 16], "Open": [14.5, float("nan")]},
        index=pd.date_range("2026-03-02", periods=2),
    )
    with patch("ai_stock_sentinel.data_sources.yfinance_client.yf.Ticker", return_value=ticker):
        raw = asdict(YFinanceCrawler().fetch_basic_snapshot(resolve_name=False))
    ticker.history.assert_called_once()
    stored = normalize_raw_technical_for_storage(raw)
    assert stored["recent_opens"] == [14.5]
    assert stored["recent_open_dates"] == ["2026-03-02"]
    assert all(row["open"] is None for row in build_response({"snapshot": stored}).technical_indicators.recent_ohlcv)


def test_price_geometry_and_ten_bars_use_indicator_close_and_trailing_volumes():
    raw = snapshot()
    response = build_response({"snapshot": raw})
    ind = response.technical_indicators
    assert ind.rsi14 == 100
    assert ind.bias20 == pytest.approx((302 / 150.5 - 1) * 100, abs=.01)
    for period in (5, 10, 20, 60):
        assert getattr(ind, f"return_{period}d_pct") == round((160 / (160 - period) - 1) * 100, 2)
    assert ind.distance_to_prior_low_20d_pct == round((160 / 138 - 1) * 100, 2)
    assert ind.distance_to_prior_low_20d_atr == 5.5
    assert ind.distance_to_prior_high_20d_pct == round((160 / 161 - 1) * 100, 2)
    assert ind.range_position_60d_pct == round((160 - 99) / (162 - 99) * 100, 2)
    assert ind.distance_to_high_60d_pct == round((160 / 162 - 1) * 100, 2)
    assert len(ind.recent_ohlcv) == 10
    for index, bar in enumerate(ind.recent_ohlcv, 51):
        assert bar == {
            "date": raw["recent_close_dates"][index], "open": 99.5 + index, "high": 102 + index,
            "low": 98 + index, "close": 100 + index, "volume": index + 1,
            "change_pct": round((1 / (99 + index)) * 100, 2),
            "volume_ratio_20": pytest.approx((index + 1) / (index - 9.5), abs=.0001),
        }


def test_chart_bars_preserve_dated_candles_and_last_ten_copy_packet():
    raw = snapshot(125)
    result = build_response({"snapshot": raw})
    bars = result.technical_indicators.chart_bars
    assert len(bars) == 120 and len(result.technical_indicators.recent_ohlcv) == 10
    assert [bar["date"] for bar in bars] == raw["recent_close_dates"][-120:]
    assert bars[0] == {"date": raw["recent_close_dates"][5], "open": 104.5, "high": 107,
                       "low": 103, "close": 105, "volume": 6}
    assert bars == router._compute_technical_indicators(raw).chart_bars
    raw["recent_open_dates"] = raw["recent_volume_dates"] = raw["recent_close_dates"][::-1]
    misaligned = build_response({"snapshot": raw}).technical_indicators.chart_bars
    assert all(bar["open"] is None and bar["volume"] is None for bar in misaligned)
    raw["recent_highs"].pop()
    assert not build_response({"snapshot": raw}).technical_indicators.chart_bars


@pytest.mark.parametrize("opening", [None, 157, 163])
def test_chart_preserves_range_and_close_without_an_observed_open(opening):
    raw = snapshot()
    raw["recent_opens"][-1] = opening
    bars = build_response({"snapshot": raw}).technical_indicators.chart_bars
    assert bars[-2]["open"] == 158.5
    assert bars[-1] == {"date": raw["recent_close_dates"][-1], "open": None, "high": 162,
                        "low": 158, "close": 160, "volume": 61}


def test_old_cache_hydrates_same_version_without_changing_scores():
    raw = snapshot()
    del raw["recent_opens"], raw["recent_open_dates"]
    result = build_response({"snapshot": raw})
    prior = result.model_dump(exclude={"technical_indicators", "institutional_flow", "market_context"})
    prior["technical_indicators"] = {"ma5": 17}
    hit = CachedAnalyzeResponse(symbol="2330.TW", is_final=True, signal_confidence=None,
                                action_tag=None, recommended_action=None, final_verdict=None)
    cached = build_response_from_cache(hit, hit.symbol, full_result=prior)
    assert cached.technical_indicators.ma5 == 17
    for field in ("rsi14", "bias20", "return_5d_pct", "return_10d_pct", "return_20d_pct", "return_60d_pct",
                  "distance_to_prior_low_20d_pct", "distance_to_prior_high_20d_pct", "distance_to_prior_low_20d_atr",
                  "range_position_60d_pct", "distance_to_high_60d_pct", "recent_ohlcv", "chart_bars"):
        assert getattr(cached.technical_indicators, field) == getattr(result.technical_indicators, field)
    assert all(bar["open"] is None for bar in cached.technical_indicators.recent_ohlcv)
    assert len(cached.technical_indicators.chart_bars) == 61
    assert all(bar["open"] is None for bar in cached.technical_indicators.chart_bars)
    assert cached.technical_profile["score_summary"] == prior["technical_profile"]["score_summary"]
    assert cached.institutional_flow is None


def test_flat_short_invalid_or_misaligned_data_remains_nullable():
    raw = snapshot()
    for field in ("recent_closes", "recent_highs", "recent_lows"):
        raw[field] = [100] * 61
    raw["recent_volume_dates"] = raw["recent_open_dates"] = raw["recent_close_dates"][::-1]
    ind = build_response({"snapshot": raw}).technical_indicators
    assert ind.atr == 0 and ind.range_position_60d_pct is None and ind.distance_to_prior_low_20d_atr is None
    assert all(bar["open"] is None and bar["volume"] is None for bar in ind.recent_ohlcv)
    raw = snapshot(6)
    raw["recent_closes"][0] = 0
    raw["recent_volumes"][-1] = -1
    raw["recent_opens"][-1] = float("inf")
    raw["recent_high_dates"] = []
    ind = build_response({"snapshot": raw}).technical_indicators
    assert ind.return_5d_pct is None and ind.return_10d_pct is None
    assert ind.recent_ohlcv[0]["change_pct"] is None
    last = ind.recent_ohlcv[-1]
    assert all(last[k] is None for k in ("volume", "volume_ratio_20", "open", "high", "low"))
    json.dumps(ind.recent_ohlcv, allow_nan=False)
    bars = build_response({"snapshot": {"recent_closes": [1]}}).technical_indicators.recent_ohlcv
    assert bars[0]["date"] is None


def test_institutional_summary_has_source_units_and_preserves_missing_values():
    flow = {"foreign_net_cumulative": 12.5, "dealer_net_cumulative": 0, "source_provider": "FinMind",
            "period_days": 10, "flow_label": "neutral", "consecutive_sell_days": 0, "margin_delta": -2,
            "warnings": ["private detail"]}
    public = build_response({"snapshot": {}, "institutional_flow": flow}).institutional_flow
    assert public["unit"] == "lots" and public["provider"] == "FinMind" and public["period_days"] == 10
    assert public["foreign_net"] == 12.5 and public["dealer_net"] == 0 and public["trust_net"] is None
    assert public["margin_delta"] == -2 and public["consecutive_sell_days"] == 0
    assert public["data_date"] is None and public["flow_label"] == "neutral"
    assert public["foreign_net_1d"] is None and public["foreign_net_5d"] is None and "warnings" not in public
    for flow in ({}, {"error": "provider_failure", "error_message": "private detail"}):
        assert build_response({"snapshot": {}, "institutional_flow": flow}).institutional_flow is None


def test_dated_daily_flows_use_latest_five_complete_observations_per_actor():
    dates = snapshot(6)["recent_close_dates"]
    values = [-20, -1, 3, 0, 1, 2]
    rows = [{"date": day, "foreign_net": v, "trust_net": None if i == 4 else -1}
            for i, (day, v) in enumerate(zip(dates, values))]
    flow = {"unit": "shares", "daily_flows": rows[::-1], "trust_net_1d": 0}
    public = build_response({"snapshot": {}, "institutional_flow": flow}).institutional_flow
    assert public["unit"] == "shares" and public["data_date"] == dates[-1]
    assert public["foreign_net_1d"] == 2 and public["foreign_net_5d"] == 5
    assert public["foreign_consecutive_buy_days"] == 2
    assert public["trust_net_1d"] == 0 and public["trust_net_5d"] is None


@compiles(JSONB, "sqlite")
def _sqlite_json(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def market_db():
    engine = create_engine("sqlite://")
    models = (DailyRadarRun, RadarInputManifest, RadarRunInput, DailyRadarPreparedRun)
    Base.metadata.create_all(engine, tables=[m.__table__ for m in models])
    with Session(engine) as db:
        yield db


def test_market_context_reads_frozen_run_before_prepared_and_uses_latest_common_window(market_db):
    db = market_db
    raw = snapshot(26)
    dates = raw["recent_close_dates"]
    bench = [{"date": d, "close": 200} for i, d in enumerate(dates[:-1]) if i != 10]
    bench[-1]["close"] = 220
    market = {"index_symbol": "TAIEX", "data_date": dates[-2], "freshness": "fresh", "regime": "mixed",
              "close": 220, "previous_close": 200, "ma20": 202, "ma60": 205, "above_ma20": True,
              "above_ma60": True, "volatility_state": "normal", "market_risk_flags": [],
              "index_breadth_divergence": True}
    context = {"market": market, "benchmark": {"price_history": bench[::-1]}}
    day = date.fromisoformat(dates[-1])
    run = DailyRadarRun(run_date=day, market="TW", status="completed")
    manifest = RadarInputManifest(run_date=day, market="TW", fingerprint="1"*64,
                                 payload={"inputs": {"market_context": context}})
    db.add_all([run, manifest])
    db.flush()
    db.add(RadarRunInput(run_id=run.id, manifest_id=manifest.id, output_count=0))
    prepared = DailyRadarPreparedRun(run_date=day + timedelta(days=1), market="TW", selected_symbols=[],
                                     universe=[], market_context={"market": {"index_symbol": "prepared"}})
    db.add(prepared)
    db.commit()
    queries = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cursor, sql, *args: queries.append(sql))
    response = router._with_market_context(AnalyzeResponse(snapshot=raw), db, symbol="2330.TW")
    ctx = response.market_context
    assert all(ctx[k] == v for k, v in market.items())
    assert ctx["daily_change_pct"] == 10 and ctx["benchmark_return_20d_pct"] == 10
    assert ctx["aligned_window_start"] == dates[3] and ctx["aligned_window_end"] == dates[24]
    assert ctx["stock_return_20d_pct"] == round((124/103 - 1) * 100, 2)
    assert ctx["relative_strength_20d_pct"] == round((124/103 - 1) * 100 - 10, 2)
    assert ctx["relative_strength_missing_reason"] is None
    assert any(q.lstrip().startswith("SELECT ") for q in queries)
    assert all(q.lstrip().startswith(("SELECT ", "SAVEPOINT ", "RELEASE SAVEPOINT ")) for q in queries)


def test_optional_context_sql_failures_rollback_before_next_read_and_cache_write(market_db, monkeypatch):
    db = market_db
    StockAnalysisCache.__table__.create(db.get_bind())
    db.connection().connection.driver_connection.create_function("NOW", 0, lambda: "2026-05-05 15:00:00")
    monkeypatch.setattr(router, "attach_local_signals", lambda *args, **kwargs: None)
    aborted = False
    rolled_back = []
    blocked = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def simulate_postgres(conn, cursor, sql, *args):
        nonlocal aborted
        if sql.startswith("ROLLBACK TO SAVEPOINT") and aborted:
            rolled_back.append(sql)
            aborted = False
        elif aborted:
            blocked.append(sql)
            raise RuntimeError("current transaction is aborted")
        elif sql.startswith("SELECT") and ("shared_background_contexts" in sql or "daily_radar_runs" in sql):
            aborted = True
            raise RuntimeError("statement timeout")

    symbol = "2330.TW"
    response = router._with_analyze_response_contexts(
        AnalyzeResponse(snapshot={"symbol": symbol}), db, user_id=1, symbol=symbol,
    )
    assert response.shared_context["contexts"][0]["missing_reason"] == "context_cache_read_failed"
    assert response.phase1_observation["missing_reason"] == "phase1_snapshot_read_failed"
    assert response.chip_stability_context is response.market_context is None
    assert not blocked and not aborted
    assert len(rolled_back) == 4  # shared, chip, phase1, market
    assert db.scalar(text("SELECT 1")) == 1
    router.upsert_analysis_cache(db, {"symbol": symbol, "signal_confidence": 65, "is_final": True})
    assert db.scalar(text("SELECT signal_confidence FROM stock_analysis_cache WHERE symbol = :symbol"),
                     {"symbol": symbol}) == 65


def test_prepared_fallback_gaps_and_db_failure(market_db, caplog):
    db = market_db
    raw = snapshot(3)
    response = AnalyzeResponse(snapshot=raw)
    assert router._with_market_context(response, db, symbol="2330.TW").market_context is None
    prepared = DailyRadarPreparedRun(run_date=date.today(), market="TW", selected_symbols=[], universe=[],
                                     market_context={"market": {"previous_close": 0, "close": 123}})
    db.add(prepared)
    db.commit()
    ctx = router._with_market_context(response, db, symbol="2330.TW").market_context
    assert ctx["daily_change_pct"] is None and ctx["relative_strength_missing_reason"] == "benchmark_history_missing"
    prepared.market_context = {**prepared.market_context, "benchmark": {
        "price_history": [{"date": d, "close": 100} for d in raw["recent_close_dates"]]}}
    db.commit()
    ctx = router._with_market_context(response, db, symbol="2330.TW").market_context
    assert ctx["relative_strength_20d_pct"] is None
    assert ctx["relative_strength_missing_reason"] == "insufficient_aligned_dates"
    assert router._with_market_context(response, None, symbol="2330.TW").market_context is None
    assert response.snapshot == raw and "market_context" in caplog.text


@pytest.mark.parametrize("provider", ["TwseOpenApi", "Tpex"])
def test_single_day_provider_keeps_raw_quantity_and_unknown_unit(provider):
    flow = {"source_provider": provider, "foreign_net_cumulative": -1200, "period_days": 1}
    public = build_response({"snapshot": {}, "institutional_flow": flow}).institutional_flow
    assert public["unit"] is None and public["data_date"] is None
    assert public["foreign_net"] == public["foreign_net_1d"] == -1200
    assert public["foreign_net_5d"] is None


@pytest.mark.parametrize("invalid", [0, -5, float("nan")])
def test_volume_ratio_requires_all_twenty_prior_volumes_and_positive_mean(invalid):
    raw = snapshot(21)
    raw["recent_volumes"] = [0 if invalid == 0 else 1] * 20 + [20]
    raw["recent_volumes"][0] = invalid
    bars = build_response({"snapshot": raw}).technical_indicators.recent_ohlcv
    assert bars[-1]["volume"] == 20 and bars[-1]["volume_ratio_20"] is None


def test_latest_tw_prepared_row_and_invalid_aligned_start(market_db):
    raw = snapshot(21)
    history = [{"date": d, "close": 200} for d in raw["recent_close_dates"]]
    history[0]["close"] = 0
    for offset, market, marker in [(0, "TW", "old"), (1, "TW", "latest"), (2, "TW", None), (3, "US", "other")]:
        market_db.add(DailyRadarPreparedRun(
            run_date=date(2026, 3, 1) + timedelta(days=offset), market=market, selected_symbols=[], universe=[],
            market_context={"market": {"index_symbol": marker}, "benchmark": {"price_history": history}} if marker else None,
        ))
    market_db.commit()
    ctx = router._with_market_context(AnalyzeResponse(snapshot=raw), market_db, symbol="2330.TW").market_context
    assert ctx["index_symbol"] == "latest"
    assert ctx["stock_return_20d_pct"] is None and ctx["relative_strength_20d_pct"] is None
    assert ctx["relative_strength_missing_reason"] == "invalid_window_prices"


@pytest.mark.parametrize(("series", "invalid"), [("benchmark", None), ("benchmark", 0), ("stock", 0)])
def test_invalid_price_on_latest_common_date_does_not_shift_the_window(market_db, series, invalid):
    raw = snapshot(22)
    history = [{"date": d, "close": 200} for d in raw["recent_close_dates"]]
    if series == "stock":
        raw["recent_closes"][-1] = invalid
    else:
        history[-1]["close"] = invalid
    market_db.add(DailyRadarPreparedRun(
        run_date=date(2026, 3, 1), market="TW", selected_symbols=[], universe=[],
        market_context={"market": {"index_symbol": "TAIEX"}, "benchmark": {"price_history": history}},
    ))
    market_db.commit()
    ctx = router._with_market_context(AnalyzeResponse(snapshot=raw), market_db, symbol="2330.TW").market_context
    assert ctx["relative_strength_20d_pct"] is None
    assert ctx["relative_strength_missing_reason"] == "invalid_window_prices"


def test_close_only_snapshot_keeps_legacy_extrema_without_hilo_geometry():
    raw = {"recent_closes": list(range(100, 161))}
    ind = build_response({"snapshot": raw}).technical_indicators
    assert ind.input_context["hlc_status"] == "unavailable"
    assert (ind.high_60d, ind.low_60d) == (160, 101)
    for key in ("distance_to_prior_low_20d_pct", "distance_to_prior_low_20d_atr",
                "distance_to_prior_high_20d_pct", "range_position_60d_pct", "distance_to_high_60d_pct"):
        assert getattr(ind, key) is None


def test_multi_period_returns_require_positive_last_close():
    raw = snapshot()
    raw["recent_closes"][-1] = 0
    ind = build_response({"snapshot": raw}).technical_indicators
    for period in (5, 10, 20, 60):
        assert getattr(ind, f"return_{period}d_pct") is None


@pytest.mark.parametrize("path", ["manifest", "prepared"])
def test_market_context_omits_entire_invalidated_market_day(market_db, path):
    for day in (date(2026, 5, 4), date(2026, 5, 5)):
        context = {"market": {"data_date": day.isoformat()}}
        if path == "prepared":
            market_db.add(DailyRadarPreparedRun(run_date=day, market="TW", selected_symbols=[],
                                               universe=[], market_context=context))
        else:
            run = DailyRadarRun(run_date=day, market="TW", status="completed")
            manifest = RadarInputManifest(run_date=day, market="TW", fingerprint=str(day.day)*64,
                                         payload={"inputs": {"market_context": context}})
            market_db.add_all([run, manifest])
            market_db.flush()
            market_db.add(RadarRunInput(run_id=run.id, manifest_id=manifest.id, output_count=0))
    market_db.add(DailyRadarRun(run_date=date(2026, 5, 5), market="TW", status="invalidated"))
    market_db.commit()
    ctx = router._with_market_context(AnalyzeResponse(snapshot={}), market_db, symbol="2330.TW").market_context
    assert ctx["data_date"] == "2026-05-04"


@pytest.mark.parametrize("dealer_case", ["complete", "absent", "missing_sell"])
def test_finmind_daily_rows_reach_public_flow_without_refetch(dealer_case):
    from ai_stock_sentinel.data_sources.institutional_flow.finmind_provider import FinMindProvider
    from ai_stock_sentinel.data_sources.institutional_flow.router import InstitutionalFlowRouter
    from ai_stock_sentinel.data_sources.institutional_flow.tools import fetch_institutional_flow

    dates = snapshot(10)["recent_close_dates"]
    rows = []
    for i, day in enumerate(dates, 1):
        rows.append({"date": day, "name": "Foreign_Investor", "buy": 1000 * i, "sell": 0})
        rows.append({"date": day, "name": "Investment_Trust", "buy": 1000, "sell": 1000})
        if not (dealer_case == "absent" and i == 10):
            for name in ("Dealer_self", "Dealer_Hedging"):
                sell = None if dealer_case == "missing_sell" and i == 10 and name == "Dealer_self" else 500
                rows.append({"date": day, "name": name, "buy": 0, "sell": sell})
    client = Mock()
    dataset = "TaiwanStockInstitutionalInvestorsBuySell"
    client.fetch_data.side_effect = lambda **kw: rows[::-1] if kw["dataset"] == dataset else []
    provider = FinMindProvider(client=client, holding_shares_per_enabled=False)
    flow = fetch_institutional_flow("2330.TW", router=InstitutionalFlowRouter([provider]))
    assert [c.kwargs["dataset"] for c in client.fetch_data.call_args_list].count(dataset) == 1
    assert [r["date"] for r in flow["daily_flows"]] == dates
    public = build_response({"snapshot": {}, "institutional_flow": flow}).institutional_flow
    assert flow["data_date"] == public["data_date"] == dates[-1]
    assert public["unit"] == "lots" and public["foreign_net"] == 55
    expected = {"foreign": (10, 40), "trust": (0, 0),
                "dealer": (None, None) if dealer_case != "complete" else (-1, -5),
                "three_party": (None, None) if dealer_case != "complete" else (9, 35)}
    for actor, pair in expected.items():
        assert (public[f"{actor}_net_1d"], public[f"{actor}_net_5d"]) == pair
    assert public["foreign_consecutive_buy_days"] == 10 and public["trust_consecutive_buy_days"] == 0
    if dealer_case == "complete":
        assert public["consecutive_buy_days"] == 9 and public["consecutive_sell_days"] == 0
