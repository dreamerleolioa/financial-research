from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.router import router
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarRun, SharedBackgroundContext, StockRawData, TaiwanDailyBar,
    TaiwanInstitutionalFlow, TaiwanInstitutionalReportSnapshot, User, UserWatchlist,
)
from ai_stock_sentinel.db.session import get_db
from test_radar_jobs import db


DAY = date(2026, 12, 14)
URL = "https://discord.com/api/webhooks/123/private-token"
PATH = "/internal/daily-radar/notify-discord"
BODY = {"run_date": DAY.isoformat()}


def units(value):
    return len(value.encode("utf-16-le")) // 2


def check_limits(payload):
    assert 0 < units(payload["username"]) <= 80
    total = 0
    for card in payload["embeds"]:
        assert 0 < units(card["title"]) <= 256
        assert units(card.get("description", "")) <= 4096
        total += units(card["title"]) + units(card.get("description", ""))
        total += units(card.get("footer", {}).get("text", ""))
        for field in card.get("fields", []):
            assert 0 < units(field["name"]) <= 256
            assert field["value"].strip() and units(field["value"]) <= 1024
            total += units(field["name"]) + units(field["value"])
    assert total <= 6000


def check_card(payload, username, color, title):
    check_limits(payload)
    assert payload["username"] == username
    card, = payload["embeds"]
    assert card["color"] == color and card["title"] == title
    assert card["fields"] and not any(f.get("inline") for f in card["fields"])
    return card


@pytest.fixture(autouse=True)
def clear_sentinel_env(monkeypatch):
    for name in ("OWNER_USER_ID", "OWNER_EMAIL", "WEBHOOK_URL"):
        monkeypatch.delenv(f"DISCORD_SENTINEL_{name}", raising=False)


def public_only(status, run_id):
    return {"status": status, "run_id": run_id,
            "sentinel": {"status": "skipped", "reason": "sentinel_owner_not_configured"}}


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "internal")
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, headers={"Authorization": "Bearer internal"})


def candidate(code, score=70, *, repeat="repeat", close=100, indicators=None, shadow=False, **kwargs):
    return DailyRadarCandidate(
        symbol=f"{code}.TW", name=f"公司{code}", observation_score=score, repeat_status=repeat,
        primary_bucket="support_retest", explanation="", selection_status="shadow" if shadow else "selected",
        shadow_cohort="comparable" if shadow else None,
        input_snapshot={"ohlcv": {"close": close, "previous_close": 99}, "indicators": indicators or {},
                        "market_context": {"regime": "constructive", "pct_above_ma20": 62.5}},
        **kwargs,
    )


def publish(db, *rows, day=DAY, status="completed", market="TW", errors=None):
    run = DailyRadarRun(run_date=day, market=market, status=status, candidates=list(rows), errors=errors,
                        candidate_count=sum(c.selection_status == "selected" for c in rows))
    db.add(run)
    db.commit()
    return run


def test_focus_prioritizes_new_and_upgraded_and_limits_each_section(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    publish(db, *(candidate(i) for i in range(1000, 1010)), day=DAY - timedelta(days=3))
    rows = [candidate(i, 100-i+1000, indicators={"ma20": 98}) for i in range(1000, 1006)]
    rows += [candidate(1006, 20, repeat="new", indicators={"support_level": 95}, risk_labels=["overextended"]),
             candidate(1007, 30, repeat="upgraded"), candidate(1008, 101, shadow=True)]
    result = build_digest(db, publish(db, *rows))
    focus = result.split("近 5 日轉強突破")[0]
    assert str(DAY) in focus and "趨勢偏強" in focus and "入選 8" in focus and "62.5%" in focus
    assert focus.count("公司") == 5
    assert focus.index("1007") < focus.index("1006") < focus.index("1000")
    assert "1003" not in focus and "1008" not in focus
    assert all(word in focus for word in ["支撐回測", "收盤 100", "MA20 98", "前低 95", "短線過熱"])
    assert "1007" in result.split("近 5 日轉強突破")[1] and "升級" in result


@pytest.mark.parametrize("ratio, expected", [(0.314, "31.4%"), (0, "0%"), (None, "62.5%")])
def test_digest_reads_nested_market_breadth_before_legacy_percent(db, ratio, expected):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    row = candidate(1000)
    row.input_snapshot["market_context"].update(
        breadth={"freshness": "fresh", "all": {"pct_above_ma20": ratio}},
        otc_market={"freshness": "fresh", "regime": "risk_off"},
        index_breadth_divergence=True,
    )
    digest = build_digest(db, publish(db, row))
    assert f"站上 MA20 {expected}" in digest
    assert "櫃買 風險偏高" in digest and "指數與廣度背離" in digest


def test_tracking_uses_prior_five_public_dates_latest_revision_top_ten_and_today_only(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    for days in (3, 4, 5, 6):
        publish(db, day=DAY - timedelta(days=days))
    publish(db, candidate(1011), day=DAY - timedelta(days=7))
    publish(db, *(candidate(i, 90 - i + 1000) for i in range(1000, 1011)),
            candidate(1012, 100, shadow=True), day=DAY - timedelta(days=7))
    publish(db, candidate(1013), day=DAY - timedelta(days=8))
    publish(db, candidate(1014), market="US", day=DAY - timedelta(days=1))
    publish(db, candidate(1015), day=DAY - timedelta(days=2))
    publish(db, day=DAY - timedelta(days=2), status="invalidated")
    publish(db, candidate(1016), day=DAY + timedelta(days=1))
    db.add(StockRawData(symbol="1004.TW", record_date=DAY, raw_data_is_final=True, technical={
        "ohlcv": {"close": 98, "previous_close": 101},
        "data_dates": {k: str(DAY) for k in ("ohlcv", "technical_indicators", "technical_profile")}}))
    db.add(StockRawData(symbol="1005.TW", record_date=DAY, raw_data_is_final=True, technical={
        "ohlcv": {"close": 50}, "indicators": {"ma20": 99}, "data_dates": {"ohlcv": "2026-12-15"}}))
    db.add(StockRawData(symbol="1006.TW", record_date=DAY, raw_data_is_final=False, technical={
        "ohlcv": {"close": 50}, "indicators": {"ma20": 99}}))
    run = publish(db,
        candidate(1000, indicators={"resistance_level": 99, "volume_ratio": 1.2}),
        candidate(1001, indicators={"ma20": 101}, shadow=True),
        candidate(1002, indicators={"prior_high_20d": 99, "volume_ratio": 1.19}),
        candidate(1007, indicators={"prior_high_20d": 100, "volume_ratio": 2}),
        candidate(1008, indicators={"prior_high_20d": 99, "volume_ratio": 2}),
        candidate(1009, shadow=True, prefilter_status="rejected", prefilter_reasons=[{"code": "margin_risk"}]),
        *(candidate(i, repeat="upgraded") for i in range(1010, 1017)),
        errors=[{"code": "prefilter_rejected", "symbol": "1003.TW", "reasons": ["weak_structure"]}])
    tracking = build_digest(db, run).split("近 5 日轉強突破")[1]
    strong, weak = tracking.split("轉弱")
    assert "1000" in strong and "1008" in strong and "突破" in strong
    assert all(word in weak for word in ("1001", "MA20", "1003", "結構偏弱", "1004", "退榜", "1009", "融資風險"))
    assert all(str(i) not in tracking for i in [1002, 1005, 1006, 1007, *range(1010, 1017)])


def _tracking_bars(code, *, close=95, opening=94, volume=1320):
    days = [DAY - timedelta(days=i) for i in range(32) if (DAY - timedelta(days=i)).weekday() < 5]
    return [TaiwanDailyBar(
        symbol=f"{code}.TW", market="TW", trade_date=day,
        open=opening if i == 0 else 100, close=close if i == 0 else 100,
        high=max(close, opening) if i == 0 else (103 if i == 20 else 101),
        low=min(close, opening) if i == 0 else 99, volume=volume if i == 0 else (3000 if i == 20 else 1000),
        dataset="taiwan_market_daily_ohlcv", source_provider="official", source_dataset="fixture", is_final=True,
    ) for i, day in enumerate(days[:21])]


def test_former_leaders_use_final_market_bars_for_ma20_and_breakout_without_raw_data(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    weak = _tracking_bars(2454)
    strong = _tracking_bars(2330, close=105, opening=104)
    publish(db, candidate(2454), candidate(2330), day=weak[1].trade_date)
    future = _tracking_bars(2454, close=200)[0]
    future.trade_date = DAY + timedelta(days=1)
    db.add_all([*weak, *strong, future])
    tracking = build_digest(db, publish(db)).split("近 5 日轉強突破")[1]
    assert "2454.TW 公司2454｜跌破 MA20 99.75" in tracking
    assert "2330.TW 公司2330｜帶量突破前高 103（量比 1.20）" in tracking


def test_stale_raw_falls_back_to_official_previous_close_when_still_above_ma20(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    bars = _tracking_bars(2454, close=104, opening=103)
    bars[1].close = bars[1].high = 105
    publish(db, candidate(2454), day=bars[1].trade_date)
    db.add_all(bars)
    db.add(StockRawData(symbol="2454.TW", record_date=DAY, raw_data_is_final=True, technical={
        "ohlcv": {"close": 100}, "indicators": {"ma20": 102},
        "data_dates": {k: str(bars[1].trade_date) for k in ("ohlcv", "technical_indicators", "technical_profile")}}))
    tracking = build_digest(db, publish(db)).split("近 5 日轉強突破")[1]
    assert "2454.TW 公司2454｜退榜且收低" in tracking


@pytest.mark.parametrize("defect", [
    "short", "gap", "unfinalized", "wrong_dataset", "jump", "volume", "nonfinite_volume", "close",
])
def test_incomplete_or_discontinuous_archive_keeps_only_daily_tracking(db, defect):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    bars = _tracking_bars(2454, opening=96)
    publish(db, candidate(2454), day=bars[1].trade_date)
    if defect == "short":
        bars.pop()
    elif defect == "gap":
        db.add(_tracking_bars(2330)[10])
        bars[10].trade_date = bars[-1].trade_date - timedelta(days=1)
    elif defect == "unfinalized":
        bars[10].is_final = False
    elif defect == "wrong_dataset":
        bars[10].dataset = "other"
    elif defect == "jump":
        bars[-1].close = 80  # 80 -> 100 is exactly +25%
    elif defect == "volume":
        bars[10].volume = -1
    elif defect == "nonfinite_volume":
        bars[10].volume = float("inf")
    elif defect == "close":
        bars[10].close = 0
    db.add_all(bars)
    tracking = build_digest(db, publish(db)).split("近 5 日轉強突破")[1]
    assert "2454.TW 公司2454｜退榜且收黑" in tracking
    assert "MA20" not in tracking and "突破前高" not in tracking


def test_archive_never_replaces_fresh_raw_or_confirms_breakout_with_zero_prior_volume(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    bars = _tracking_bars(2454, close=105, opening=104)
    for bar in bars[1:]:
        bar.volume = 0
    publish(db, candidate(2330), candidate(2454), day=bars[1].trade_date)
    db.add_all([*bars, *_tracking_bars(2330)])
    db.add(StockRawData(symbol="2330.TW", record_date=DAY, raw_data_is_final=True, technical={
        "ohlcv": {"close": 105, "previous_close": 100}, "indicators": {"ma20": 95},
        "data_dates": {k: str(DAY) for k in ("ohlcv", "technical_indicators", "technical_profile")}}))
    assert "公司" not in build_digest(db, publish(db)).split("近 5 日轉強突破")[1]


def test_official_daily_net_selling_uses_final_volume_and_previous_flow(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    friday = DAY - timedelta(days=3)
    publish(db, candidate(2330), candidate(2331), day=friday)
    for day, net in [(friday, 100), (DAY, -500)]:
        report = TaiwanInstitutionalReportSnapshot(market="TW", trade_date=day, dataset="taiwan_institutional_flow",
            status="completed", source_provider="fixture", source_dataset="fixture", payload_hash="hash", row_count=2)
        db.add(report)
        db.flush()
        for code in (2330, 2331):
            db.add(TaiwanInstitutionalFlow(snapshot_id=report.id, symbol=f"{code}.TW", market="TW", trade_date=day,
                dataset=report.dataset, foreign_net_shares=net, investment_trust_net_shares=0, dealer_net_shares=0,
                total_net_shares=net))
    for code, volume in [(2330, 10000), (2331, 10001)]:
        db.add(TaiwanDailyBar(symbol=f"{code}.TW", market="TW", trade_date=DAY, open=99, high=100, low=98,
            close=100, volume=volume, dataset="taiwan_market_daily_ohlcv", source_provider="fixture",
            source_dataset="fixture", is_final=True))
    tracking = build_digest(db, publish(db)).split("近 5 日轉強突破")[1]
    assert "2330" in tracking and "法人轉賣" in tracking and "2331" not in tracking


def test_missing_or_mismatched_prices_cannot_create_signals(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    publish(db, candidate(2330), candidate(2331), candidate(2332), day=DAY - timedelta(days=3))
    run = publish(db, candidate(2330, indicators={"ma20": 110}, data_dates={"ohlcv": "2026-12-15"}),
                  candidate(2331, indicators={"prior_high_20d": 90, "volume_ratio": 2},
                            data_dates={"technical_indicators": "2026-12-11"}),
                  candidate(2332, close=None, indicators={"ma20": 99}))
    content = build_digest(db, run)
    assert "收盤 0" not in content
    assert "公司" not in content.split("近 5 日轉強突破")[1]


def test_long_fields_cannot_crowd_out_tracking_or_exceed_discord_limit(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest

    for days, start in [(3, 1000), (4, 1010)]:
        publish(db, *(candidate(i) for i in range(start, start + 10)), day=DAY - timedelta(days=days))
    rows = [candidate(i, repeat="upgraded" if i < 1010 else "repeat",
                      indicators={"ma20": 101 if i >= 1010 else 99}, risk_labels=["X" * 300] * 20)
            for i in range(1000, 1020)]
    for row in rows:
        row.name = "🌟" * 100
    result = build_digest(db, publish(db, *rows))
    assert len(result.encode("utf-16-le")) <= 4000
    assert result.count("升級") == 5 and result.count("跌破 MA20") == 5


def _early_snapshot(db, *, day=DAY):
    db.add(SharedBackgroundContext(
        symbol="__MARKET_TW__", context_type="daily_radar_early_flash", freshness="fresh",
        applicable_consumers=["daily_radar", "*"], source={}, as_of_date=day,
        replay_key=f"daily_radar_early_flash:TW:{day}",
        payload={
            "market_overview": {"TW": {"pct_above_ma20": .625}, "TWO": {"pct_above_ma20": None}},
            "candidates": [
                dict(symbol=f"{code}.TW", name="公司" + "🌟" * 80, primary_bucket="support_retest",
                     close=101, ma20=102, prior_low_20d=98, institutional_net_shares=200_000,
                     early_score=83, consecutive_buy_days=3, warnings=["注意股警示", "主動式 ETF 減持"])
                for code in range(1000, 1010)
            ],
        },
    ))
    db.commit()


def test_early_digest_uses_own_daily_receipt_and_never_follows_publication(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    path = "/internal/daily-radar/notify-early-discord"
    body = BODY | {"webhook_url": URL}
    sent = []
    monkeypatch.setattr(digest, "_send", lambda url, content: sent.append(content))
    assert client.post(path, json=body).json() == {"status": "skipped", "reason": "no_early_flash"}
    _early_snapshot(db)
    assert client.post(path, json=body | {"webhook_url": URL + "?invalid"}).json()["reason"] == "invalid_webhook_url"
    assert client.post(path, json=body).json()["status"] == "sent"
    assert client.post(path, json=body).json()["status"] == "already_sent"
    payload, = sent
    card = check_card(payload, "⚡ 16:45 盤後快報（初版）", 0xF59E0B,
                      f"⚡ {DAY} 台股 16:45 提前快報【初版・未含融資】")
    assert "僅依法人＋量價初篩，尚未經 21:30 融資覆核" in card["description"]
    assert card["footer"]["text"] == "僅供盤後初篩參考，正式名單請見 21:30 融資覆核定版"
    focus, = card["fields"]
    assert focus["name"] == "🔥 初版焦點 Top 5"
    assert "83 分" in focus["value"] and "200 張" in focus["value"]
    assert "⚠️ 注意股警示" in focus["value"]
    assert all(f"{i}. **{999+i}.TW 公司" in focus["value"] for i in range(1, 6))
    snapshot = digest.flash_snapshot(db, market="TW", run_date=DAY)
    message = digest.build_early_digest(snapshot, "TW")
    assert card["description"] in message and focus["value"] in message
    assert len(message.encode("utf-16-le")) <= 4000
    assert "62.5%" in message and "櫃買" in message and "資料不足" in message
    assert "1004.TW" in message and "1005.TW" not in message
    assert all(x in message for x in ("公司", "支撐回測", "收盤 101", "前低 98", "注意股警示", "法人"))
    receipt = db.scalars(select(SharedBackgroundContext).where(
        SharedBackgroundContext.context_type == "discord_radar_early_digest")).one()
    assert receipt.replay_key == f"discord_early_digest:TW:{DAY}"
    assert client.post(path, json=body | {"force": True}).json()["status"] == "sent"
    publish(db, candidate(1000))
    for force in (False, True):
        assert client.post(path, json=body | {"force": force}).json() == {
            "status": "skipped", "reason": "formal_run_already_published"}
    assert len(sent) == 2
    assert client.post(PATH, json=body).json()["status"] == "sent"
    review = sent[-1]["embeds"][0]["fields"][1]
    assert review["name"] == "🔍 21:30 融資覆核（對照 16:45 初版）"
    assert len(review["value"].splitlines()) == 3


def test_early_digest_rechecks_publication_after_waiting_for_receipt(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    _early_snapshot(db)
    deliver = digest._deliver_digest

    def publish_during_delivery(session, **kwargs):
        publish(session, candidate(1000))
        return deliver(session, **kwargs)

    monkeypatch.setattr(digest, "_deliver_digest", publish_during_delivery)
    monkeypatch.setattr(digest, "_send", lambda *_: pytest.fail("an evening run overtook the preview"))
    response = client.post("/internal/daily-radar/notify-early-discord", json=BODY | {"webhook_url": URL})
    assert response.json() == {"status": "skipped", "reason": "formal_run_already_published"}
    assert db.scalar(select(SharedBackgroundContext).where(
        SharedBackgroundContext.context_type == "discord_radar_early_digest")) is None


def test_evening_review_is_dated_and_preserves_both_recent_sections(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_digest, build_digest_payload

    _early_snapshot(db, day=DAY - timedelta(days=1))
    for days, start in [(3, 2000), (4, 2010)]:
        publish(db, *(candidate(i) for i in range(start, start + 10)), day=DAY - timedelta(days=days))
    rows = [candidate(i, repeat="upgraded" if i < 2010 else "repeat",
                      indicators={"ma20": 101 if i >= 2010 else 99}, risk_labels=["🌟" * 300] * 20)
            for i in range(2000, 2020)]
    for row in rows:
        row.name = "🌟" * 100
    run = publish(db, *rows, candidate(1000), candidate(1001, shadow=True, prefilter_status="rejected",
                  prefilter_reasons=[{"code": "margin_crowding"}]),
                  errors=[{"code": "prefilter_rejected", "symbol": "1002.TW", "reasons": ["low_liquidity"]}])
    assert "21:30 融資覆核" not in build_digest(db, run)
    _early_snapshot(db)
    result = build_digest(db, run)
    payload = build_digest_payload(db, run)
    check_limits(payload)
    focus, comparison, strong, weak = payload["embeds"][0]["fields"]
    assert all(f"{rank}. **" in focus["value"] for rank in range(1, 6))
    assert strong["value"].count("升級") == weak["value"].count("跌破 MA20") == 5
    review = comparison["value"]
    assert comparison["name"] == "🔍 21:30 融資覆核（對照 16:45 初版）" and review in result
    assert all(word in review for word in ("續留 1", "1000", "1001", "融資偏擁擠", "1002", "初篩", "新進", "2004"))
    assert len(result.encode("utf-16-le")) <= 4000
    assert result.count("升級") == 5 and result.count("跌破 MA20") == 5


def test_notify_requires_token_and_skips_without_webhook_or_published_run(client, db, monkeypatch):
    assert client.post(PATH, json=BODY, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.post(PATH, json={}).status_code == 422
    for value in ("", "   "):
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", value)
        response = client.post(PATH, json=BODY)
        assert response.status_code == 200
        assert response.json() == {"status": "skipped", "reason": "webhook_not_configured"}
    publish(db, status="running")
    publish(db, market="US")
    publish(db, day=DAY - timedelta(days=3))
    assert client.post(PATH, json=BODY | {"webhook_url": URL}).json() == {
        "status": "skipped", "reason": "no_published_run"}


@pytest.mark.parametrize("body", [{"webhook_url": URL}, BODY | {"webhook_url": [URL]}, [URL],
                                  {"sentinel_webhook_url": URL}, BODY | {"sentinel_webhook_url": [URL]}])
def test_validation_never_echoes_webhook_input(client, caplog, body):
    response = client.post(PATH, json=body)
    assert response.status_code == 422
    assert "private-token" not in response.text + caplog.text


@pytest.mark.parametrize("url", [
    URL.replace("https:", "http:"), URL.replace("discord.com", "discord.com.evil.test"),
    URL.replace("discord.com", "user@discord.com"), URL.replace("discord.com", "discord.com:5000"),
    URL.replace("123", "path"), URL + "?next=bad", URL + "/../bad", URL + "#bad", URL + "\nextra",
])
def test_invalid_webhooks_are_rejected_without_leaking_tokens(client, caplog, url):
    with caplog.at_level(logging.WARNING):
        response = client.post(PATH, json=BODY | {"webhook_url": url})
    assert response.status_code == 200
    assert response.json() == {"status": "skipped", "reason": "invalid_webhook_url"}
    assert caplog.records and "private-token" not in caplog.text + response.text


@pytest.mark.parametrize("force", [False, True])
def test_latest_stale_run_prevents_notification_even_after_completed_run(client, db, monkeypatch, force):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    monkeypatch.setattr(digest, "_send", lambda *_: pytest.fail("stale data must not be sent"))
    publish(db, candidate(2330))
    publish(db, status="stale_data")
    result = client.post(PATH, json=BODY | {"webhook_url": URL, "force": force}).json()
    assert result == {"status": "skipped", "reason": "no_published_run"}
    assert db.scalar(select(SharedBackgroundContext)) is None


def test_formal_card_keeps_market_warnings_at_top_and_translates_events(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    row = candidate(2330, 89, close=36.6666, indicators={"ma20": 37, "prior_low_20d": 34.567},
                    risk_labels=["market_weakness", "attention_stock", "upcoming_ex_dividend_10d",
                                 "disposal_stock", "future_unknown_code"])
    row.input_snapshot["market_context"]["regime"] = "risk_off"
    second = candidate(2454, 70, indicators={"ma20": 99.876, "prior_low_20d": 80},
                       score_breakdown={"risk_penalties": [{"rule_code": "risk_attention_stock"},
                                                           {"rule_code": "risk_upcoming_ex_dividend"}]})
    run = publish(db, row, second)
    sent = []
    monkeypatch.setattr(digest, "_send", lambda url, payload: sent.append(payload))
    assert client.post(PATH, json=BODY | {"webhook_url": URL}).json()["status"] == "sent"
    card = check_card(sent[0], "📡 盤後雷達（正式定版）", 0x0EA5E9,
                      f"📡 {DAY} 台股盤後雷達【21:30 正式定版】")
    assert len(card["description"].splitlines()) == 2 and "大盤 風險偏高" in card["description"]
    assert [f["name"] for f in card["fields"]] == [
        "🎯 今日焦點 Top 5", "📈 近 5 日轉強突破", "⚠️ 近 5 日轉弱警戒"]
    focus = card["fields"][0]["value"]
    first, detail, other, other_detail = [line for line in focus.splitlines() if line]
    assert first.startswith("1. **2330.TW 公司2330**") and "89 分" in first and "支撐回測" in first
    assert "收盤 36.67" in detail and "前低 34.57" in detail and "MA20 37" not in detail
    assert other.startswith("2. **2454.TW") and "MA20 99.88" in other_detail
    assert "處置股" in detail and focus.count("注意股") == focus.count("近 10 日除權息") == 2
    canonical = digest.build_digest(db, run)
    assert focus in canonical and "大盤偏弱" not in canonical and "_" not in canonical


def test_same_day_reruns_compare_only_the_latest_delivered_content(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    sent = []
    monkeypatch.setattr(digest, "_send", lambda url, content: sent.append(content))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    now = datetime(2026, 12, 14, 13, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(digest, "database_now", lambda db: now)
    run = publish(db, candidate(2330))
    first = run.id
    canonical = digest.build_digest(db, run)
    assert client.post(PATH, json=BODY).json() == public_only("sent", first)
    newer_same_id = publish(db, candidate(2330)).id
    assert client.post(PATH, json=BODY).json() == public_only("already_sent", newer_same_id)
    assert len(sent) == 1
    receipt, = db.scalars(select(SharedBackgroundContext)).all()
    assert receipt.payload == {"run_id": first, "content_sha256": hashlib.sha256(canonical.encode()).hexdigest()}

    # Equal delivery timestamps must still select the newer receipt by id.
    updated_run = publish(db, candidate(2331))
    changed = updated_run.id
    assert client.post(PATH, json=BODY).json() == public_only("sent", changed)
    assert len(sent) == 2 and "2331" in str(sent[-1])
    card = check_card(sent[-1], "🔄 盤後雷達（資料更新版）", 0x8B5CF6,
                      f"🔄 {DAY} 台股盤後雷達【資料更新重評】")
    assert "補發" in card["footer"]["text"]
    assert sent[-1] == digest.build_digest_payload(db, updated_run, is_update=True)
    updated_receipt = db.scalar(select(SharedBackgroundContext).where(
        SharedBackgroundContext.replay_key == f"discord_digest:TW:{DAY}:run-{changed}"))
    canonical = digest.build_digest(db, updated_run)
    assert updated_receipt.payload["content_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    identical = publish(db, candidate(2331)).id
    assert client.post(PATH, json=BODY).json() == public_only("already_sent", identical)
    assert len(sent) == 2
    reverted = publish(db, candidate(2330)).id
    assert client.post(PATH, json=BODY).json() == public_only("sent", reverted)
    assert len(sent) == 3 and sent[-1]["username"] == sent[1]["username"]
    assert sent[-1]["embeds"][0]["fields"] == sent[0]["embeds"][0]["fields"]
    same = publish(db, candidate(2330)).id
    assert client.post(PATH, json=BODY | {"force": True}).json() == public_only("sent", same)
    assert len(sent) == 4 and sent[-1] == sent[0]


def test_score_only_change_on_second_run_sends_update(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    sent = []
    monkeypatch.setattr(digest, "_send", lambda url, payload: sent.append(payload))
    for score in (70, 71):
        run = publish(db, candidate(2330, score))
        assert client.post(PATH, json=BODY | {"webhook_url": URL}).json() == public_only("sent", run.id)
    original, update = sent
    assert original["embeds"][0]["color"] == 0x0EA5E9
    card = check_card(update, "🔄 盤後雷達（資料更新版）", 0x8B5CF6,
                      f"🔄 {DAY} 台股盤後雷達【資料更新重評】")
    assert "71 分" in card["fields"][0]["value"]


def test_publication_receipt_is_per_run_and_force_is_explicit(client, db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    sent = []
    def send(url, content):
        assert not db.in_transaction()
        sent.append((url, content))

    monkeypatch.setattr(digest, "_send", send)
    publish(db, candidate(1234))
    latest = publish(db, candidate(2330)).id
    publish(db, status="failed")
    db.rollback()
    payload = BODY | {"webhook_url": URL}
    assert client.post(PATH, json=payload).json() == public_only("sent", latest)
    assert sent[0][0] == URL and "2330" in str(sent[0][1]) and "1234" not in str(sent[0][1])
    assert client.post(PATH, json=payload).json() == public_only("already_sent", latest)
    assert len(sent) == 1
    receipt, = db.scalars(select(SharedBackgroundContext)).all()
    receipt.payload = {"run_id": latest}  # Legacy receipt without a content hash.
    db.commit()
    delivered_at = receipt.updated_at + timedelta(hours=1)
    monkeypatch.setattr(digest, "database_now", lambda db: delivered_at)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL.replace("discord.com", "discordapp.com"))
    assert client.post(PATH, json=payload | {"force": True}).json()["status"] == "sent"
    assert len(sent) == 2 and "discordapp.com" in sent[1][0]
    receipt, = db.scalars(select(SharedBackgroundContext)).all()
    assert receipt.freshness == "fresh" and receipt.applicable_consumers == ["internal_digest"]
    assert receipt.updated_at == delivered_at
    canonical = digest.build_digest(db, db.get(DailyRadarRun, latest))
    assert receipt.payload == {"run_id": latest, "content_sha256": hashlib.sha256(canonical.encode()).hexdigest()}
    assert receipt.as_of_date == DAY and receipt.context_type == "discord_radar_digest"
    assert "private-token" not in str(vars(receipt))
    newer = publish(db, candidate(2331)).id
    assert client.post(PATH, json=BODY).json() == public_only("sent", newer)
    assert len(sent) == 3
    publish(db, status="invalidated")
    assert client.post(PATH, json=BODY).json()["reason"] == "no_published_run"


def test_inflight_claim_blocks_overlap_and_failed_send_remains_retryable(db, monkeypatch, caplog):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    run_id = publish(db, candidate(2330)).id
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    def send(url, content):
        with Session(db.get_bind()) as other:
            assert digest.notify_discord(other, market="TW", run_date=DAY)["reason"] == "delivery_in_progress"
        raise TimeoutError(url)

    monkeypatch.setattr(digest, "_send", send)
    result = digest.notify_discord(db, market="TW", run_date=DAY)
    assert result["status"] == "failed" and "private-token" not in caplog.text + str(result)
    monkeypatch.setattr(digest, "_send", lambda *_: None)
    assert digest.notify_discord(db, market="TW", run_date=DAY) == public_only("sent", run_id)


def test_abandoned_delivery_can_be_reclaimed_but_a_success_never_expires(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    run_id = publish(db, candidate(2330)).id
    now = datetime.now(timezone.utc)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    monkeypatch.setattr(digest, "database_now", lambda db: now)

    # Simulate process termination before the delivery can finish or release its claim.
    class WorkerStopped(Exception):
        pass

    def stop(*_):
        raise WorkerStopped

    monkeypatch.setattr(digest, "_send", stop)
    with pytest.raises(WorkerStopped):
        digest.notify_discord(db, market="TW", run_date=DAY)
    now += timedelta(minutes=3)
    monkeypatch.setattr(digest, "_send", lambda *_: None)
    assert digest.notify_discord(db, market="TW", run_date=DAY) == public_only("sent", run_id)
    now += timedelta(days=1)
    assert digest.notify_discord(db, market="TW", run_date=DAY) == public_only("already_sent", run_id)


def test_https_delivery_disables_mentions_and_never_follows_redirects(monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    requests = []
    class Connection:
        def __init__(self, host, timeout):
            assert host == "discord.com" and 0 < timeout <= 10

        def request(self, method, path, body, headers):
            assert method == "POST" and path.startswith("/api/webhooks/123/")
            assert headers["Content-Type"] == "application/json"
            requests.append(json.loads(body))

        def getresponse(self):
            return type("Redirect", (), {"status": 307})

        def close(self):
            pass

    monkeypatch.setattr(digest, "HTTPSConnection", Connection)
    with pytest.raises(OSError):
        digest._send(URL, "@everyone")
    assert requests == [{"content": "@everyone", "allowed_mentions": {"parse": []}}]
    long = "🌟" * 5000
    payload = {"username": long, "allowed_mentions": {"parse": ["everyone"]}, "embeds": [
        {"title": long, "description": long, "footer": {"text": "尾"},
         "fields": [{"name": long, "value": ""}, {"name": long, "value": long}]},
        {"title": long, "description": long},
    ]}
    with pytest.raises(OSError):
        digest._send(URL, payload)
    assert requests[-1]["allowed_mentions"] == {"parse": []}
    check_limits(requests[-1])
    assert requests[-1]["embeds"][0]["fields"]


def seed_owner(db):
    db.add_all([User(id=1, google_sub="owner", email="Owner@example.com"),
                User(id=2, google_sub="friend", email="friend@example.com")])
    db.flush()
    db.add_all([UserWatchlist(user_id=1, symbol="2454.TW"), UserWatchlist(user_id=1, symbol="6488.TWO"),
                UserWatchlist(user_id=1, symbol="AAPL"), UserWatchlist(user_id=2, symbol="2330.TW"),
                *_tracking_bars(2454), *_tracking_bars(2330)])
    return publish(db, candidate(2317)).id


def test_private_digest_limits_distinct_normalized_pins_before_evaluating_alerts(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    db.add(User(id=1, google_sub="owner", email="owner@example.com"))
    db.flush()
    pins = ["6488.two", " 6488.TWO ", *(f"{code}.TW" for code in range(1101, 1119)), "2330.TW"]
    db.add_all(UserWatchlist(user_id=1, symbol=s, sort_order=i) for i, s in enumerate(pins))
    db.add_all(_tracking_bars(2330))
    run = publish(db, candidate(2317))
    sent = []
    monkeypatch.setenv("DISCORD_SENTINEL_OWNER_USER_ID", "1")
    monkeypatch.setattr(digest, "_send", lambda url, content: sent.append(content))
    result = digest.notify_sentinel_discord(db, market="TW", run_date=DAY, run_id=run.id, webhook_url=URL)

    assert result["status"] == "sent"
    assert len(sent) == 1
    card = sent[0]["embeds"][0]
    assert "追蹤 20 檔｜觸發 1 檔" in card["title"]
    alert, = card["fields"]
    assert "2330.TW" in alert["name"] and "收盤 95" in alert["name"] and "跌破 MA20 99.75" in alert["value"]


@pytest.mark.parametrize("destination", ["env", "body", "shared"])
def test_private_owner_only_separate_receipt_and_replay(client, db, monkeypatch, destination):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    run_id = seed_owner(db)
    sent = []
    def send(url, content):
        assert not db.in_transaction()
        sent.append((url, content))

    monkeypatch.setattr(digest, "_send", send)
    monkeypatch.setenv("DISCORD_SENTINEL_OWNER_EMAIL", "  OWNER@example.COM ")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    private = URL.replace("123", "456")
    payload = BODY | {"webhook_url": URL.replace("123", "999")}
    if destination != "shared":
        payload["sentinel_webhook_url"] = private
    if destination == "env":
        payload["sentinel_webhook_url"] = URL.replace("123", "789")
        monkeypatch.setenv("DISCORD_SENTINEL_WEBHOOK_URL", private)
    result = client.post(PATH, json=payload).json()
    assert result["status"] == result["sentinel"]["status"] == "sent"
    assert result["run_id"] == run_id
    public, sentinel = sent
    assert public[0] == URL and "2454.TW" not in str(public[1])
    assert sentinel[0] == (URL if destination == "shared" else private)
    card = check_card(sentinel[1], "🚨 釘選哨兵警報", 0xEF4444,
                      f"🚨 {DAY} 釘選哨兵盤後警報（追蹤 2 檔｜觸發 1 檔）")
    alert, = card["fields"]
    assert "2454.TW" in alert["name"] and "收盤 95" in alert["name"] and "跌破 MA20 99.75" in alert["value"]
    assert "資料待補：6488.TWO" in card["description"]
    assert "2330.TW" not in str(sentinel[1]) and "AAPL" not in str(sentinel[1])
    replay = client.post(PATH, json=payload).json()
    assert replay["status"] == replay["sentinel"]["status"] == "already_sent"
    publish(db, candidate(2317))
    replay = client.post(PATH, json=payload).json()
    assert replay["status"] == replay["sentinel"]["status"] == "already_sent"
    assert len(sent) == 2
    receipts = {r.context_type: r for r in db.scalars(select(SharedBackgroundContext))}
    assert set(receipts) == {"discord_radar_digest", "discord_sentinel_digest"}
    receipt = receipts["discord_sentinel_digest"]
    assert receipt.symbol == "__SENTINEL_OWNER__" and receipt.freshness == "fresh"
    assert receipt.replay_key == f"discord_sentinel:TW:{DAY}:run-{run_id}"
    canonical = digest.build_sentinel_digest(db, run_date=DAY, owner_symbols=["2454.TW", "6488.TWO"])
    assert receipt.payload == {"run_id": run_id, "content_sha256": hashlib.sha256(canonical.encode()).hexdigest()}


@pytest.mark.parametrize("error", [TimeoutError, RuntimeError])
def test_sentinel_failure_retries_only_private_delivery(client, db, monkeypatch, caplog, error):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    run_id = seed_owner(db)
    monkeypatch.setenv("DISCORD_SENTINEL_OWNER_USER_ID", "1")
    sent = []
    def send(url, content):
        sent.append(content)
        if len(sent) == 2:
            raise error(url)

    monkeypatch.setattr(digest, "_send", send)
    payload = BODY | {"webhook_url": URL}
    result = client.post(PATH, json=payload).json()
    assert result["status"] == "sent" and result["sentinel"]["status"] == "failed"
    assert "private-token" not in str(result) + caplog.text
    receipt, = db.scalars(select(SharedBackgroundContext)).all()
    assert receipt.context_type == "discord_radar_digest" and receipt.payload["run_id"] == run_id
    retry = client.post(PATH, json=payload).json()
    assert retry["status"] == "already_sent" and retry["sentinel"]["status"] == "sent"
    assert len(sent) == 3 and sent[1] == sent[2] and "2454.TW" in str(sent[2]) and "2330.TW" not in str(sent[2])


def test_sentinel_build_error_rolls_back_only_private_claim(client, db, monkeypatch, caplog):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    seed_owner(db)
    monkeypatch.setenv("DISCORD_SENTINEL_OWNER_USER_ID", "1")
    monkeypatch.setattr(digest, "_send", lambda *_: None)
    def fail(*args, **kwargs):
        raise RuntimeError(URL)

    monkeypatch.setattr(digest, "evaluate_sentinel_symbols", fail)
    result = client.post(PATH, json=BODY | {"webhook_url": URL}).json()
    assert result["status"] == "sent" and result["sentinel"]["status"] == "failed"
    assert "private-token" not in str(result) + caplog.text
    receipt, = db.scalars(select(SharedBackgroundContext)).all()
    assert receipt.context_type == "discord_radar_digest" and receipt.freshness == "fresh"


@pytest.mark.parametrize("case,reason", [
    ("unset", "sentinel_owner_not_configured"), ("inactive", "sentinel_owner_not_found"),
    ("deleted", "sentinel_owner_not_found"), ("ambiguous", "sentinel_owner_not_found"),
    ("invalid_id", "sentinel_owner_not_found"), ("empty", "sentinel_empty"), ("invalid_url", "invalid_webhook_url"),
])
def test_private_push_skips_unsafe_owner_or_destination(client, db, monkeypatch, case, reason):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    seed_owner(db)
    if case != "unset":
        monkeypatch.setenv("DISCORD_SENTINEL_OWNER_EMAIL", "owner@example.com")
    if case == "inactive":
        db.get(User, 1).is_active = False
    elif case == "deleted":
        db.get(User, 1).deleted_at = datetime.now(timezone.utc)
    elif case == "ambiguous":
        db.get(User, 2).email = "owner@example.com"
    elif case == "invalid_id":
        monkeypatch.setenv("DISCORD_SENTINEL_OWNER_USER_ID", "-1")
    elif case == "empty":
        db.query(UserWatchlist).filter_by(user_id=1).delete()
    elif case == "invalid_url":
        monkeypatch.setenv("DISCORD_SENTINEL_WEBHOOK_URL", "https://example.org/private-token")
    db.commit()
    sent = []
    monkeypatch.setattr(digest, "_send", lambda url, content: sent.append(content))
    result = client.post(PATH, json=BODY | {"webhook_url": URL}).json()
    assert result["status"] == "sent" and result["sentinel"] == {"status": "skipped", "reason": reason}
    assert len(sent) == 1 and "2454.TW" not in str(sent[0])


def test_sentinel_digest_without_any_market_data_never_claims_support_held(db):
    from ai_stock_sentinel.daily_radar.discord_digest import build_sentinel_digest

    content = build_sentinel_digest(db, run_date=DAY, owner_symbols=["9999.TW", "6488.TWO"])
    assert "今日釘選 2 檔皆有核心盤後資料待補，尚未完成防守檢查。" in content
    assert "資料待補：9999.TW、6488.TWO" in content
    assert "均守住" not in content and "皆未觸發" not in content


def test_digest_stable_critical_order_combines_reasons_and_bounds_utf16(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    symbols = ["2454.TW", "2330.TW", "6488.TWO"]
    rows = {s: {"name": None, "close": 100, "status": "watch", "alerts": []} for s in symbols}
    monkeypatch.setattr(digest, "evaluate_sentinel_symbols", lambda *args, **kwargs: rows)
    def render():
        return digest.build_sentinel_digest(db, run_date=DAY, owner_symbols=symbols)

    assert "今日釘選 3 檔皆未觸發 MA20、關鍵支撐 AVWAP、法人重賣或排雷警報。" in render()
    for s in symbols:
        rows[s].update(status="alert", alerts=[{"label": "減持", "severity": "warning"}])
    for s in symbols[1:]:
        rows[s]["alerts"].insert(0, {"label": "破線", "severity": "critical"})
    content = render()
    assert content.index("2330.TW") < content.index("6488.TWO") < content.index("2454.TW")
    assert content.count("破線・減持") == 2
    rows["2454.TW"].update(close=36.666, ma20=37.1234, alerts=[
        {"label": "跌破 MA20 37.1234", "code": "below_ma20", "severity": "critical"}])
    assert "收盤 36.67\n跌破 MA20 37.12\n" in render()
    rows["2330.TW"]["alerts"][0]["label"] = "🌟" * 2500
    assert len(render().encode("utf-16-le")) <= 4000
    assert "🌟" not in render()


def test_sentinel_overflow_keeps_whole_rows_and_exact_omitted_count(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import discord_digest as digest

    symbols = [f"{i}.TWO" for i in range(6000, 6020)]
    label = "警報🌟" * 23
    rows = {s: {"name": "測試", "close": 100, "status": "alert",
                "alerts": [{"label": label, "severity": "critical"}]} for s in symbols}
    monkeypatch.setattr(digest, "evaluate_sentinel_symbols", lambda *args, **kwargs: rows)
    content = digest.build_sentinel_digest(db, run_date=DAY, owner_symbols=symbols)
    assert len(content.encode("utf-16-le")) <= 4000
    header, *lines, footer = content.split("\n\n")
    assert "追蹤 20 檔｜觸發 20 檔" in header
    assert 0 < len(lines) < 20
    payload = digest.build_sentinel_digest_payload(db, run_date=DAY, owner_symbols=symbols)
    card = check_card(payload, "🚨 釘選哨兵警報", 0xEF4444,
                      f"🚨 {DAY} 釘選哨兵盤後警報（追蹤 20 檔｜觸發 20 檔）")
    assert len(card["fields"]) == len(lines)
    for symbol, line, field in zip(symbols, lines, card["fields"]):
        assert symbol in field["name"] and "測試" in field["name"] and "收盤 100" in field["name"]
        assert field["value"] == label and line == field["name"] + "\n" + label
    assert footer == f"…其餘 {20 - len(lines)} 檔觸發標的略（請至釘選哨兵頁查看）"


@pytest.mark.parametrize("status", ["sent", "already_sent"])
def test_close_script_warns_safely_when_only_sentinel_failed(monkeypatch, capsys, status):
    import daily_radar_close as close

    result = {"status": status, "sentinel": {"status": "failed", "reason": f"6488.TWO {URL}"}}
    monkeypatch.setattr(close, "post", lambda *args: result)
    assert close.run("https://example.test", "key", str(DAY), "notify-discord") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"Discord {DAY} {status}", "::warning::Discord sentinel notification was not delivered.",
    ]


def test_close_script_only_forwards_sentinel_secret_to_notification(monkeypatch, capsys):
    import daily_radar_close as close

    monkeypatch.setenv("DISCORD_SENTINEL_WEBHOOK_URL", URL)
    payloads = []
    def post(endpoint, token, payload, timeout):
        payloads.append(payload)
        raise TimeoutError(URL)

    monkeypatch.setattr(close, "post", post)
    for step in ("run-scoring", "notify-discord"):
        assert close.run("https://example.test", "key", str(DAY), step) == 1
    assert "sentinel_webhook_url" not in payloads[0]
    assert payloads[1]["sentinel_webhook_url"] == URL
    assert "private-token" not in capsys.readouterr().out
