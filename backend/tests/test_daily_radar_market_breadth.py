from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar import dependencies, market_context as context
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.raw_data import _build_technical_payload
from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
from ai_stock_sentinel.db.models import DailyRadarPreparedRun, TaiwanDailyBar
from test_radar_jobs import db


RUN = date(2026, 12, 14)
FIELDS = ["日期", "開市", "最高", "最低", "收市", "漲/跌"]


@pytest.fixture
def primary(monkeypatch):
    dates = pd.bdate_range(end=RUN, periods=60)
    frame = pd.DataFrame(
        {"Open": 21000, "High": 21050, "Low": 20950, "Close": 21000, "Volume": 1000},
        index=dates,
    )
    download = Mock(return_value=frame)
    monkeypatch.setattr(context.yf, "download", download)
    return download


def _monthly_getter(*, periods=60, end=RUN, falling=False):
    dates = pd.bdate_range(end=end, periods=periods)
    future = (max(RUN, end) + timedelta(days=1)).strftime("%Y/%m/%d")
    rows = {}
    for i, day in enumerate(dates):
        year = day.year - 1911 if i % 2 else day.year
        close = 1200 - i if falling else 1200 + i
        rows.setdefault(day.strftime("%Y/%m/01"), []).append([
            f"{year}/{day:%m/%d}", close, close + 2, close - 2, f"{close:,}", "—",
        ])

    def getter(url, *, params, **kwargs):
        month = params["date"]
        data = rows.get(month, [])
        return {"tables": [
            {"fields": ["日期", "收市"], "data": [["115/12/14", "1"]]},
            {"fields": FIELDS, "data": [
                *reversed(data), *data[:1], [future, 7, 8, 6, 7, "—"],
                ["115/12/14", 7, 8, 6, "NaN", "—"], ["115/12/14", 7, 8, 6, 9, "—"],
                ["115/12/40", 7, 8, 6, 7, "—"], ["115/12/14"],
            ]},
        ]}

    return Mock(side_effect=getter)


@pytest.mark.parametrize("falling", [False, True])
def test_tpex_months_are_deduplicated_sorted_and_cut_at_run_date(primary, falling):
    getter = _monthly_getter(falling=falling)
    result = context.YFinanceMarketIndexContextProvider(otc_request_getter=getter).build(
        market="tw", run_date=RUN,
    )
    assert [call.args[0] for call in primary.call_args_list] == ["^TWII"]
    assert [call.args[0] for call in getter.call_args_list] == [
        "https://www.tpex.org.tw/www/zh-tw/indexInfo/inx"
    ] * 4
    assert [call.kwargs["params"] for call in getter.call_args_list] == [
        {"date": f"2026/{month:02d}/01", "response": "json"} for month in range(9, 13)
    ]
    otc = result["market"]["otc_market"]
    assert otc["index_symbol"] == "TPEX" and otc["data_date"] == str(RUN)
    assert otc["freshness"] == "fresh" and otc["volatility_state"] == "normal"
    assert otc["regime"] == ("risk_off" if falling else "constructive")
    assert otc["above_ma20"] == otc["above_ma60"] == (not falling)
    direction = -1 if falling else 1
    assert otc["close"] == 1200 + direction * 59
    assert otc["previous_close"] == 1200 + direction * 58
    assert otc["ma20"] == 1200 + direction * 49.5
    assert otc["ma60"] == 1200 + direction * 29.5
    assert otc["atr14"] == 4
    assert result["market"]["index_breadth_divergence"] is falling
    assert result["benchmark"]["symbol"] == "TAIEX"
    assert context.market_context_refresh_error(result, run_date=RUN) is None


def test_official_provider_crosses_year_and_leaves_non_taiwan_markets_alone(monkeypatch, primary):
    day = date(2027, 1, 4)
    primary.return_value.index = pd.bdate_range(end=day, periods=60)
    getter = _monthly_getter(end=day)
    monkeypatch.setattr(dependencies, "official_request_get", getter)
    provider = dependencies.get_daily_radar_market_context_provider()
    assert "otc_market" not in provider.build(market="US", run_date=day)["market"]
    getter.assert_not_called()
    result = provider.build(market="TW", run_date=day)
    assert [call.kwargs["params"]["date"] for call in getter.call_args_list] == [
        "2026/10/01", "2026/11/01", "2026/12/01", "2027/01/01",
    ]
    assert result["market"]["otc_market"]["data_date"] == str(day)


def test_price_only_index_does_not_relax_volume_requirement_for_stocks(primary):
    frame = primary.return_value.drop(columns=["Volume"])
    assert _build_technical_payload("2330.TW", frame, run_date=RUN) is None
    payload = _build_technical_payload("TPEX", frame, run_date=RUN, require_volume=False)
    assert payload["ohlcv"]["volume"] is None and payload["ohlcv"]["avg_volume_20"] is None
    assert payload["indicators"]["volume_ratio"] is None


def test_conflicting_roc_and_gregorian_closes_are_not_arbitrarily_overwritten(primary):
    getter = Mock(return_value={"tables": [{"fields": FIELDS, "data": [
        ["115/09/01", 100, 102, 99, 101, "—"], ["2026/09/01", 100, 102, 99, 102, "—"],
    ]}]})
    result = context.YFinanceMarketIndexContextProvider(otc_request_getter=getter).build(
        market="TW", run_date=RUN,
    )
    assert result["market"]["otc_market"]["missing_reason"] == "tpex_index_conflicting_prices"
    assert context.market_context_refresh_error(result, run_date=RUN) is None


@pytest.mark.parametrize(("getter", "freshness"), [
    (None, "missing"), (Mock(side_effect=TimeoutError), "missing"),
    (Mock(return_value={"tables": None}), "missing"),
    (_monthly_getter(periods=59), "missing"),
    (_monthly_getter(end=RUN - timedelta(days=3)), "stale"),
])
def test_optional_otc_gaps_do_not_fail_primary_refresh(primary, getter, freshness):
    result = context.YFinanceMarketIndexContextProvider(otc_request_getter=getter).build(
        market="TW", run_date=RUN,
    )
    otc = result["market"]["otc_market"]
    assert otc["index_symbol"] == "TPEX" and otc["regime"] == "unknown"
    assert otc["freshness"] == freshness and otc["missing_reason"]
    assert not result["market"]["index_breadth_divergence"]
    assert context.market_context_refresh_error(result, run_date=RUN) is None


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    TaiwanDailyBar.__table__.create(engine)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _bars(session, symbol, prices, *, end=RUN, dataset=DEFAULT_MARKET_BAR_DATASET, final=True):
    for lag, price in enumerate(reversed(prices)):
        session.add(TaiwanDailyBar(
            symbol=symbol, market=symbol.split(".")[1], trade_date=end - timedelta(days=lag),
            open=price, high=price, low=price, close=price, volume=1000,
            dataset=dataset, adjustment_mode="unadjusted", source_provider="official",
            source_dataset="fixture", is_final=final,
        ))


@pytest.mark.parametrize("outage", [True, False])
def test_durable_market_context_keeps_primary_ready_with_optional_otc(db, monkeypatch, primary, outage):
    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", "true")
    prepared = DailyRadarPreparedRun(
        run_date=RUN, market="TW", selected_symbols=["2330.TW"], universe=[], symbol_count=1,
    )
    db.add(prepared)
    _bars(db, "6488.TWO", [100] * 20)
    db.commit()
    handler = WorkHandlers(db)
    # A cached provider chain from before TPEX support must not mask the new request.
    handler.store.capture_operation(
        operation="market-index-context", params={"run_date": str(RUN), "market": "TW"},
        fetch=lambda: context.YFinanceMarketIndexContextProvider().build(market="TW", run_date=RUN),
    )
    handler.getter.getter = Mock(side_effect=TimeoutError) if outage else _monthly_getter(falling=True)
    claim = SimpleNamespace(stage="market-context", run_date=RUN)
    accepted = handler.collect(claim).apply(db)
    assert accepted["state"] == "ready"
    db.refresh(prepared)
    market = prepared.market_context["market"]
    assert market["breadth"]["TWO"]["pct_above_ma20"] == 1
    assert market["otc_market"]["freshness"] == ("missing" if outage else "fresh")
    assert handler.getter.getter.call_count == (1 if outage else 4)
    assert market["index_breadth_divergence"] is not outage


def test_breadth_uses_final_market_dates_and_independent_sample_sizes(session):
    _bars(session, "2330.TW", [50] + [100] * 59 + [105])  # jump before the window
    _bars(session, "2330.TW", [40], end=RUN + timedelta(days=1))
    _bars(session, "3008.TW", [100] * 20)
    _bars(session, "6488.TWO", [100] * 59 + [90])
    _bars(session, "3105.TWO", [100, 124.99])
    _bars(session, "1234.TW", [100, 125, 120])  # prior jump does not invalidate today's decline
    _bars(session, "5678.TWO", [100, 75])
    _bars(session, "6543.TWO", [100, 105], end=RUN - timedelta(days=1))
    _bars(session, "1111.TW", [100, 101], final=False)
    _bars(session, "2222.TW", [100, 101], dataset="other")
    for symbol in ("0050.TW", "9105.TW", "12345.TWO"):
        _bars(session, symbol, [100, 105])
    summary = context.compute_taiwan_market_breadth(session, run_date=RUN)
    assert summary["freshness"] == "fresh" and summary["data_date"] == str(RUN)
    assert summary["all"] == {
        "eligible_count": 5, "advancing_count": 2, "declining_count": 2,
        "unchanged_count": 1, "advance_decline_ratio": 1,
        "ma20_sample_count": 3, "pct_above_ma20": pytest.approx(2 / 3),
        "ma60_sample_count": 2, "pct_above_ma60": 0.5,
    }
    assert summary["TW"]["pct_above_ma20"] == 1
    assert summary["TW"]["advance_decline_ratio"] == 1
    assert summary["TWO"]["pct_above_ma20"] == 0
    for key in ("eligible_count", "ma20_sample_count", "ma60_sample_count", "advancing_count",
                "declining_count", "unchanged_count"):
        assert summary["all"][key] == summary["TW"][key] + summary["TWO"][key]


@pytest.mark.parametrize(("defect", "lag", "advances", "ma20"), [
    ("missing", 1, 0, 0), ("missing", 10, 1, 0), ("missing", 20, 1, 1),
    ("jump", 1, 0, 0), ("jump", 19, 1, 0), ("jump", 20, 1, 1),
    ("invalid", 20, 1, 1),
])
def test_breadth_requires_each_market_window_independently(session, defect, lag, advances, ma20):
    _bars(session, "2330.TW", [100] * 60)  # market calendar, including the suspended session
    _bars(session, "6488.TWO", [100] * (lag - 1) + [105])
    _bars(session, "6488.TWO", [100] * (59 - lag), end=RUN - timedelta(days=lag + 1))
    if defect != "missing":
        _bars(session, "6488.TWO", [80 if defect == "jump" else 0], end=RUN - timedelta(days=lag))
    summary = context.compute_taiwan_market_breadth(session, run_date=RUN)["TWO"]
    assert (summary["advancing_count"], summary["declining_count"], summary["unchanged_count"]) == (advances, 0, 0)
    assert summary["advance_decline_ratio"] is None
    assert summary["ma20_sample_count"] == ma20
    assert summary["pct_above_ma20"] == (1 if ma20 else None)
    assert summary["ma60_sample_count"] == 0
    assert summary["pct_above_ma60"] is None


def test_breadth_does_not_forward_fill_or_count_short_histories_as_below_ma(session):
    _bars(session, "2330.TW", [100] * 60, end=RUN - timedelta(days=1))
    _bars(session, "6488.TWO", [100], final=False)
    assert context.compute_taiwan_market_breadth(session, run_date=RUN) == {
        "freshness": "missing", "missing_reason": "market_bars_unavailable",
    }
    _bars(session, "3105.TWO", [100, 101])
    result = context.compute_taiwan_market_breadth(session, run_date=RUN)
    assert result["TW"]["eligible_count"] == 0
    assert result["TW"]["advance_decline_ratio"] is None
    assert result["all"]["pct_above_ma20"] is None
    assert result["all"]["pct_above_ma60"] is None


@pytest.mark.parametrize(("regime", "otc", "all_pct", "two_pct", "divergence", "resilient"), [
    ("constructive", "neutral", 0.35, 0.35, False, False),
    ("constructive", "neutral", 0.349, 0.70, True, False),
    ("constructive", "neutral", 0.70, 0.349, True, False),
    ("neutral", "constructive", 0.40, 0.55, False, True),
    ("risk_off", "constructive", 0.40, 0.549, False, False),
    ("risk_off", "constructive", 0.40, 0.60, False, True),
    ("risk_off", "constructive", None, None, False, False),
])
def test_market_structure_thresholds(regime, otc, all_pct, two_pct, divergence, resilient):
    market = {
        "index_symbol": "TAIEX", "regime": regime, "freshness": "fresh",
        "otc_market": {"freshness": "fresh", "regime": otc},
        "breadth": {"freshness": "fresh", "all": {"pct_above_ma20": all_pct},
                    "TWO": {"pct_above_ma20": two_pct}},
        "market_risk_flags": ["existing"],
    }
    for _ in range(2):
        context._derive_market_structure(market)
        assert market["index_breadth_divergence"] is divergence
        assert market["small_cap_resilient"] is resilient
        assert market["market_risk_flags"] == ["existing"] + (["index_breadth_divergence"] if divergence else [])
    market["otc_market"]["freshness"] = market["breadth"]["freshness"] = "stale"
    context._derive_market_structure(market)
    assert market["market_risk_flags"] == ["existing"]
    assert not market["index_breadth_divergence"] and not market["small_cap_resilient"]
