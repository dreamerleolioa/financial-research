from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_stock_sentinel.analysis.application.local_signals import attach_local_signals
from ai_stock_sentinel.analysis.schemas import AnalyzeResponse
from ai_stock_sentinel.api import app
from ai_stock_sentinel.daily_radar import dependencies, market_events
from ai_stock_sentinel.daily_radar.local_selection_signals import build_local_selection_signals
from ai_stock_sentinel.db.models import CompanyDividendEvent, SharedBackgroundContext
from ai_stock_sentinel.db.session import get_db
from test_radar_jobs import db


DAY = date(2026, 12, 15)
PATH = "/internal/daily-radar/refresh-market-events"


@pytest.fixture
def unavailable_archive(monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError("archive unavailable")

    monkeypatch.setitem(app.dependency_overrides, market_events.get_corporate_actions_request_get,
                        lambda: timeout)


def _reports():
    def table(fields, *rows):
        return {"fields": fields.split(), "data": list(rows)}

    return {
        "punish": {"stat": "OK", **table(
            "編號 公布日期 證券代號 證券名稱 累計 處置條件 處置起迄時間 處置措施 處置內容 備註",
            ["1", "115.12.09", "2330", "甲", "1", "連續異常", "115/12/10～115/12/16", "每五分鐘撮合", "", ""],
            ["2", "115.12.09", "123456", "權證", "1", "", "*", "", "", ""],
        )},
        "notice": {"stat": "OK", **table(
            "證券代號 證券名稱 累計次數 注意交易資訊 日期",
            ["", "", "", "", ""], ["2330", "甲", "1", "波動", "115/12/10"],
            ["2317", "乙", "2", "成交量異常", "115年12月15日"],
            ["2317", "乙", "2", "成交量異常", "115年12月15日"],
        )},
        "disposal": {"tables": [table(
            "公布日期 證券代號 證券名稱 處置起訖時間 處置原因 處置措施",
            ["1151215", "6488", "丙(../../mainboard/abc)", "1151216~1151221", "異常", "分盤撮合"],
        )]},
        "attention": {"tables": [table(
            "證券代號 證券名稱 累計 注意交易資訊 公告日期",
            ["6488", "丙", 2, "股價異常", "20261215"], ["00679B", "債券", "1", "", ""],
        )]},
        "TWT48U_ALL": [
            dict(Code=code, Name="乙", Date=day, Exdividend="息", CashDividend="2.5", StockDividendRatio="--")
            for code, day in [("2317", "1151226"), ("2317", "2026-12-25"), ("0050", "1151215")]
        ],
        "prePost": {"tables": [table(
            "除權息日期 代號 名稱 除權息 每股無償配股率 現金股利",
            ["115/12/15", "6488", "丙", "權息", "0.1", "1.2"],
        )]},
    }


def _transport(reports, calls):
    def get(url, **kwargs):
        key = url.split("?")[0].rsplit("/", 1)[-1]
        calls[key] = (url, kwargs.get("params", {}))
        payload = reports[key]
        if isinstance(payload, Exception):
            raise payload
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: payload)

    return get


def _refresh(db, reports, *, day=DAY):
    batch = market_events.collect_market_events(run_date=day, request_get=_transport(reports, {}))
    result = market_events.persist_market_events(db, batch)
    db.commit()
    return result


def _risk(db, symbol, day=DAY):
    return build_local_selection_signals(db, symbols=[symbol], run_date=day)[symbol]["event_risk"]


def test_disposal_period_can_overlap_window_with_earlier_announcement():
    reports = _reports()
    row = reports["punish"]["data"][0]
    row[1], row[6] = "115.11.03", "115/11/04～115/11/10"
    row = reports["disposal"]["tables"][0]["data"][0]
    row[0], row[3] = "1151107", "1151108~1151118"
    batch = market_events.collect_market_events(run_date=DAY, request_get=_transport(reports, {}))
    assert not batch.errors
    assert batch.surveillance["2330.TW"]["disposals"][0]["end_date"] == "2026-11-10"
    assert batch.surveillance["6488.TWO"]["disposals"][0]["announce_date"] == "2026-11-07"
    with pytest.raises(ValueError, match="event_outside_requested_range"):
        market_events._event("disposals", ["1151101", "1151102~1151109", "", ""], DAY)
    with pytest.raises(ValueError, match="event_outside_requested_range"):
        market_events._event("disposals", ["1151216", "1151217~1151225", "", ""], DAY)
    with pytest.raises(ValueError, match="event_outside_requested_range"):
        market_events._event("attentions", ["1151109", "", 1], DAY)


def test_official_surveillance_text_removes_html_and_normalizes_whitespace():
    reports = _reports()
    reports["notice"]["data"][1][3] = " 波動  <font color='#FF0000'>﹝第十三款﹞</font>\n"
    reports["disposal"]["tables"][0]["data"][0][4:] = ["<b>異常</b>", "分盤<br>  撮合\t"]
    batch = market_events.collect_market_events(run_date=DAY, request_get=_transport(reports, {}))
    assert batch.surveillance["2330.TW"]["attentions"][0]["reason"] == "波動 ﹝第十三款﹞"
    disposal = batch.surveillance["6488.TWO"]["disposals"][0]
    assert (disposal["reason"], disposal["measures"]) == ("異常", "分盤 撮合")


def test_refresh_is_authenticated_collects_without_db_and_upserts_official_snapshots(db, monkeypatch, unavailable_archive):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(dependencies, "_backend_today", lambda: DAY)
    reports, calls, transactions = _reports(), {}, []
    transport = _transport(reports, calls)

    def get(url, **kwargs):
        transactions.append(db.in_transaction())
        return transport(url, **kwargs)

    monkeypatch.setattr(market_events, "official_request_get", get)
    client = TestClient(app)
    headers = {"X-Internal-Token": "test-only"}
    assert client.post(PATH).status_code == 401
    assert client.post(PATH, headers=headers, json={"market": "US"}).status_code == 422
    assert not calls
    db.execute(select(1))
    result = client.post(PATH, headers=headers, json={"market": "TW", "run_date": str(DAY)}).json()
    assert result["status"] == "completed" and result["run_date"] == str(DAY)
    assert result["datasets_succeeded"] == 6 and result["datasets_failed"] == 0 and not result["errors"]
    assert result["corporate_actions_archive"]["status"] == "failed"
    assert {e["market"] for e in result["corporate_actions_archive"]["errors"]} == {"TW", "TWO"}
    assert result["surveillance_symbol_count"] == 3 and result["upcoming_ex_rights_symbol_count"] == 2
    assert transactions == [False] * 6
    for name in ("punish", "notice", "disposal", "attention"):
        url, params = calls[name]
        tw = name in ("punish", "notice")
        prefix = "https://www.twse.com.tw/rwd/zh/announcement/" if tw else "https://www.tpex.org.tw/www/zh-tw/bulletin/"
        assert url == prefix + name
        assert params == {"response": "json", "startDate": "20261110" if tw else "2026/11/10",
                          "endDate": "20261215" if tw else "2026/12/15"}
    assert calls["TWT48U_ALL"][0] == "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"
    assert calls["prePost"] == ("https://www.tpex.org.tw/www/zh-tw/bulletin/prePost", {"response": "json"})
    reports["notice"]["data"][1][3] = "修訂"
    assert client.post(PATH, headers=headers).json()["status"] == "completed"
    rows = db.scalars(select(SharedBackgroundContext)).all()
    assert len(rows) == result["records_written"]
    assert db.scalar(select(CompanyDividendEvent)) is None
    for row in rows:
        assert row.freshness == "fresh" and row.as_of_date == DAY
        assert row.replay_key == f"{row.context_type}:{row.symbol}:{DAY}"
        assert row.applicable_consumers == ["daily_radar", "analyze", "*"]
        assert row.payload["data_dates"] == [str(DAY)] and row.source
    surveillance = {r.symbol: r.payload for r in rows if r.context_type == "market_surveillance"}
    assert set(surveillance) == {"2330.TW", "2317.TW", "6488.TWO"}
    assert surveillance["6488.TWO"]["name"] == "丙"
    assert surveillance["2330.TW"]["attentions"][0]["reason"] == "修訂"
    assert len(surveillance["2317.TW"]["attentions"]) == 1


def test_future_refresh_skips_realized_archive_and_allows_next_day(db, monkeypatch):
    from ai_stock_sentinel.daily_radar.official_adjusted_bars import load_official_corporate_actions_archives
    from test_official_adjusted_bars import _getter, _reports as archive_reports

    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(dependencies, "_backend_today", lambda: DAY)
    monkeypatch.setattr(market_events, "official_request_get", _transport(_reports(), {}))
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    calls = []
    monkeypatch.setitem(app.dependency_overrides, market_events.get_corporate_actions_request_get,
                        lambda: _getter(archive_reports(), calls, db))
    client = TestClient(app, headers={"X-Internal-Token": "test-only"})
    assert client.post(PATH).json()["corporate_actions_archive"]["markets_written"] == ["TW", "TWO"]
    before = load_official_corporate_actions_archives(db)
    assert "/exchangeReport/TWTAUU" in before["TW"].sources
    calls.clear()
    result = client.post(PATH, json={"run_date": str(DAY+timedelta(days=15))}).json()
    assert result["corporate_actions_archive"] == {
        "status": "skipped", "reason": "future_as_of_date_rejected",
        "markets_written": [], "records_written": 0, "errors": [],
    }
    assert not calls and load_official_corporate_actions_archives(db) == before
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: tomorrow)
    assert client.post(PATH).json()["corporate_actions_archive"]["markets_written"] == ["TW", "TWO"]
    assert {a.end_date for a in load_official_corporate_actions_archives(db).values()} == {tomorrow}


def test_historical_refresh_keeps_original_forecasts_and_skips_undated_feeds(db, monkeypatch, unavailable_archive):
    past = date(2026, 12, 10)
    reports, calls = _reports(), {}
    reports["notice"]["data"] = reports["notice"]["data"][:2]
    for name in ("disposal", "attention"):
        reports[name]["tables"][0]["data"] = []
    reports["prePost"] = TimeoutError()
    reports["TWT48U_ALL"] = [dict(reports["TWT48U_ALL"][0], Date="1151218")]
    _refresh(db, reports, day=past)
    reports["TWT48U_ALL"] = [dict(reports["TWT48U_ALL"][0], Code="2330")]
    reports["prePost"] = _reports()["prePost"]
    reports["punish"]["data"][0][7] = "更正處置"
    reports["notice"]["data"][1][3] = "更正注意"
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(dependencies, "_backend_today", lambda: DAY)
    monkeypatch.setattr(market_events, "official_request_get", _transport(reports, calls))
    result = TestClient(app).post(PATH, headers={"X-Internal-Token": "test-only"},
                                  json={"run_date": str(past)}).json()
    assert set(calls) == {"punish", "notice", "disposal", "attention"}
    assert result["status"] == "partial" and result["datasets_succeeded"] == 4
    assert {e["dataset"]: e["error"] for e in result["errors"]} == {
        name: "historical_forecast_unavailable" for name in ("TWT48U_ALL", "prePost")}
    assert _risk(db, "2317.TW", past)["ex_dividend_date"] == "2026-12-18"
    risk = _risk(db, "2330.TW", past)
    assert not risk["upcoming_ex_dividend"] and risk["disposal_measures"] == "更正處置"
    assert risk["attention_reason"] == "更正注意"
    assert result["upcoming_ex_rights_symbol_count"] == 0
    ctx = SharedBackgroundContext
    assert set(db.scalars(select(ctx.symbol).where(ctx.context_type == market_events.RIGHTS))) == {"2317.TW"}
    receipts = dict(db.execute(select(ctx.symbol, ctx.payload).where(ctx.context_type == market_events.RECEIPT)).all())
    assert "events" in receipts[market_events.RECEIPT_SYMBOLS["TW"]]["datasets"]
    assert "events" not in receipts[market_events.RECEIPT_SYMBOLS["TWO"]]["datasets"]


def test_event_windows_and_projection_keep_announcement_and_observation_dates_separate(db):
    _refresh(db, _reports())
    assert _risk(db, "2330.TW", DAY - timedelta(days=1))["freshness"] == "missing"
    active = _risk(db, "2330.TW")
    assert active["is_disposal"] and active["disposal_status"] == "active"
    assert active["disposal_start_date"] == "2026-12-10" and active["disposal_end_date"] == "2026-12-16"
    assert active["disposal_reason"] == "連續異常" and active["disposal_measures"] == "每五分鐘撮合"
    assert active["is_attention"] and active["attention_date"] == "2026-12-10"
    assert not _risk(db, "2330.TW", DAY + timedelta(days=1))["is_attention"]
    assert _risk(db, "2330.TW", DAY + timedelta(days=1))["is_disposal"]
    assert not _risk(db, "2330.TW", DAY + timedelta(days=2))["is_disposal"]
    upcoming = _risk(db, "6488.TWO")
    assert upcoming["is_disposal"] and upcoming["disposal_status"] == "upcoming"
    assert upcoming["upcoming_ex_dividend"] and upcoming["days_to_ex_dividend"] == 0
    assert upcoming["stock_dividend_ratio"] == 0.1 and upcoming["rights_type"] == "權息"
    assert not _risk(db, "6488.TWO", DAY + timedelta(days=1))["upcoming_ex_dividend"]
    risk = _risk(db, "2317.TW")
    assert risk["attention_count"] == 2 and risk["attention_reason"] == "成交量異常"
    assert risk["ex_dividend_date"] == "2026-12-25" and risk["days_to_ex_dividend"] == 10
    assert risk["cash_dividend_per_share"] == 2.5 and risk["stock_dividend_ratio"] is None
    response = AnalyzeResponse(snapshot={"symbol": "2317.TW"})
    assert attach_local_signals(response, db, symbol="2317.TW", today=DAY) == "ok"
    assert response.local_signals["event_risk"] == risk
    assert all(any(word in text for text in response.discipline_triggers) for word in ("注意", "除權息"))
    assert _risk(db, "1101.TW")["freshness"] == "fresh"
    clear = AnalyzeResponse(snapshot={"symbol": "1101.TW"})
    assert attach_local_signals(clear, db, symbol="1101.TW", today=DAY) == "ok"
    assert clear.local_signals["event_risk"]["freshness"] == "fresh" and not clear.discipline_triggers
    blocked = AnalyzeResponse(snapshot={"symbol": "6488.TWO"})
    assert attach_local_signals(blocked, db, symbol="6488.TWO", today=DAY) == "ok"
    assert any("即將" in text and "處置" in text for text in blocked.discipline_triggers)
    assert _risk(db, "1101.TW", DAY + timedelta(days=36))["freshness"] == "missing"


def test_empty_and_partial_refresh_do_not_erase_same_day_disposal_on_failed_read(db):
    reports = _reports()
    reports["punish"]["data"][0][6] = "2026-12-10 - 2027-01-02"
    _refresh(db, reports)
    reports["punish"] = TimeoutError("private network error")
    reports["notice"]["data"][1][3] = "第二次公告"
    reports["attention"]["tables"][0]["fields"][0] = "欄位改名"
    reports["prePost"]["tables"][0]["data"][0][0] = "115/13/15"
    result = _refresh(db, reports)
    assert result["status"] == "partial" and result["datasets_succeeded"] == result["datasets_failed"] == 3
    assert len({e["dataset"] for e in result["errors"]}) == 3
    assert "private network error" not in str(result)
    risk = _risk(db, "2330.TW")
    assert risk["disposal_end_date"] == "2027-01-02" and risk["attention_reason"] == "第二次公告"
    failed = _refresh(db, {name: TimeoutError() for name in reports})
    assert failed["status"] == "failed" and failed["datasets_failed"] == 6 and failed["records_written"] == 0
    assert _risk(db, "2330.TW") == risk
    reports = _reports()
    reports["punish"] = {"stat": "很抱歉，沒有符合條件的資料!"}
    reports["notice"]["data"] = []
    reports["TWT48U_ALL"] = []
    empty = _refresh(db, reports)
    assert empty["status"] == "completed"
    clean = _risk(db, "2330.TW")
    assert clean["freshness"] == "fresh" and not clean["is_disposal"] and not clean["is_attention"]
    assert not _risk(db, "2317.TW")["upcoming_ex_dividend"]


def test_bad_period_and_http_status_are_not_zero_event_proofs(db):
    reports = _reports()
    reports["punish"]["data"][0][6] = "1151215~ "
    reports["disposal"]["tables"][0]["data"][0][3] = "115/12/16～116/01/02"
    transport = _transport(reports, {})

    def get(url, **kwargs):
        response = transport(url, **kwargs)
        if url.endswith("notice"):
            response.status_code = 503
        return response

    batch = market_events.collect_market_events(run_date=DAY, request_get=get)
    result = market_events.persist_market_events(db, batch)
    assert result["status"] == "partial"
    assert {e["dataset"] for e in result["errors"]} == {"punish", "notice"}
    # Only the forecast succeeded for TW. Neither failed surveillance feed is receipted.
    ctx = SharedBackgroundContext
    receipt = db.scalar(select(ctx.payload).where(ctx.symbol == market_events.RECEIPT_SYMBOLS["TW"]))
    assert receipt["datasets"] == ["events"]
    assert _risk(db, "2330.TW")["freshness"] == "fresh"
    assert _risk(db, "6488.TWO")["disposal_end_date"] == "2027-01-02"


def test_partial_punish_adds_new_disposal_without_clearing_last_complete_report(db):
    reports = _reports()
    assert _refresh(db, reports)["status"] == "completed"
    tomorrow = DAY + timedelta(days=1)
    reports["punish"]["data"] = [
        ["1", "115.12.16", "2317", "乙", "1", "異常", "115/12/16～115/12/21", "分盤撮合", "", ""],
        ["2", "115.12.16", "1101", "丙", "1", "異常", "1151216~ ", "分盤撮合", "", ""],
    ]
    result = _refresh(db, reports, day=tomorrow)
    assert result["status"] == "partial"
    assert [error["dataset"] for error in result["errors"]] == ["punish"]
    ctx = SharedBackgroundContext
    receipts = dict(db.execute(select(ctx.as_of_date, ctx.payload).where(
        ctx.symbol == market_events.RECEIPT_SYMBOLS["TW"])).all())
    assert "disposals" in receipts[DAY]["datasets"]
    assert "disposals" not in receipts[tomorrow]["datasets"]
    assert _risk(db, "2317.TW", tomorrow)["is_disposal"] is True
    assert _risk(db, "2330.TW", tomorrow)["is_disposal"] is True


@pytest.mark.parametrize("change", ["withdraw", "shorten", "failed_punish"])
def test_surveillance_follows_latest_success_per_market_and_dataset(db, change):
    reports = _reports()
    reports["notice"]["data"][1][-1] = "115/12/15"
    _refresh(db, reports)
    tomorrow = DAY + timedelta(days=1)
    if change == "withdraw":
        reports["punish"]["data"] = []
        reports["notice"]["data"] = []
    elif change == "shorten":
        reports["punish"]["data"][0][6] = "115/12/10～115/12/15"
    else:
        reports["punish"] = TimeoutError()
        reports["notice"]["data"][1][3:] = ["新公告", "115/12/16"]
    result = _refresh(db, reports, day=tomorrow)
    assert result["status"] == ("partial" if change == "failed_punish" else "completed")
    risk = _risk(db, "2330.TW", tomorrow)
    assert risk["freshness"] == "fresh"
    assert risk["is_disposal"] is (change == "failed_punish")
    assert risk["is_attention"] is (change != "withdraw")
    if change == "failed_punish":
        assert risk["disposal_end_date"] == "2026-12-16" and risk["attention_reason"] == "新公告"
    original = _risk(db, "2330.TW")
    assert original["is_disposal"] and original["is_attention"]
    assert _risk(db, "1101.TW", tomorrow + timedelta(days=35))["freshness"] == "fresh"
    assert _risk(db, "1101.TW", tomorrow + timedelta(days=36))["freshness"] == "missing"


def test_forecast_withdrawal_only_takes_effect_on_successful_snapshot_date(db):
    reports = _reports()
    _refresh(db, reports)
    reports["TWT48U_ALL"] = TimeoutError()
    _refresh(db, reports, day=DAY + timedelta(days=1))
    reports["TWT48U_ALL"] = []
    _refresh(db, reports, day=DAY + timedelta(days=2))
    assert _risk(db, "2317.TW", DAY + timedelta(days=1))["days_to_ex_dividend"] == 9
    assert not _risk(db, "2317.TW", DAY + timedelta(days=2))["upcoming_ex_dividend"]


def _context(kind, day, **payload):
    return SharedBackgroundContext(
        symbol="2330.TW", context_type=kind, as_of_date=day, freshness="fresh", source={},
        applicable_consumers=["*"], replay_key=str(day), payload={"data_dates": [str(day)], **payload},
    )


def test_unreceipted_surveillance_uses_latest_snapshot_for_each_source(db):
    db.add(_context("market_surveillance", DAY - timedelta(days=1),
                    disposals=[dict(announce_date="2026-12-14", start_date=str(DAY), end_date=str(DAY))],
                    attentions=[dict(notice_date="2026-12-14")]))
    updated = _context("market_surveillance", DAY, disposals=[], attentions=[])
    updated.source = {"disposals": "punish"}
    db.add(updated)
    risk = _risk(db, "2330.TW")
    assert not risk["is_disposal"] and risk["is_attention"]


def test_failed_feed_cannot_promote_a_different_replay_to_public_evidence(db):
    other = _context("market_surveillance", DAY, disposals=[
        dict(announce_date=str(DAY), start_date=str(DAY), end_date=str(DAY))])
    other.applicable_consumers = ["other"]
    db.add(other)
    db.commit()
    reports = _reports()
    reports["punish"] = TimeoutError()
    _refresh(db, reports)
    risk = _risk(db, "2330.TW")
    assert risk["is_attention"] and not risk["is_disposal"]


@pytest.mark.parametrize("announcement,start,expected", [
    (0, 5, "upcoming"), (0, 6, None), (-1, 1, None), (1, 0, None), (0, 0, "active"),
])
def test_future_controls_only_apply_for_nearby_same_day_announcements(db, announcement, start, expected):
    db.add(_context("market_surveillance", DAY, disposals=[
        dict(announce_date=str(DAY + timedelta(days=announcement)),
             start_date=str(DAY + timedelta(days=start)), end_date="2026-12-31"),
    ]))
    risk = _risk(db, "2330.TW")
    assert risk["disposal_status"] == expected and risk["is_disposal"] is (expected is not None)


@pytest.mark.parametrize("age,expected", [(35, True), (36, False)])
def test_surveillance_history_is_bounded_and_consumer_scoped(db, age, expected):
    day = DAY - timedelta(days=age)
    db.add(_context("market_surveillance", day, disposals=[
        dict(announce_date=str(day), start_date=str(day), end_date=str(DAY), measures="分盤")]))
    db.add(_context("market_surveillance", DAY, attentions=[
        dict(notice_date="2026-12-11", reason="舊"), dict(notice_date="2026-12-14", reason="新"),
        dict(notice_date="2026-12-16", reason="未來")]))
    private = _context("market_surveillance", DAY - timedelta(days=1), disposals=[
        dict(announce_date="2026-12-14", start_date=str(DAY), end_date=str(DAY))])
    private.applicable_consumers = ["other"]
    db.add(private)
    risk = _risk(db, "2330.TW")
    assert risk["is_disposal"] is expected and risk["attention_reason"] == "新"


@pytest.mark.parametrize("age,offset,expected", [(14, 10, True), (15, 10, False), (0, 11, False), (0, -1, False)])
def test_only_latest_visible_rights_snapshot_counts(db, age, offset, expected):
    day = DAY - timedelta(days=age)
    db.add(_context("upcoming_ex_rights", day - timedelta(days=1), events=[dict(ex_date=str(DAY))]))
    db.add(_context("upcoming_ex_rights", day, events=[dict(ex_date=str(DAY + timedelta(days=offset)))]))
    db.add(_context("upcoming_ex_rights", DAY + timedelta(days=1), events=[dict(ex_date=str(DAY))]))
    risk = _risk(db, "2330.TW")
    assert risk["upcoming_ex_dividend"] is expected
    assert risk["days_to_ex_dividend"] == (offset if expected else None)
