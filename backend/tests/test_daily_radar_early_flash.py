from datetime import timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from ai_stock_sentinel.daily_radar import dependencies
from ai_stock_sentinel.daily_radar.institutional_flow_repository import DEFAULT_INSTITUTIONAL_FLOW_DATASET
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.market_session import MarketSessionResult
from ai_stock_sentinel.daily_radar.readiness import read_readiness
from ai_stock_sentinel.daily_radar.router import router
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarPreparedRun, DailyRadarRun, SharedBackgroundContext,
    TaiwanDailyBar, TaiwanInstitutionalFlow, TaiwanInstitutionalReportSnapshot,
)
from ai_stock_sentinel.db.session import get_db
from test_daily_radar_discord_digest import BODY, DAY, candidate, publish
from test_radar_jobs import db


RUN = "/internal/daily-radar/run-early-flash"
READ = "/daily-radar/early-flash"


@pytest.fixture
def client(db, monkeypatch):
    class OpenSession:
        def resolve(self, *, run_date, market):
            return MarketSessionResult("open", run_date, market, "twse", "MI_INDEX")

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "internal")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[dependencies.get_daily_radar_market_session_provider] = OpenSession
    return TestClient(app, headers={"Authorization": "Bearer internal"})


def _seed(db, symbols=("2330.TW", "6488.TWO"), *, days=21):
    snapshots, bars, flows = {}, {}, {}
    for symbol in symbols:
        market = symbol.split(".")[1]
        for offset in range(days):
            day = DAY - timedelta(days=offset)
            price = 104 if offset == 0 else 100
            bars[symbol, offset] = TaiwanDailyBar(
                market=market, symbol=symbol, trade_date=day, name="公司" + symbol,
                open=price, high=price + 1, low=price - 1, close=price,
                volume=2_000_000 if offset else 3_000_000, amount=180_000_000,
                dataset=DEFAULT_MARKET_BAR_DATASET, source_provider="official", source_dataset="daily",
            )
            if offset >= 5:
                continue
            if (market, day) not in snapshots:
                snapshot = TaiwanInstitutionalReportSnapshot(
                    market=market, trade_date=day, status="completed", row_count=1, payload_hash="a" * 64,
                    dataset=DEFAULT_INSTITUTIONAL_FLOW_DATASET, source_provider="official", source_dataset="T86",
                )
                db.add(snapshot)
                db.flush()
                snapshots[market, day] = snapshot
            flows[symbol, offset] = TaiwanInstitutionalFlow(
                symbol=symbol, market=market, trade_date=day, snapshot_id=snapshots[market, day].id,
                dataset=DEFAULT_INSTITUTIONAL_FLOW_DATASET, foreign_net_shares=100_000,
                investment_trust_net_shares=50_000, dealer_net_shares=0, total_net_shares=150_000,
            )
    db.add_all([*bars.values(), *flows.values()])
    db.flush()
    return snapshots, bars, flows


def test_both_current_official_archives_required_before_writing(db, client):
    snapshots, bars, _ = _seed(db)
    snapshots["TW", DAY].row_count = 0
    bars["6488.TWO", 0].is_final = False
    db.commit()
    result = client.post(RUN, json=BODY).json()
    assert result == dict(status="waiting_official_archive", market="TW", run_date=str(DAY),
                          candidate_count=0, missing_archives=["institutional_flows:TW", "market_bars:TWO"])
    assert client.get(READ).json()["status"] == "none"
    assert db.scalar(select(SharedBackgroundContext)) is None


def test_local_snapshot_idempotent_calendar_and_breadth_without_formal_writes(db, client):
    _, bars, flows = _seed(db, ["2330.TW", "6488.TWO", "0050.TW", "2317.TW", "2308.TW"], days=60)
    bars["6488.TWO", 0].close = 97
    bars["6488.TWO", 0].low = 96
    bars["2330.TW", 5].amount = None
    bars["2317.TW", 10].close = 50
    bars["2308.TW", 15].is_final = False
    flows["2330.TW", 2].investment_trust_net_shares = -1
    db.commit()
    readiness = read_readiness(db, run_date=DAY)
    expected = dict(status="completed", market="TW", run_date=str(DAY), candidate_count=1, missing_archives=[])
    assert client.post(RUN, json=BODY).json() == expected
    original = client.get(READ).json()
    # A late archive revision cannot change the preview being reviewed.
    flows["2330.TW", 0].total_net_shares = 900_000
    db.commit()
    assert client.post(RUN, json=BODY).json() == expected
    stored = db.scalars(select(SharedBackgroundContext)).one()
    assert (stored.symbol, stored.context_type, stored.as_of_date, stored.freshness) == (
        "__MARKET_TW__", "daily_radar_early_flash", DAY, "fresh")
    assert stored.applicable_consumers == ["daily_radar", "*"]
    assert stored.replay_key == f"daily_radar_early_flash:TW:{DAY}"
    data = client.get(READ).json()
    assert data == original
    assert read_readiness(db, run_date=DAY) == readiness
    assert data["status"] == "completed" and data["generated_at"]
    assert not data["formal_published"] and data["formal_run_id"] is None and data["evening_review"] is None
    assert {k: v["pct_above_ma20"] for k, v in data["market_overview"].items()} == {"TW": 1, "TWO": 0, "all": .5}
    row, = data["candidates"]
    assert row["symbol"] == "2330.TW" and row["name"] == "公司2330.TW"
    assert (row["change_pct"], row["previous_close"], row["close"], row["ma20"]) == (4, 100, 104, 100.2)
    assert row["ma60"] == pytest.approx(100 + 4 / 60, abs=.0001)
    assert (row["prior_low_20d"], row["prior_high_20d"], row["volume_ratio"]) == (99, 101, 1.5)
    assert row["avg_turnover_value_million"] == 208
    assert (row["foreign_buy_days"], row["investment_trust_buy_days"]) == (5, 2)
    assert row["institutional_net_shares_5d"] == 750_000 and row["institutional_volume_ratio"] == .075
    assert 0 <= row["early_score"] <= 100
    from ai_stock_sentinel.daily_radar.discord_digest import build_early_digest, build_early_digest_payload

    preview = build_early_digest(stored, "TW")
    assert all(term in preview for term in (f"{row['early_score']} 分", "150 張", "外資連買 5 日", "投信連買 2 日"))
    assert "大盤 100%" in preview and "櫃買 0%" in preview
    stress = SharedBackgroundContext(as_of_date=DAY, payload={**stored.payload, "candidates": [
        dict(row, symbol=f"{i}.TW", institutional_net_shares=net, warnings=["🌟" * 2000])
        for i, net in enumerate([-999, 999, -1500, 1000, 0], 1000)
    ]})
    focus = build_early_digest_payload(stress, "TW")["embeds"][0]["fields"][0]["value"]
    assert all(word in focus for word in ("賣超 999 股", "買超 999 股", "賣超 2 張", "買超 1 張", "1004.TW"))
    assert len(focus.encode("utf-16-le")) <= 2048
    assert focus in build_early_digest(stress, "TW")
    assert client.get("/daily-radar/latest").status_code == 404
    for model in (DailyRadarRun, DailyRadarCandidate, DailyRadarPreparedRun):
        assert db.scalar(select(model)) is None


def test_prefilter_liquidity_veto_and_warning_signals(db, client, monkeypatch):
    from ai_stock_sentinel.daily_radar import early_flash

    symbols = ["6488.TWO", *(f"{n}.TW" for n in range(1101, 1109))]
    _, bars, flows = _seed(db, symbols)
    for offset in range(21):
        for symbol in ("1105.TW", "1106.TW"):
            bars[symbol, offset].amount = 60_000_000
    bars["1107.TW", 0].close = 113
    bars["1107.TW", 0].high = 114
    db.delete(flows["1106.TW", 1])
    db.delete(flows["1108.TW", 0])
    db.commit()

    def signals(db, *, symbols, run_date, close_by_symbol):
        assert set(symbols) == set(close_by_symbol) and run_date == DAY
        assert "1106.TW" not in symbols and "1108.TW" not in symbols
        return {
            "1101.TW": {"fundamental": {"is_loss_making": True}},
            "1102.TW": {"fundamental": {"non_operating_earnings_reliance": True}},
            "1103.TW": {"fundamental": {"revenue_contracting": True}},
            "1104.TW": {"event_risk": {"is_disposal": True}},
            "1107.TW": {
                "event_risk": {"is_attention": True, "upcoming_ex_dividend": True, "days_to_ex_dividend": 3},
                "active_etf": {"freshness": "fresh", "active_sell_fund_count": 2, "active_buy_fund_count": 0},
                "chip": {"major_holders_freshness": "fresh", "large_holder_400_delta_pct_pts": -2,
                         "lending_pressure": "elevated"},
            },
        }

    monkeypatch.setattr(early_flash, "build_local_selection_signals", signals)
    assert client.post(RUN, json=BODY).json()["candidate_count"] == 3
    rows = {r["symbol"]: r for r in client.get(READ).json()["candidates"]}
    assert set(rows) == {"6488.TWO", "1105.TW", "1107.TW"}
    assert rows["1105.TW"]["avg_turnover_value_million"] == 60
    assert set(rows["1107.TW"]["warnings"]) == {
        "注意股警示", "近 3 日除權息", "主動式 ETF 減持", "借券壓力偏高", "短線偏熱",
    }
    assert rows["1107.TW"]["early_score"] < rows["1105.TW"]["early_score"]


def test_support_retest_missing_flow_date_and_local_score_bonuses(db, client, monkeypatch):
    from ai_stock_sentinel.daily_radar import early_flash

    snapshots, bars, flows = _seed(db, ["2330.TW", "6488.TWO", "2308.TW", "2303.TW"])
    bars["6488.TWO", 0].close = 99
    bars["6488.TWO", 0].low = 99
    db.delete(flows["6488.TWO", 2])
    # A two-market archive cannot justify joining a TW code to a TWO flow.
    flows["2303.TW", 0].market = "TWO"
    flows["2303.TW", 0].snapshot_id = snapshots["TWO", DAY].id
    db.commit()

    def signals(db, **kwargs):
        return {"2330.TW": {
            "fundamental": {"revenue_accelerating": True},
            "active_etf": {"freshness": "fresh", "active_sell_fund_count": 0, "active_buy_fund_count": 2},
            "avwap": {"freshness": "fresh", "anchors": {"breakout_20d": {"available": True, "avwap": 103}}},
        }}

    monkeypatch.setattr(early_flash, "build_local_selection_signals", signals)
    assert client.post(RUN, json=BODY).json()["candidate_count"] == 3
    rows = {r["symbol"]: r for r in client.get(READ).json()["candidates"]}
    assert rows["6488.TWO"]["primary_bucket"] == "support_retest"
    assert rows["6488.TWO"]["institutional_net_shares_5d"] is None
    assert rows["6488.TWO"]["consecutive_buy_days"] == 2
    assert rows["2330.TW"]["early_score"] > rows["2308.TW"]["early_score"]


def test_bounded_signal_pool_stable_top_ten_and_same_date_review(db, client, monkeypatch):
    from ai_stock_sentinel.daily_radar import early_flash

    _seed(db, ["6488.TWO", *(f"{n}.TW" for n in range(1101, 1183))])
    db.commit()
    pools = []
    monkeypatch.setattr(early_flash, "build_local_selection_signals",
                        lambda db, **kw: pools.append(kw["symbols"]) or {})
    assert client.post(RUN, json=BODY).json()["candidate_count"] == 10
    assert len(pools) == 1 and len(pools[0]) == 80
    assert [r["symbol"] for r in client.get(READ).json()["candidates"]] == [f"{n}.TW" for n in range(1101, 1111)]
    publish(db, day=DAY, status="failed")
    assert not client.get(READ).json()["formal_published"]
    formal = publish(db, candidate(1101, 78, risk_labels=["margin_crowding"]),
                     candidate(1102, shadow=True, prefilter_status="rejected",
                               prefilter_reasons=[{"code": "margin_crowding"}]), candidate(1106, 80),
                     errors=[{"code": "prefilter_rejected", "symbol": "1103.TW",
                              "reasons": [{"code": "low_liquidity"}]},
                             {"code": "prefilter_stale_data", "symbol": "1105.TW",
                              "reasons": ["stale_core_data"]}])
    data = client.get(READ).json()
    assert data["formal_published"] and data["formal_run_id"] == formal.id
    review = data["evening_review"]
    retained, = review["retained"]
    assert retained["formal_rank"] == 2 and retained["formal_score"] == 78 and retained["margin_crowding"]
    assert [r["symbol"] for r in review["newly_promoted"]] == ["1106.TW"]
    dropped = {r["symbol"]: r["reason"] for r in review["dropped"]}
    assert dropped["1102.TW"] == "融資偏擁擠剔除"
    assert "成交金額" in dropped["1103.TW"] and "排序" in dropped["1104.TW"]
    assert "過舊" in dropped["1105.TW"]
    publish(db, day=DAY + timedelta(days=1))
    assert client.get(READ).json()["status"] == "none"
    assert client.get(READ, params=BODY).json()["evening_review"] == review
    assert client.get(READ, params={"market": "US"}).json()["status"] == "none"
