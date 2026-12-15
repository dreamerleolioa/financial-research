from __future__ import annotations

import json
import socket
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar import background_context
from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_fixture_records
from ai_stock_sentinel.daily_radar.local_selection_signals import build_local_selection_signals
from ai_stock_sentinel.daily_radar.prefilter import prefilter_record
from ai_stock_sentinel.daily_radar.tdcc_background_context import TdccWeeklyMajorHoldersProvider
from ai_stock_sentinel.db.models import (
    ActiveEtfFund,
    ActiveEtfHolding,
    ActiveEtfHoldingSnapshot,
    CompanyFundamentalPeriod,
    Phase1AvwapSnapshot,
    SharedBackgroundContext,
    StockRawData,
    TaiwanDailyBar,
)
from ai_stock_sentinel.db.session import Base


RUN = date(2026, 12, 14)
LAST_VISIBLE = datetime(2026, 12, 14, 15, 59, tzinfo=UTC)
FUTURE = LAST_VISIBLE + timedelta(minutes=1)  # Taipei midnight
LOCAL_SELECTION_MODELS = (
    ActiveEtfFund, ActiveEtfHolding, ActiveEtfHoldingSnapshot, CompanyFundamentalPeriod,
    Phase1AvwapSnapshot, SharedBackgroundContext, StockRawData, TaiwanDailyBar,
)


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def db(monkeypatch):
    def reject_network(*args, **kwargs):
        pytest.fail("Local Radar projections must not use the network")

    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(socket.socket, "connect", reject_network)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[model.__table__ for model in LOCAL_SELECTION_MODELS])
    with Session(engine) as session:
        yield session
    engine.dispose()


def _signals(db, *symbols, **kwargs):
    db.flush()
    result = build_local_selection_signals(db, symbols=symbols, run_date=RUN, **kwargs)
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    return result


def _bar(symbol, day, close=100, amount=30_000_000, final=True):
    return TaiwanDailyBar(
        symbol=symbol, market=symbol.split(".")[1], trade_date=day, open=close, high=close,
        low=close, close=close, volume=300_000, amount=amount, dataset="taiwan_market_daily_ohlcv",
        adjustment_mode="unadjusted", is_final=final, source_dataset="daily", source_provider="official",
    )


def _period(symbol, index, eps=None, *, cumulative=None, observed=LAST_VISIBLE):
    # Index 0 is 2025 Q1. Index 6 is the latest completed quarter at RUN.
    year, quarter = 2025 + index // 4, 1 + index % 4
    month = quarter * 3
    return CompanyFundamentalPeriod(
        symbol=symbol, market="TW", fiscal_year=year, fiscal_quarter=quarter,
        period_end=date(year, month, monthrange(year, month)[1]), industry_schema="general",
        quarter_eps=eps, cumulative_eps=cumulative, availability_quality="observed",
        first_observed_at=observed, last_observed_at=observed, source_provider="official",
        source_dataset="eps", payload_hash=str(observed), raw_payload={},
    )


def test_loss_screen_uses_contiguous_visible_eps_and_respects_quarterly_recovery(db):
    for symbol, eps in {"1101.TW": [-1, -1, 0, 0], "1102.TW": [-3, -2, -1, 1]}.items():
        db.add_all(_period(symbol, i, value) for i, value in enumerate(eps, start=3))
    db.add_all([
        _period("1103.TW", 6, cumulative=2),
        _period("1103.TW", 6, cumulative=-9, observed=FUTURE),
        _period("1104.TW", 6, cumulative=-1),
        _period("1105.TW", 6, cumulative=-1, observed=FUTURE),
        _period("1106.TW", 5, cumulative=-3), _period("1106.TW", 6, cumulative=-1),
    ])
    db.add_all(_period("1107.TW", i, -1) for i in (2, 3, 5, 6))
    data = _signals(db, *(f"{n}.TW" for n in range(1101, 1108)))
    loss, recovery, new, negative, unseen, improving, gap = [
        data[f"{n}.TW"]["fundamental"] for n in range(1101, 1108)
    ]
    assert loss["is_loss_making"] is True and loss["loss_reason"] == "non_positive_ttm_eps"
    assert loss["ttm_eps"] == -2 and loss["history_status"] == "complete"
    assert recovery["ttm_eps"] == -5 and recovery["is_loss_making"] is False
    assert new["status"] == "pending_history" and new["history_status"] == "pending"
    assert (new["latest_fiscal_year"], new["latest_fiscal_quarter"]) == (2026, 3)
    assert new["latest_cumulative_eps"] == 2 and new["latest_quarter_eps"] is None
    assert new["is_loss_making"] is False and new["loss_reason"] is None
    assert negative["is_loss_making"] is True and negative["loss_reason"]
    assert unseen["status"] == unseen["history_status"] == "unavailable"
    assert unseen["is_loss_making"] is False and unseen["latest_cumulative_eps"] is None
    assert improving["latest_quarter_eps"] == 2 and improving["is_loss_making"] is False
    assert gap["ttm_eps"] is None and gap["history_status"] == "pending"


@pytest.mark.parametrize(("periods", "quarter", "ttm", "loss_reason"), [
    ([(1, 1, None), (2, 1, None), (3, 1, None), (4, None, -1)], -1, 2, "negative_cumulative_eps"),
    ([(4, None, -3), (5, None, -1)], 2, None, None),
    ([(6, None, 2)], None, None, None),
], ids=["positive-ttm-current-loss", "quarterly-recovery", "new-positive-cumulative"])
def test_official_cumulative_eps_screen_reaches_prefilter(db, periods, quarter, ttm, loss_reason):
    symbol = "2330.TW"
    db.add_all(_period(symbol, i, eps, cumulative=cumulative) for i, eps, cumulative in periods)
    signals = _signals(db, symbol)[symbol]
    fundamental = signals["fundamental"]
    assert fundamental["latest_cumulative_eps"] == periods[-1][2]
    assert fundamental["latest_quarter_eps"] == quarter
    assert fundamental["ttm_eps"] == ttm
    assert fundamental["history_status"] == ("complete" if ttm is not None else "pending")
    assert fundamental["is_loss_making"] is (loss_reason is not None)
    assert fundamental["loss_reason"] == loss_reason

    records = load_daily_radar_fixture_records(Path(__file__).parent / "fixtures" / "daily_radar")
    record = next(row for row in records if row["symbol"] == symbol)
    result = prefilter_record(record | {"selection_signals": signals})
    assert result["prefilter_status"] == ("rejected" if loss_reason else "accepted")
    assert [reason["code"] for reason in result["prefilter_reasons"]] == (["fundamental_loss"] if loss_reason else [])


def test_exact_break_even_does_not_create_a_positive_pe_or_hide_a_loss(db):
    db.add_all(_period("2330.TW", i, Decimal(value))
               for i, value in enumerate(("0.10", "0.20", "0", "-0.30"), start=3))
    result = _signals(db, "2330.TW", close_by_symbol={"2330.TW": 100})["2330.TW"]
    f = result["fundamental"]
    assert f["ttm_eps"] == 0 and f["is_loss_making"] is True
    assert f["pe_current"] is None and f["pe_band"] == "unknown"
    assert result["active_etf"]["freshness"] == "missing"


@pytest.mark.parametrize(("schema", "income", "revenue", "status", "amount", "margin", "reliance"), [
    ("ci", "-1,200", "12,000", "applicable", -1200, -10, True),
    ("mim", "0", "0", "applicable", 0, None, True),
    ("ci", "25", "100", "applicable", 25, 25, False),
    ("ci", "15", "--", "applicable", 15, None, False),
    *[("ci", token, "100", "unavailable", None, None, False) for token in (None, "--", "NaN", "-Infinity")],
    *[(s, "-10", "100", "not_applicable", None, None, False) for s in ("fh", "basi", "ins", "bd")],
    *[(s, "-10", "100", "unavailable", None, None, False) for s in ("mops_historical", "finmind_bootstrap")],
    ("mops_historical_eps", "-10", "100", "unavailable", None, None, False),
])
def test_operating_profit_quality_uses_only_visible_applicable_statement(
    db, schema, income, revenue, status, amount, margin, reliance,
):
    period = _period("2330.TW", 6, cumulative=2)
    historical = schema in {"mops_historical", "finmind_bootstrap"}
    period.source_provider = schema if historical else "official_openapi"
    period.industry_schema = "ci" if historical else schema
    period.raw_payload = {"營業收入": revenue}
    if income is not None:
        period.raw_payload["營業利益（損失）"] = income
    future = _period("2330.TW", 6, cumulative=3, observed=FUTURE)
    future.industry_schema = "ci"
    future.raw_payload = {"營業利益（損失）": "999"}
    db.add_all([period, future])
    f = _signals(db, "2330.TW")["2330.TW"]["fundamental"]
    assert f["operating_profit_applicability"] == status
    assert (f["operating_income"], f["operating_margin_pct"]) == (amount, margin)
    assert f["non_operating_earnings_reliance"] is reliance


@pytest.mark.parametrize(("earnings", "expected"), [([1], True), ([-1], False), ([1, 1, 1, -1], True)])
def test_core_loss_requires_positive_quarter_cumulative_or_ttm_eps(db, earnings, expected):
    periods = [_period("2330.TW", i, eps) for i, eps in enumerate(earnings, start=7 - len(earnings))]
    periods[-1].industry_schema = "ci"
    periods[-1].raw_payload = {"營業利益（損失）": "-1"}
    db.add_all(periods)
    f = _signals(db, "2330.TW")["2330.TW"]["fundamental"]
    assert f["non_operating_earnings_reliance"] is expected


def test_year_over_year_growth_does_not_require_a_new_high_or_a_current_price(db):
    db.add_all(_period("2330.TW", i, value) for i, value in enumerate((1, 4, 3, 2, 2), start=2))
    data = _signals(db, "2330.TW", close_by_symbol={"2330.TW": float("inf")})
    f = data["2330.TW"]["fundamental"]
    assert f["ttm_eps"] == 11 and f["eps_4q_high"] is False and f["eps_growth_signal"] is True
    assert f["pe_current"] is None and f["pe_band"] == "unknown"


@pytest.mark.parametrize(("close", "band", "percentile"), [(20, "cheap", 0), (52, "fair", 50), (100, "expensive", 100)])
def test_pe_uses_distinct_local_quarter_end_prices_and_rolling_eps(db, close, band, percentile):
    for symbol in ("2330.TW", "2317.TW"):
        for i, value in enumerate((1, 1, 1, 1, 1, 1, 2)):
            period = _period(symbol, i, value)
            db.add(period)
            if i >= 3:
                # Historic PEs are 8, 10, 12, 14. A non-final quarter must not reuse Q2's price.
                db.add(_bar(symbol, period.period_end - timedelta(days=2), (32, 40, 48, 70)[i-3],
                            final=i != 6 or symbol == "2330.TW"))
                db.add(_bar(symbol, period.period_end + timedelta(days=1), 999))
    result = _signals(db, " 2330.tw ", "2330.TW", "2317.TW",
                      close_by_symbol={"2330.tw": close, "2317.TW": 100})
    assert set(result) == {"2330.TW", "2317.TW"}
    f = result["2330.TW"]["fundamental"]
    assert f["status"] == "available" and f["ttm_eps"] == 5
    assert f["eps_4q_high"] is True and f["eps_growth_signal"] is True
    assert (f["pe_current"], f["pe_band"], f["pe_percentile"]) == (close / 5, band, percentile)
    partial = result["2317.TW"]["fundamental"]
    assert partial["pe_current"] == 20 and partial["pe_band"] == "unknown"
    assert partial["pe_percentile"] is None


def test_only_official_final_bars_contribute_to_returns_and_quarter_end_pe(db):
    symbol = "2330.TW"
    for i in range(7):
        period = _period(symbol, i, 1)
        db.add(period)
        if i >= 3:
            db.add(_bar(symbol, period.period_end, 40 + (i - 3) * 4))
    db.add_all(_bar(symbol, RUN - timedelta(days=20-i), 100 + i) for i in range(21))
    for day in (period.period_end, RUN):
        other = _bar(symbol, day, 999)
        other.dataset = "other_dataset"
        db.add(other)
    signals = _signals(db, symbol, close_by_symbol={symbol: 120})[symbol]
    assert signals["peer_strength"]["return_20d"] == pytest.approx(.2)
    assert signals["fundamental"]["pe_band"] == "expensive"
    assert signals["fundamental"]["pe_percentile"] == 100


def _snapshot(fund, day, holdings, *, fetched=LAST_VISIBLE, provider="moneydj"):
    return ActiveEtfHoldingSnapshot(
        fund=fund, data_date=day, source_provider=provider, source_url="fixture", fetched_at=fetched,
        payload_hash="hash", parser_version="test", holding_count=len(holdings),
        holdings=[ActiveEtfHolding(symbol=symbol, name=symbol, shares=shares, weight_pct=Decimal("1"), position_order=i)
                  for i, (symbol, shares) in enumerate(holdings.items())],
    )


def test_etf_compares_adjacent_visible_dates_per_fund_and_ignores_scale(db):
    def pair(code, old, new, *, days=1, enabled=True):
        fund = ActiveEtfFund(fund_code=code, name=code, source_provider="moneydj",
                             source_url="fixture", enabled=enabled)
        db.add_all([_snapshot(fund, RUN - timedelta(days=21), old),
                    _snapshot(fund, RUN - timedelta(days=days), new)])
        return fund

    fund = pair("00980A", {"2303": 100}, {"2330": 100, "6488": 50})
    db.add_all([_snapshot(fund, RUN, {"2303": 200}, fetched=FUTURE),
                _snapshot(fund, RUN + timedelta(days=1), {"2303": 300})])
    pair("00981A", {"2330": 10, "6488": 50}, {"2330": 50, "6488": 20}, days=10)
    scale = {str(i): 100 for i in range(2330, 2335)}
    pair("00982A", scale, {key: 200 for key in scale})
    pair("00983A", {"2330": 10}, {}, enabled=False)
    pair("00984A", {"2330": 10}, {}, days=15)
    other = pair("00985A", {"2330": 10}, {"2330": 10})
    db.add(_snapshot(other, RUN, {}, provider="other"))
    pair("00986A", {"2454": 10}, {"2454": 15}, days=0)
    result = _signals(db, "2330.TW", "6488.two", "2303.TW", "2331.TW")
    buy = result["2330.TW"]["active_etf"]
    assert buy["freshness"] == "fresh" and buy["as_of_date"] == (RUN - timedelta(days=1)).isoformat()
    assert (buy["added_fund_count"], buy["increased_fund_count"], buy["active_buy_fund_count"]) == (1, 1, 2)
    assert buy["direction"] == "increase" and buy["active_sell_fund_count"] == 0
    assert buy["scale_filtered_count"] == 1
    sell = result["2303.TW"]["active_etf"]
    assert sell["removed_fund_count"] == sell["active_sell_fund_count"] == 1
    assert sell["direction"] == "decrease"
    mixed = result["6488.TWO"]["active_etf"]
    assert mixed["direction"] == "mixed" and mixed["decreased_fund_count"] == 1
    assert result["2331.TW"]["active_etf"]["direction"] == "none"


@pytest.mark.parametrize(("age", "buy_count"), [(10, 2), (11, 1), (14, 1)])
def test_etf_consensus_limits_only_the_latest_visible_snapshot_to_ten_calendar_days(db, age, buy_count):
    for code, days in (("00980A", 0), ("00981A", age)):
        fund = ActiveEtfFund(fund_code=code, name=code, source_provider="moneydj", source_url="fixture")
        db.add_all([_snapshot(fund, RUN - timedelta(days=21), {"2303": 10}),
                    _snapshot(fund, RUN - timedelta(days=days), {"2330": 10})])
    signals = _signals(db, "2330.TW", "2303.TW")
    assert signals["2330.TW"]["active_etf"]["active_buy_fund_count"] == buy_count
    assert signals["2303.TW"]["active_etf"]["active_sell_fund_count"] == buy_count


def _context(symbol, days, payload, *, kind="weekly_major_holders", freshness="fresh", key=""):
    return SharedBackgroundContext(
        symbol=symbol, context_type=kind, applicable_consumers=["daily_radar"],
        as_of_date=RUN - timedelta(days=days), freshness=freshness, payload=payload,
        source={}, replay_key=f"{days}/{key}",
    )


def _revenue(symbol, days=0, *, key="", freshness="fresh", **changes):
    payload = {
        "data_dates": [(RUN - timedelta(days=days)).isoformat()],
        "revenue_ym": "2026-11", "industry_name": "半導體業",
        "mom_pct": 1, "yoy_pct": 15, "cumulative_yoy_pct": 12,
    } | changes
    return _context(symbol, days, payload, kind="monthly_revenue", freshness=freshness, key=key)


def test_revenue_uses_latest_visible_month_then_revision_with_valid_source_dates(db):
    db.add_all([
        _revenue("2330.TW", 0, revenue_ym="2026-10", yoy_pct=99),
        _revenue("2330.TW", 2, yoy_pct=-90),
        _revenue("2330.TW", 1, yoy_pct=-40),
        _revenue("2330.TW", 1, key="revision"),
        _revenue("2330.TW", -1, yoy_pct=-50, data_dates=[RUN.isoformat()]),
        _revenue("2330.TW", key="future", data_dates=[RUN.isoformat(), "2026-12-15"]),
        _revenue("2330.TW", key="malformed", data_dates=["invalid"]),
        _revenue("2330.TW", key="future-period", revenue_ym="2026-12"),
        _revenue("2330.TW", key="stale", freshness="stale", yoy_pct=-99),
        _revenue("2317.TW", -1),
    ])
    data = _signals(db, "2330.TW", "2317.TW")
    f = data["2330.TW"]["fundamental"]
    assert (f["revenue_status"], f["revenue_as_of_date"], f["revenue_ym"]) == ("available", "2026-12-13", "2026-11")
    assert (f["revenue_mom_pct"], f["revenue_yoy_pct"], f["revenue_cumulative_yoy_pct"]) == (1, 15, 12)
    assert f["revenue_accelerating"] is True and f["revenue_contracting"] is False
    absent = data["2317.TW"]["fundamental"]
    assert absent["revenue_status"] == "unavailable"
    assert absent["revenue_as_of_date"] is absent["revenue_ym"] is absent["revenue_yoy_pct"] is None
    assert absent["revenue_accelerating"] is absent["revenue_contracting"] is False


@pytest.mark.parametrize(("yoy", "mom", "cumulative", "accelerating", "contracting"), [
    (1, 1, None, True, False), (1, 1, 1, False, False), (1, 0, None, False, False),
    (None, 1, 1, False, False), (-20, None, None, False, True), (-19.99, 2, 1, False, False),
])
def test_revenue_expires_after_75_calendar_days_from_month_end(db, yoy, mom, cumulative, accelerating, contracting):
    # 2026-09-30 + 75 days = RUN. The first observation does not reset the age.
    db.add(_revenue("2330.TW", revenue_ym="2026-09", yoy_pct=yoy, mom_pct=mom, cumulative_yoy_pct=cumulative))
    current = _signals(db, "2330.TW")["2330.TW"]["fundamental"]
    assert current["revenue_status"] == "available"
    assert (current["revenue_accelerating"], current["revenue_contracting"]) == (accelerating, contracting)
    data = build_local_selection_signals(db, symbols=["2330.TW"], run_date=RUN + timedelta(days=1))
    stale = data["2330.TW"]["fundamental"]
    assert stale["revenue_status"] == "stale" and stale["revenue_yoy_pct"] == yoy
    assert stale["revenue_accelerating"] is stale["revenue_contracting"] is False


@pytest.mark.parametrize("missing_industry", [None, "", " - ", "--"])
def test_monthly_industry_precedes_raw_industry_for_all_peers_including_unrequested_symbols(db, missing_industry):
    for symbol, change in [("2330.TW", 20), ("6488.TWO", 10), ("2317.TW", 5), ("1101.TW", -5)]:
        db.add_all(_bar(symbol, RUN - timedelta(days=20-i), 100 + change * i / 20) for i in range(21))
        industry = "舊分類" if symbol == "2330.TW" else "半導體業"
        db.add(StockRawData(symbol=symbol, record_date=RUN, fundamental={"industry": industry}))
    db.add_all([
        _revenue("2330.TW", 1), _revenue("2330.TW", -1, industry_name="未來分類"),
        _revenue("6488.TWO", revenue_ym="2026-08"),
        _revenue("2317.TW", industry_name="未來分類", data_dates=["2026-12-15"]),
        _revenue("1101.TW", industry_name=missing_industry),
        StockRawData(symbol="1101.TW", record_date=RUN + timedelta(days=1), fundamental={"industry": "未來分類"}),
    ])
    signals = _signals(db, "2330.TW", "1101.TW")
    peer = signals["2330.TW"]["peer_strength"]
    assert signals["1101.TW"]["peer_strength"]["industry_name"] == "半導體業"
    assert peer["industry_name"] == "半導體業" and peer["industry_peer_count"] == 4
    assert peer["industry_median_return_20d"] == pytest.approx(0.075)
    assert peer["industry_excess_return_20d"] == pytest.approx(0.125)
    assert peer["industry_rank_percentile"] == 100


def _ratios(big, large, small):
    return {"thousand_lot_holder_ratio": big, "large_holder_400_lot_plus_ratio": large,
            "retail_100_lot_or_less_ratio": small}


@pytest.mark.parametrize("cached", [False, True])
def test_analyze_projects_local_evidence_at_snapshot_date_without_writes(db, monkeypatch, cached):
    from ai_stock_sentinel.analysis import router
    from ai_stock_sentinel.analysis.schemas import AnalyzeRequest, CachedAnalyzeResponse

    symbol = "6488.TWO"
    for i in range(3, 7):
        period = _period(symbol, i, 1)
        period.raw_payload = {"營業收入": "100", "營業利益（損失）": "-5"}
        db.add(period)
    for code in ("00980A", "00981A"):
        fund = ActiveEtfFund(fund_code=code, name=code, source_provider="moneydj", source_url="fixture", enabled=True)
        before, after = ({"6488": 10}, {}) if cached else ({}, {"6488": 10})
        db.add_all([_snapshot(fund, RUN - timedelta(days=5), before), _snapshot(fund, RUN, after)])
    contexts = [
        _revenue(symbol), _revenue(symbol, -1, yoy_pct=-80),
        _context(symbol, 8, _ratios(51, 60, 21)),
        _context(symbol, 1, _ratios(49 if cached else 52, 63, 22)),
        _context(symbol, 0, {"latest_daily_lending_volume": 15, "lending_volume_delta": 5}, kind="lending"),
    ]
    for context in contexts:
        context.applicable_consumers = ["*"] if cached else ["analyze"]
    db.add_all(contexts)
    db.flush()
    queries = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cursor, sql, *args: queries.append(sql))
    snapshot = {"symbol": symbol, "name": "測試股", "current_price": 100, "data_dates": {"ohlcv": str(RUN)}}
    graph = Mock()
    graph.invoke.return_value = {"snapshot": snapshot, "signal_confidence": 61}
    monkeypatch.setattr(router, "_today_taipei", lambda: RUN + timedelta(days=1))
    for name in ("_check_symbol_exists", "get_recent_raw_data", "backfill_yesterday_indicators",
                 "load_yesterday_context", "fetch_and_store_raw_data"):
        monkeypatch.setattr(router, name, Mock(return_value=None))
    for name in ("_with_shared_and_chip_context", "_with_price_limit_context",
                 "_with_phase1_observation", "_with_market_context"):
        monkeypatch.setattr(router, name, lambda response, *args, **kwargs: response)
    if cached:
        cache = Mock(full_result={"snapshot": snapshot, "observation_conditions": ["原有條件"],
                                  "signal_confidence": 61}, record_date=RUN)
        monkeypatch.setattr(router, "get_analysis_cache", Mock(return_value=cache))
        hit = CachedAnalyzeResponse(symbol=symbol, signal_confidence=61, is_final=False,
                                    action_tag=None, recommended_action=None, final_verdict=None)
        monkeypatch.setattr(router, "_handle_cache_hit", Mock(return_value=hit))
    result = router.analyze(AnalyzeRequest(symbol=symbol, persist_result=cached), graph, db, Mock(id=1))
    body = json.loads(result.model_dump_json())
    signals = body["local_signals"]
    assert signals["fundamental"]["revenue_yoy_pct"] == 15
    assert signals["fundamental"]["pe_current"] == 25
    assert signals["fundamental"]["operating_margin_pct"] == -5
    assert signals["avwap"]["freshness"] == "missing"
    assert signals["peer_strength"]["industry_name"] == "半導體業"
    assert signals["peer_strength"]["industry_excess_return_20d"] is None
    assert signals["chip"]["retail_delta_pct_pts"] == 1
    assert signals["chip"]["large_holder_400_delta_pct_pts"] == 3
    assert "當月營收年增加速" in body["observation_conditions"]
    assert any("本業" in item for item in body["discipline_triggers"])
    if cached:
        graph.invoke.assert_not_called()
        assert "原有條件" in body["observation_conditions"]
        assert "多檔主動式 ETF 同步減持" in body["discipline_triggers"]
        assert "大戶持股比重下降且借券壓力偏高" in body["discipline_triggers"]
        assert cache.full_result["observation_conditions"] == ["原有條件"]
    else:
        assert "多檔主動式 ETF 同步增持" in body["observation_conditions"]
        assert "千張大戶持股比重上升" in body["observation_conditions"]
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in queries)


def test_analyze_excludes_radar_only_revenue_holders_and_lending(db):
    from ai_stock_sentinel.analysis.application.local_signals import attach_local_signals
    from ai_stock_sentinel.analysis.schemas import AnalyzeResponse

    symbol = "2330.TW"
    db.add_all([
        _revenue(symbol),
        _context(symbol, 8, _ratios(51, 60, 21)),
        _context(symbol, 1, _ratios(49, 63, 22)),
        _context(symbol, 0, {"latest_daily_lending_volume": 15, "lending_volume_delta": 5}, kind="lending"),
    ])
    radar = _signals(db, symbol)[symbol]
    assert radar["fundamental"]["revenue_accelerating"] is True
    assert radar["peer_strength"]["industry_name"] == "半導體業"
    assert radar["chip"]["thousand_lot_delta_pct_pts"] == -2
    assert radar["chip"]["lending_pressure"] == "elevated"

    response = AnalyzeResponse(snapshot={"symbol": symbol, "current_price": 100},
                               observation_conditions=["原有條件"], discipline_triggers=["原有提醒"])
    attach_local_signals(response, db, symbol=symbol, today=RUN)
    assert response.local_signals is None
    assert response.observation_conditions == ["原有條件"]
    assert response.discipline_triggers == ["原有提醒"]

    analyze = _signals(db, symbol, consumer="analyze")[symbol]
    assert analyze["fundamental"]["revenue_status"] == "unavailable"
    assert analyze["peer_strength"]["industry_name"] is None
    assert analyze["chip"]["major_holders_freshness"] == "missing"
    assert analyze["chip"]["lending_pressure"] == "missing"


def test_analyze_local_signals_missing_table_and_unsupported_stock_are_nonblocking():
    from ai_stock_sentinel.analysis.application.local_signals import attach_local_signals
    from ai_stock_sentinel.analysis.schemas import AnalyzeResponse

    with Session(create_engine("sqlite+pysqlite:///:memory:")) as session:
        for symbol in ("0050.TW", "9105.TW", "AAPL", "2330.TW"):
            response = AnalyzeResponse(snapshot={"current_price": 100}, discipline_triggers=["原有提醒"])
            attach_local_signals(response, session, symbol=symbol, today=RUN)
            assert response.local_signals is None
            assert response.discipline_triggers == ["原有提醒"]
            if symbol == "2330.TW":
                assert session.is_active
            else:
                assert not session.in_transaction()


def test_analyze_distinguishes_an_empty_archive_from_a_missing_etf_or_avwap_snapshot(db):
    from ai_stock_sentinel.analysis.application.local_signals import attach_local_signals
    from ai_stock_sentinel.analysis.schemas import AnalyzeResponse

    symbol = "2330.TW"
    response = AnalyzeResponse(snapshot={"symbol": symbol, "current_price": 100})
    revenue = _revenue(symbol)
    revenue.applicable_consumers = ["daily_radar", "analyze"]
    db.add(revenue)
    attach_local_signals(response, db, symbol=symbol, today=RUN)
    assert response.local_signals is None
    assert db.new  # No implicit flush, even when opening the read savepoint.
    db.flush()
    attach_local_signals(response, db, symbol=symbol, today=RUN)
    assert response.local_signals["avwap"]["freshness"] == "missing"
    etf = response.local_signals["active_etf"]
    assert etf["freshness"] == "missing"
    assert etf["active_buy_fund_count"] is etf["active_sell_fund_count"] is None


def test_analyze_does_not_infer_consensus_from_conflicting_or_outdated_evidence():
    from ai_stock_sentinel.analysis.application.local_signals import _conditions

    signals = {
        "fundamental": {"revenue_status": "stale", "revenue_accelerating": True},
        "chip": {"major_holders_freshness": "stale", "thousand_lot_delta_pct_pts": 1},
        "active_etf": {"freshness": "fresh", "direction": "mixed",
                       "active_buy_fund_count": 3, "active_sell_fund_count": 2},
    }
    assert _conditions(signals) == ([], [])
    signals["active_etf"].update(direction="decrease", active_buy_fund_count=None)
    assert _conditions(signals) == ([], [])


def test_chip_uses_distinct_valid_weekly_reports_and_recent_lending(db):
    lending = {"latest_daily_lending_volume": 15, "period_lending_volume": 25,
               "lending_volume_delta": 5, "unit": "twse_lending_trading_unit"}
    db.add_all([
        _context("2330.TW", 8, _ratios(51.2, 61, 25)),
        _context("2330.TW", 1, _ratios(52, 63.2, 22), key="duplicate"),
        _context("2330.TW", 1, _ratios(52, 63.2, 22)),
        _context("2330.TW", 0, {}, freshness="missing"),
        _context("2330.TW", 0, {}, key="empty"),
        _context("2330.TW", -1, _ratios(99, 99, 1)),
        _context("2330.TW", 5, lending, kind="lending"),
        _context("2330.TW", -1, lending | {"lending_volume_delta": -1}, kind="lending"),
        _context("2317.TW", 15, _ratios(10, 20, 40)),
        _context("2317.TW", 6, lending, kind="lending"),
    ])
    data = _signals(db, "2330.TW", "2317.TW")
    chip = data["2330.TW"]["chip"]
    assert chip["major_holders_freshness"] == "fresh"
    assert chip["thousand_lot_holder_ratio"] == 52
    assert chip["thousand_lot_delta_pct_pts"] == pytest.approx(0.8)
    assert chip["large_holder_400_delta_pct_pts"] == pytest.approx(2.2)
    assert chip["retail_delta_pct_pts"] == -3
    assert chip["lending_pressure"] == "elevated"
    assert chip["latest_daily_lending_volume"] == 15 and chip["period_lending_volume"] == 25
    assert chip["lending_volume_delta"] == 5
    single = data["2317.TW"]["chip"]
    assert single["major_holders_freshness"] == "stale"
    assert single["thousand_lot_delta_pct_pts"] is single["retail_delta_pct_pts"] is None
    assert single["large_holder_400_delta_pct_pts"] is None and single["lending_pressure"] == "missing"


def test_supplied_background_joins_weekly_history_and_rejects_future_or_invalid_data(db):
    db.add(_context("2330.TW", 21, _ratios(51, 60, 24)))
    weekly = {"context_type": "weekly_major_holders", "freshness": "fresh",
              "as_of_date": (RUN - timedelta(days=14)).isoformat(), "payload": _ratios(52, 63, 22)}
    lending = {"context_type": "lending", "as_of_date": RUN, "freshness": "fresh",
               "payload": {"latest_daily_lending_volume": 10, "period_lending_volume": 25,
                           "lending_volume_delta": -5, "unit": "finmind_lending_volume_unit"}}
    data = _signals(db, "2330.TW", "2317.TW", "1101.TW", "1102.TW", background_contexts_by_symbol={
        "2330.tw": [weekly, lending],
        "2317.TW": [lending | {"as_of_date": RUN + timedelta(days=1)}],
        "1101.TW": [lending | {"payload": {"latest_daily_lending_volume": float("nan")}}],
        "1102.TW": [lending | {"payload": lending["payload"] | {"data_dates": ["2026-12-15"]}}],
    })
    chip = data["2330.TW"]["chip"]
    assert chip["major_holders_freshness"] == "fresh" and chip["thousand_lot_delta_pct_pts"] == 1
    assert chip["lending_pressure"] == "normal" and chip["lending_volume_delta"] == -5
    assert data["2317.TW"]["chip"]["lending_pressure"] == "missing"
    assert data["1101.TW"]["chip"]["lending_pressure"] == "missing"
    assert data["1102.TW"]["chip"]["lending_pressure"] == "missing"


def test_avwap_projects_only_visible_daily_anchors_from_db_or_supplied_context(db):
    anchor = {"available": True, "avwap": 101, "distance_to_avwap_pct": -1.3}
    db.add(Phase1AvwapSnapshot(
        symbol="2330.TW", data_date=RUN,
        payload={"anchors": {"high_volume_60d": anchor | {"snapshot_close": 100}, "entry": anchor}},
    ))
    data = _signals(db, "2330.TW", "2317.TW")
    avwap = data["2330.TW"]["avwap"]
    assert avwap["freshness"] == "fresh" and avwap["data_date"] == RUN.isoformat()
    assert set(avwap["anchors"]) == {"high_volume_60d", "swing_low_60d", "breakout_20d"}
    assert avwap["anchors"]["high_volume_60d"] == anchor
    assert avwap["anchors"]["breakout_20d"]["available"] is False
    assert data["2317.TW"]["avwap"]["freshness"] == "missing"
    supplied = {"freshness": "fresh", "data_date": RUN.isoformat(), "anchors": {
        "swing_low_60d": anchor | {"avwap": Decimal("101")},
        "breakout_20d": anchor | {"anchor_date": (RUN + timedelta(days=1)).isoformat()},
    }}
    data = _signals(db, "2330.TW", "2317.TW", avwap_contexts_by_symbol={
        "2330.TW": supplied, "2317.TW": supplied | {"data_date": RUN + timedelta(days=1)},
    })
    assert data["2330.TW"]["avwap"]["anchors"]["swing_low_60d"] == anchor
    assert data["2330.TW"]["avwap"]["anchors"]["breakout_20d"]["available"] is False
    assert data["2317.TW"]["avwap"]["freshness"] == "missing"
    assert data["2317.TW"]["avwap"]["anchors"]["swing_low_60d"]["avwap"] is None


def test_local_peers_share_dates_separate_markets_and_rank_only_sufficient_industries(db):
    # Returns are fractions. Industry A spans both markets, B has a lower median.
    samples = [
        ("2330.TW", 20, "A"), ("2317.TW", 10, "A"), ("6488.TWO", 1, "A"),
        ("1101.TW", -10, "B"), ("1102.TW", -20, "B"), ("3105.TWO", -5, "B"),
        ("3456.TWO", 2, "C"), ("9105.TW", 19, "A"), ("0050.TW", 18, "A"),
        ("2222.TW", 15, "A"), ("3333.TW", 14, "A"),
    ]
    for symbol, change, industry in samples:
        db.add(StockRawData(symbol=symbol, record_date=RUN - timedelta(days=2), fundamental={"industry": industry}))
        for i in range(22):
            day = RUN - timedelta(days=20-i)
            price = 100 + change * i / 20 if i <= 20 else 999
            if symbol == "2222.TW" and i == 1:
                price = 125  # Exactly 25% in the middle of an otherwise plausible window.
            db.add(_bar(symbol, day, price, final=not (symbol == "3333.TW" and i == 7)))
    db.add_all([
        StockRawData(symbol="2330.TW", record_date=RUN, fundamental={"industry": "  "}),
        StockRawData(symbol="2330.TW", record_date=RUN + timedelta(days=1), fundamental={"industry": "B"}),
        StockRawData(symbol="2330.TW", record_date=RUN - timedelta(days=3), fundamental={"industry": "B"}),
    ])
    # Only a subset is requested. Peers must still include the rest of the archive.
    data = _signals(db, "2330.TW", "6488.TWO", "3456.TWO", "2222.TW", "3333.TW", "1102.TW")
    tw = data["2330.TW"]["peer_strength"]
    assert tw["market_peer_count"] == 4 and tw["market_median_return_20d"] == pytest.approx(0)
    assert tw["market_excess_return_20d"] == pytest.approx(0.20) and tw["market_return_percentile"] == 100
    assert tw["industry_name"] == "A" and tw["industry_peer_count"] == 3
    assert tw["industry_median_return_20d"] == pytest.approx(0.10)
    assert tw["industry_excess_return_20d"] == pytest.approx(0.10)
    assert tw["industry_rank_percentile"] == 100
    assert tw["industry_return_percentile"] == 100
    assert data["1102.TW"]["peer_strength"]["industry_rank_percentile"] == 50
    otc = data["6488.TWO"]["peer_strength"]
    assert otc["industry_return_percentile"] == pytest.approx(100 / 3)
    assert otc["industry_rank_percentile"] == 100
    assert otc["market_peer_count"] == 3 and otc["market_median_return_20d"] == pytest.approx(0.01)
    assert otc["market_return_percentile"] == pytest.approx(200 / 3)
    assert data["3456.TWO"]["peer_strength"]["industry_rank_percentile"] is None
    for symbol in ("2222.TW", "3333.TW"):
        assert data[symbol]["peer_strength"]["market_excess_return_20d"] is None
        assert data[symbol]["peer_strength"]["market_return_percentile"] is None


def test_batch_query_count_does_not_grow_per_symbol_or_per_fund(db):
    queries = []
    event.listen(db.connection(), "before_cursor_execute", lambda conn, cursor, stmt, *args: queries.append(stmt))

    def measure(size):
        for i in range(size):
            fund = ActiveEtfFund(fund_code=f"{size}{i:04d}A", name="fund", source_provider="moneydj",
                                 source_url="fixture")
            db.add_all([_snapshot(fund, RUN - timedelta(days=1), {"2330": 100}),
                        _snapshot(fund, RUN, {"2330": 105})])
        db.flush()
        db.expunge_all()
        queries.clear()
        data = _signals(db, *(f"{2330+i}.TW" for i in range(size)))
        assert len(data) == size and all(stmt.lstrip().startswith("SELECT") for stmt in queries)
        return len(queries)

    assert measure(1) == measure(10)
    queries.clear()
    assert _signals(db, " ") == {} and not queries


def test_only_default_weekly_refresh_unions_supported_liquid_symbols(db, monkeypatch):
    monkeypatch.setattr(background_context, "_latest_daily_radar_symbols",
                        lambda session, market: ["2330.TW", "2317.TW"])

    def selection(symbols=None, market="TW"):
        return background_context.prepare_background_context_refresh(
            db, market=market, run_date=RUN, symbols=symbols,
            context_types=["lending", "weekly_major_holders", "full_margin"],
        )

    assert selection().fetch_symbols_by_context_type["weekly_major_holders"] == ["2330.TW", "2317.TW"]
    for i in range(1, 21):
        day = RUN - timedelta(days=i)
        db.add_all([
            _bar("2330.TW", day), _bar("6488.TWO", day, amount=20_000_000 if i % 2 else 40_000_000),
            _bar("1101.TW", day, amount=29_999_999), _bar("1102.TW", day, final=i != 2),
            _bar("1103.TW", day, amount=None if i == 10 else 60_000_000),
            _bar("0050.TW", day), _bar("9105.TW", day), _bar("1101A.TW", day),
        ])
    db.add(_bar("1101.TW", RUN + timedelta(days=1), amount=500_000_000))
    db.flush()
    result = selection()
    assert not result.source_errors
    assert result.fetch_symbols_by_context_type == {
        "lending": ["2330.TW", "2317.TW"], "full_margin": ["2330.TW", "2317.TW"],
        "weekly_major_holders": ["2330.TW", "2317.TW", "6488.TWO"],
    }
    explicit = selection(["1101.TW"])
    assert all(symbols == ["1101.TW"] for symbols in explicit.fetch_symbols_by_context_type.values())
    assert not selection([]).selected_symbols
    assert selection(market="US").fetch_symbols_by_context_type["weekly_major_holders"] == ["2330.TW", "2317.TW"]

    csv = "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n" + "".join(
        f"20261211,{code},15,10,9000000,22.50\n" for code in ("2330", "2317", "6488")
    )
    get = Mock(return_value=Mock(content=csv.encode()))
    update = background_context.update_background_chip_context_cache(
        db, market="TW", run_date=RUN, context_types=["weekly_major_holders"],
        provider=TdccWeeklyMajorHoldersProvider(request_get=get),
    )
    get.assert_called_once()
    assert update["records_written"] == 3 and update["status"] == "completed"
    assert _signals(db, "6488.TWO")["6488.TWO"]["chip"]["thousand_lot_holder_ratio"] == 22.5


def test_weekly_refresh_without_a_bar_table_keeps_the_existing_selection(monkeypatch):
    monkeypatch.setattr(background_context, "_latest_daily_radar_symbols", lambda session, market: ["2330.TW"])
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        plan = background_context.prepare_background_context_refresh(
            session, market="TW", run_date=RUN, context_types=["weekly_major_holders"],
        )
    engine.dispose()
    assert plan.selected_symbols == ["2330.TW"] and not plan.source_errors
