from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ai_stock_sentinel.api import app
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.daily_radar.jobs import create_job
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.db.models import (
    DailyRadarPreparedRun, DailyRadarRun, Phase1AvwapSnapshot, RadarJobWork, RadarWorkItem, SharedBackgroundContext, TaiwanDailyBar,
    TaiwanInstitutionalFlow, TaiwanInstitutionalReportSnapshot, User, UserWatchlist,
)
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.phase1_avwap.repository import upsert_phase1_avwap_snapshot
from test_radar_jobs import db


DAY = date(2026, 12, 14)
SYMBOL = "2330.TW"


@pytest.fixture
def client(db, monkeypatch):
    db.add_all([User(id=i, google_sub=str(i), email=f"{i}@example.com") for i in (1, 2)])
    db.commit()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: db.get(User, 1))
    return TestClient(app)


@pytest.mark.parametrize("method,path", [("GET", "/sentinel"), ("POST", "/sentinel"),
                                         ("DELETE", "/sentinel/2330.TW")])
def test_requires_login(db, monkeypatch, method, path):
    # Other API suites can leave a fake user on the shared FastAPI app.
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    assert TestClient(app).request(method, path, json={"symbol": SYMBOL}).status_code in (401, 403)


def test_crud_is_ordered_idempotent_and_private(client, db, monkeypatch):
    assert client.get("/sentinel").json() == {"items": [], "count": 0, "max_symbols": 20, "as_of_date": None}
    invalid = client.post("/sentinel", json={"symbol": "AAPL"})
    assert invalid.status_code == 422 and "台灣" in invalid.json()["detail"]
    first = client.post("/sentinel", json={"symbol": " 6488.two "})
    assert first.status_code == 201 and first.json()["symbol"] == "6488.TWO"
    assert first.json()["status"] == "data_gap" and first.json()["created_at"]
    assert client.post("/sentinel", json={"symbol": SYMBOL}).status_code == 201
    repeat = client.post("/sentinel", json={"symbol": "6488.TWO"})
    assert repeat.status_code == 200 and repeat.json() == first.json()
    assert [item["symbol"] for item in client.get("/sentinel").json()["items"]] == ["6488.TWO", SYMBOL]

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: db.get(User, 2))
    assert client.get("/sentinel").json()["count"] == 0
    assert client.delete("/sentinel/2330.tw").status_code == 404
    assert client.post("/sentinel", json={"symbol": SYMBOL}).status_code == 201
    removed = client.delete("/sentinel/2330.tw")
    assert removed.status_code == 200 and removed.json() == {"symbol": SYMBOL, "deleted": True}
    assert client.get("/sentinel").json()["items"] == []
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: db.get(User, 1))
    assert client.get("/sentinel").json()["count"] == 2


def test_legacy_pins_share_one_taiwan_slot_and_delete_only_owned_variants(client, db):
    db.add_all([
        UserWatchlist(user_id=1, symbol="6488.two", sort_order=2),
        UserWatchlist(user_id=1, symbol="AAPL", sort_order=80),
        UserWatchlist(user_id=2, symbol="6488.TWO"),
        bar(symbol="6488.TWO", close=123),
    ])
    db.commit()
    listing = client.get("/sentinel").json()
    assert listing["count"] == 1
    first, = listing["items"]
    assert (first["symbol"], first["close"], first["sort_order"]) == ("6488.TWO", 123, 2)
    repeat = client.post("/sentinel", json={"symbol": "6488.TWO"})
    assert repeat.status_code == 200 and repeat.json() == first
    owned = select(UserWatchlist.symbol).where(UserWatchlist.user_id == 1)
    assert sorted(db.scalars(owned)) == ["6488.two", "AAPL"]

    db.add(UserWatchlist(user_id=1, symbol=" 6488.TWO ", sort_order=3))
    db.commit()
    assert client.get("/sentinel").json() == listing
    db.add_all(UserWatchlist(user_id=1, symbol=f"{i}.TW") for i in range(1000, 1018))
    db.commit()
    assert client.post("/sentinel", json={"symbol": SYMBOL}).status_code == 201
    assert client.get("/sentinel").json()["count"] == 20
    assert client.post("/sentinel", json={"symbol": "2454.TW"}).status_code == 409
    removed = client.delete("/sentinel/6488.TWO")
    assert removed.status_code == 200 and removed.json() == {"symbol": "6488.TWO", "deleted": True}
    assert client.delete("/sentinel/6488.two").status_code == 404
    assert client.delete("/sentinel/AAPL").status_code == 404
    assert set(db.scalars(owned)) == {"AAPL", SYMBOL, *(f"{i}.TW" for i in range(1000, 1018))}
    assert db.scalars(select(UserWatchlist.symbol).where(UserWatchlist.user_id == 2)).all() == ["6488.TWO"]


def test_limit_is_per_user_and_duplicates_at_capacity_succeed(client, db):
    db.add_all(UserWatchlist(user_id=1, symbol=f"{i}.TW", sort_order=i) for i in range(1000, 1019))
    db.add(UserWatchlist(user_id=2, symbol=SYMBOL))
    db.commit()
    added = client.post("/sentinel", json={"symbol": SYMBOL})
    assert added.status_code == 201 and added.json()["sort_order"] == 1019
    assert client.post("/sentinel", json={"symbol": SYMBOL}).status_code == 200
    overflow = client.post("/sentinel", json={"symbol": "2454.TW"})
    assert overflow.status_code == 409
    assert overflow.json() == {"code": "SENTINEL_LIMIT_REACHED", "message": "最多只能釘選 20 檔標的，請先移除既有釘選再新增。"}
    assert client.get("/sentinel").json()["count"] == 20


@pytest.mark.parametrize("second,statuses", [("2454.TW", [201, 409]), (SYMBOL, [200, 201])])
def test_concurrent_last_slot_is_serialized_per_user(client, db, monkeypatch, second, statuses):
    db.add_all(UserWatchlist(user_id=1, symbol=f"{i}.TW") for i in range(1000, 1019))
    db.commit()
    engine = db.get_bind()
    start = Barrier(2, timeout=10)

    def session():
        with Session(engine) as request_db:
            yield request_db

    def post(symbol):
        start.wait()
        return TestClient(app).post("/sentinel", json={"symbol": symbol}).status_code

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id=1))
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(post, (SYMBOL, second))) == statuses
    assert client.get("/sentinel").json()["count"] == 20


def bar(offset=0, *, symbol=SYMBOL, close=100, volume=10000, final=True, name=None):
    return TaiwanDailyBar(
        trade_date=DAY - timedelta(days=offset), symbol=symbol, market=symbol.split(".")[1],
        name=name, open=close, high=close, low=close, close=close, volume=volume,
        dataset=DEFAULT_MARKET_BAR_DATASET, source_provider="official", source_dataset="fixture", is_final=final,
    )


def flow(db, net):
    report = TaiwanInstitutionalReportSnapshot(market="TW", trade_date=DAY, dataset="taiwan_institutional_flow",
        status="completed", source_provider="fixture", source_dataset="fixture", payload_hash="hash", row_count=1)
    db.add(report)
    db.flush()
    db.add(TaiwanInstitutionalFlow(snapshot_id=report.id, symbol=SYMBOL, market="TW", trade_date=DAY,
        name="台積電", dataset=report.dataset, foreign_net_shares=net, investment_trust_net_shares=0,
        dealer_net_shares=0, total_net_shares=net))


def evaluate(db, day=DAY):
    from ai_stock_sentinel.sentinel.evaluator import evaluate_sentinel_symbols

    db.flush()
    return evaluate_sentinel_symbols(db, symbols=[SYMBOL], as_of_date=day)[SYMBOL]


def test_date_falls_back_to_public_tw_run_and_never_carries_a_stale_close(client, db):
    db.add_all([DailyRadarRun(market=market, status=status, run_date=DAY + timedelta(days=i))
                for i, (market, status) in enumerate([("TW", "completed"), ("TW", "failed"), ("US", "completed")])])
    db.commit()
    assert client.post("/sentinel", json={"symbol": SYMBOL}).json()["as_of_date"] == str(DAY)
    db.add_all([bar(2), bar(0, final=False), bar(1, symbol="6488.TWO")])
    db.commit()
    listing = client.get("/sentinel").json()
    item, = listing["items"]
    assert listing["as_of_date"] == item["as_of_date"] == str(DAY - timedelta(days=1))
    assert item["status"] == "data_gap" and item["alerts"] == []
    assert item["avwap_freshness"] == "missing" and item["avwap_anchors"] == []
    undated = evaluate(db, None)
    assert undated["status"] == "data_gap" and undated["alerts"] == []
    for key in ("close", "previous_close", "change_pct", "ma20", "volume", "institutional_net_shares",
                "institutional_sell_volume_pct"):
        assert item[key] is None
        assert undated[key] is None


@pytest.mark.parametrize("gap", [None, 1, 10])
def test_ma20_and_previous_close_require_contiguous_market_days(db, gap):
    db.add_all(bar(i, close=95 if not i else 100) for i in range(24) if i != gap)
    if gap:
        db.add(bar(gap, symbol="6488.TWO"))
    item = evaluate(db)
    assert item["close"] == 95
    assert item["previous_close"] == (None if gap == 1 else 100)
    assert item["change_pct"] == (None if gap == 1 else -5.0)
    if gap:
        assert item["ma20"] is None and item["status"] == "data_gap"
    else:
        assert item["ma20"] == 99.75
        assert [alert["code"] for alert in item["alerts"]] == ["below_ma20"]


@pytest.mark.parametrize("key,price,freshness,broken", [
    ("swing_low_60d", 101, "fresh", True), ("high_volume_60d", 110, "fresh", True),
    ("swing_low_60d", 100, "fresh", False), ("breakout_20d", 110, "fresh", False),
    ("high_volume_60d", 101, "stale", False), ("swing_low_60d", "NaN", "fresh", False),
    ("high_volume_60d", -1, "fresh", False),
])
def test_only_fresh_positive_support_anchors_can_break(db, key, price, freshness, broken):
    db.add(bar())
    upsert_phase1_avwap_snapshot(db, symbol=SYMBOL, data_date=DAY, freshness=freshness,
        payload={"anchors": {key: {"available": True, "avwap": price, "anchor_date": str(DAY)}}})
    item = evaluate(db)
    assert item["avwap_freshness"] == ("fresh" if freshness == "fresh" else "missing")
    assert [alert["code"] for alert in item["alerts"]] == ([f"below_avwap_{key}"] if broken else [])
    if broken or price == 100:
        anchor, = item["avwap_anchors"]
        assert anchor["anchor_date"] == str(DAY) and anchor["broken"] is broken
    else:
        assert item["avwap_anchors"] == []


@pytest.mark.parametrize("net,volume,pct,trigger", [
    (-500, 10000, 5, True), (-490, 10000, 4.9, False), (-500, 10001, 5, False),
    (0, 10000, None, False), (-500, 0, None, False),
])
def test_selling_threshold_compares_shares_before_rounding(db, net, volume, pct, trigger):
    db.add(bar(volume=volume))
    flow(db, net)
    item = evaluate(db)
    assert item["name"] == "台積電"
    assert item["institutional_net_shares"] == (net if volume else None)
    assert item["institutional_sell_volume_pct"] == pct
    assert [a["code"] for a in item["alerts"]] == (["institutional_net_selling"] if trigger else [])


def test_api_combines_all_reasons_and_batches_wave_one_signals(db, client, monkeypatch):
    from ai_stock_sentinel.sentinel import evaluator

    db.add_all([UserWatchlist(user_id=1, symbol=SYMBOL), UserWatchlist(user_id=1, symbol="6488.TWO")])
    db.add_all(bar(i, close=95 if i == 0 else 100, name="當日名稱") for i in range(21))
    flow(db, -550)
    upsert_phase1_avwap_snapshot(db, symbol=SYMBOL, data_date=DAY, payload={"anchors": {
        k: {"available": True, "avwap": 105} for k in ("swing_low_60d", "high_volume_60d", "breakout_20d")
    }})
    db.commit()
    calls = []

    def signals(session, *, symbols, run_date, close_by_symbol, **kwargs):
        calls.append((list(symbols), run_date, close_by_symbol))
        return {SYMBOL: {"fundamental": {"is_loss_making": True},
                         "active_etf": {"freshness": "fresh", "active_sell_fund_count": 2, "active_buy_fund_count": 0}}}

    monkeypatch.setattr(evaluator, "build_local_selection_signals", signals)
    item, gap = client.get("/sentinel").json()["items"]
    assert calls == [([SYMBOL, "6488.TWO"], DAY, {SYMBOL: 95, "6488.TWO": None})]
    assert gap["status"] == "data_gap"
    assert item["status"] == "alert" and item["name"] == "當日名稱"
    assert [a["code"] for a in item["alerts"]] == ["below_ma20", "below_avwap_swing_low_60d",
        "below_avwap_high_volume_60d", "institutional_net_selling", "red_flag_loss_making",
        "red_flag_active_etf_sync_sell"]
    assert [a["severity"] for a in item["alerts"]] == ["critical"] * 5 + ["warning"]
    assert [f["severity"] for f in item["red_flags"]] == ["veto", "warning"]


@pytest.mark.parametrize("missing", [None, "ma20", "avwap", "support", "flow", "signals"])
def test_watch_requires_all_checks_and_digest_distinguishes_gaps(db, monkeypatch, missing):
    from ai_stock_sentinel.daily_radar.discord_digest import build_sentinel_digest, build_sentinel_digest_payload
    from ai_stock_sentinel.sentinel import evaluator

    db.add_all(bar(i) for i in range(19 if missing == "ma20" else 20))
    if missing != "flow":
        flow(db, 0)
    if missing != "avwap":
        upsert_phase1_avwap_snapshot(db, symbol=SYMBOL, data_date=DAY,
            payload={"anchors": {"swing_low_60d": {"available": missing != "support", "avwap": 98}}})
    if missing == "signals":
        monkeypatch.setattr(evaluator, "build_local_selection_signals", Mock(side_effect=RuntimeError("offline")))
    item = evaluate(db)
    assert item["alerts"] == []
    assert item["status"] == ("data_gap" if missing else "watch")
    content = build_sentinel_digest(db, run_date=DAY, owner_symbols=[SYMBOL])
    payload = build_sentinel_digest_payload(db, run_date=DAY, owner_symbols=[SYMBOL])
    assert payload["username"] == "🚨 釘選哨兵警報"
    card, = payload["embeds"]
    assert card["color"] == 0x10B981 and "追蹤 1 檔｜觸發 0 檔" in card["title"]
    assert card["fields"][0]["value"] in content
    assert (SYMBOL in card.get("description", "")) == bool(missing)
    assert "均守住" not in content
    if missing:
        assert "今日釘選 1 檔皆有核心盤後資料待補，尚未完成防守檢查。" in content
        assert f"資料待補：{SYMBOL}" in content
    else:
        assert "今日釘選 1 檔皆未觸發 MA20、關鍵支撐 AVWAP、法人重賣或排雷警報。" in content
        mixed = build_sentinel_digest(db, run_date=DAY, owner_symbols=[SYMBOL, "6488.TWO"])
        assert "目前可用資料未觸發風險警報（尚有部分標的資料待補）。" in mixed
        assert "資料待補：6488.TWO" in mixed and "皆未觸發" not in mixed


def test_optional_signal_query_failure_keeps_prices_and_session_usable(db, monkeypatch):
    from ai_stock_sentinel.sentinel import evaluator

    db.add_all(bar(i, close=100 if i == 0 else 105) for i in range(20))

    def unavailable(session, **kwargs):
        session.execute(text("SELECT 1 FROM missing_optional_table"))

    monkeypatch.setattr(evaluator, "build_local_selection_signals", unavailable)
    item = evaluate(db)
    assert item["close"] == 100 and item["status"] == "alert"
    assert [alert["code"] for alert in item["alerts"]] == ["below_ma20"]
    assert db.scalar(select(TaiwanDailyBar.symbol)) == SYMBOL


@pytest.mark.parametrize("disposal", [False, True])
def test_official_event_alerts_share_local_flags_and_prioritize_disposal(db, disposal):
    for kind, payload in [
        ("market_surveillance", {
            "disposals": [dict(announce_date=str(DAY), start_date=str(DAY), end_date=str(DAY))] if disposal else [],
            "attentions": [dict(notice_date=str(DAY), reason="波動")],
        }),
        ("upcoming_ex_rights", {"events": [dict(ex_date=str(DAY), rights_type="息")]}),
    ]:
        db.add(SharedBackgroundContext(
            symbol=SYMBOL, context_type=kind, applicable_consumers=["*"], as_of_date=DAY,
            freshness="fresh", source={}, replay_key=kind, payload=payload,
        ))
    item = evaluate(db)
    assert item["status"] == "alert"
    assert [(alert["code"], alert["severity"]) for alert in item["alerts"]] == [
        ("red_flag_disposal_stock", "critical") if disposal else ("red_flag_attention_stock", "warning"),
        ("red_flag_upcoming_ex_dividend_10d", "warning"),
    ]


def test_local_revenue_veto_takes_precedence_over_missing_close(db):
    db.add(SharedBackgroundContext(
        symbol=SYMBOL, context_type="monthly_revenue", applicable_consumers=["daily_radar"],
        as_of_date=DAY, freshness="fresh", source={}, replay_key="november",
        payload={"revenue_ym": "2026-11", "yoy_pct": -20, "data_dates": [str(DAY)]},
    ))
    item = evaluate(db)
    assert item["close"] is None and item["status"] == "alert"
    alert, = item["alerts"]
    assert alert["code"] == "red_flag_revenue_severe_contraction" and alert["severity"] == "critical"


def test_durable_sentinel_work_is_optional_and_limited_to_avwap(db, client, monkeypatch):
    from ai_stock_sentinel.daily_radar.jobs import reconcile_job
    from ai_stock_sentinel.daily_radar.work_executor import _execute_claim
    from ai_stock_sentinel.daily_radar.work_queue import claim_work
    from ai_stock_sentinel.phase1_avwap import provider

    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", "true")
    remote = Mock(side_effect=AssertionError("unexpected remote provider"))
    monkeypatch.setattr(provider, "TwseDailyPriceProvider", remote)
    db.add_all([DailyRadarPreparedRun(run_date=DAY, market="TW", selected_symbols=[SYMBOL], universe=[], symbol_count=1),
                Phase1AvwapSnapshot(symbol=SYMBOL, data_date=DAY, freshness="fresh", payload={}),
                UserWatchlist(user_id=1, symbol=SYMBOL),
                UserWatchlist(user_id=1, symbol="6488.TWO"), UserWatchlist(user_id=2, symbol="6488.TWO")])
    db.commit()
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    job = create_job(db, run_date=DAY, lanes=["publication", "auxiliary"], now=now)
    work = db.execute(select(RadarWorkItem, RadarJobWork.required).join(RadarJobWork)).all()
    assert [(w.stage, w.lane, required) for w, required in work if w.scope.get("symbol") == "6488.TWO"] == [
        ("avwap", "auxiliary", False)]
    assert {w.stage for w, _ in work if w.scope.get("symbol") == SYMBOL} == {"ohlcv", "lending", "full-margin", "avwap"}
    avwap = {w.scope["symbol"]: w for w, _ in work if w.stage == "avwap"}
    assert "archive_only" not in avwap[SYMBOL].scope
    pin = avwap["6488.TWO"]
    assert pin.scope["archive_only"] is True
    for w, _ in work:
        if w.stage in {"market-session", "institutional", "market-bars", "prepare"}:
            w.state, w.retry_at = "ready", None
        if w.stage == "scoring":
            assert pin.work_key not in w.dependencies
    db.commit()
    reconcile_job(db, job.id, now=now)
    claim = claim_work(db, work_id=pin.id, now=now)
    db.commit()
    assert claim is not None
    assert _execute_claim(db, claim, None, now) == "terminal"
    remote.assert_not_called()
    assert pin.reason == "daily_price_history_unavailable" and pin.retry_at is None
    snapshot = db.scalar(select(Phase1AvwapSnapshot).where(Phase1AvwapSnapshot.symbol == "6488.TWO"))
    assert snapshot.freshness == "missing" and snapshot.missing_reason == pin.reason
    assert db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == "provider-gate")) is None
    step = db.scalar(select(DailyRadarPreparedRun)).step_statuses["refresh-avwap"]
    assert step["status"] == "completed" and step["missing_symbols"] == []
