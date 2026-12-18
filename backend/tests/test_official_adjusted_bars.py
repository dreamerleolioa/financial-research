"""Offline replays for official market archives, adjustment and their two consumers."""
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from json import JSONDecodeError
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from ai_stock_sentinel.analysis import router as analysis
from ai_stock_sentinel.analysis.application.official_snapshot import (
    build_official_taiwan_snapshot, has_local_taiwan_symbol,
)
from ai_stock_sentinel.api import app
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.daily_radar import dependencies, market_events
from ai_stock_sentinel.daily_radar.collection_transactions import read_only_collection
from ai_stock_sentinel.daily_radar.market_bar_provider import MarketDailyBar, OfficialTaiwanMarketBarProvider
from ai_stock_sentinel.daily_radar.market_bar_repository import upsert_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.official_adjusted_bars import (
    CORPORATE_ACTIONS_ARCHIVE_CONTEXT, CORPORATE_ACTIONS_ARCHIVE_SYMBOLS,
    CorporateActionsArchive, collect_official_corporate_actions_archive,
    compute_official_adjusted_bars, load_official_corporate_actions_archives,
    persist_official_corporate_actions_archive, refresh_official_corporate_actions_archive,
)
from ai_stock_sentinel.daily_radar.raw_data import (
    LocalFirstBatchTechnicalFetcher, YFinanceBatchTechnicalFetcher, prepare_daily_radar_raw_payloads,
)
from ai_stock_sentinel.daily_radar.signal_quote import valid_raw_quote
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.trading_calendar import CALENDAR_STEP
from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
from ai_stock_sentinel.db.models import (
    DailyRadarPreparedRun, RadarSourceSnapshot, SharedBackgroundContext, StockRawData, TaiwanDailyBar,
)
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.graph.nodes import crawl_node
from ai_stock_sentinel.models import StockSnapshot
from ai_stock_sentinel.technical.profile import build_technical_profile_from_snapshot
from radar_calendar_support import calendar
from test_radar_jobs import db


DAY = date(2026, 12, 11)  # Friday
SYMBOL = "2330.TW"
OTC = "6488.TWO"
EMPTY_STATUS = {"stat": "很抱歉，沒有符合條件的資料!"}


def _bar(symbol=SYMBOL, day=DAY, price=100):
    p = Decimal(price)
    return MarketDailyBar(symbol, symbol.partition(".")[2], "甲", day, p-1, p+2, p-2, p,
                          1001, None, "twse" if symbol.endswith(".TW") else "tpex", "daily")


def _seed(db, symbol=SYMBOL, end=DAY, n=65):
    bars = [_bar(symbol, end-timedelta(days=i)) for i in reversed(range(n))]
    upsert_taiwan_daily_bars(db, bars)
    db.commit()


def _reports():
    def report(fields, *rows):
        return {"stat": "OK", "fields": fields.split(), "data": list(rows)}

    def detail(code, cash, shares, issue=0, price=0, rate=0, bonus=0):
        return {"stat": "ok", "fields": [
            "股票代號", "(每股配發現金股利)除息", "A. 按普通股股東持股比例每千股無償配股",
            "B. 員工紅利轉增資", "C. (有償) 現金增資", "每股認購金額", "按股東持股比例每千股認購"],
            "data": [[code+"  ", f"{cash} 元／股", f"{shares} 股", f"{bonus} 股", f"{issue} 股",
                      f"{price} 元／股", f"{rate} 股"]]}

    day = "115/12/11"
    return {
        "TWT49U": report("資料日期 股票代號 除權息前收盤價 權值+息值 除權息參考價 權/息 詳細資料",
                         [day, "2330", "100", "3", "97", "息", "2330,20261211"],
                         [day, "0050", "100", "3", "97", "權", "0050,20261211"],
                         [day, "2885", "100", "20", "80", "權", "2885,20261211"],
                         [day, "3706", "100", "10", "90", "權息", "3706,20261211"],
                         [day, "1234", "100", "5", "95", "權息", "1234,20261211"],
                         [day, "1235", "100", "5", "95", "權", "1235,20261211"]),
        "2885": detail("2885", 0, 250),
        "3706": detail("3706", 1, 100),
        "1234": detail("1234", 1, 0, 1000, 55, 100),
        "1235": detail("1235", 0, 50, bonus=1),
        "TWTAUU": report("恢復買賣日期 股票代號 停止買賣前收盤價格 減資原因 詳細資料 恢復買賣參考價",
                         [day, "6176", "100", "退還股款", "6176,20261101", "122.50"],
                         [day, "6177", "100", "彌補虧損", "6177,20261101", "125"]),
        "TWTAVUDetail": report(
            "股票代號： 停止買賣日期： 每壹仟股換發新股票： 每股退還股款： 原股每股配發現金股利： "
            "減資並(有償)現金增資： 每股認購金額： 按股東持股比例每千股認購：",
            ["6176", "115/12/01", "800 股", "2 元/股", "0 元/股", "0 股", "0 元/股", "0 股"]),
        "TWTB8U": report("恢復買賣日期 股票代號", [day, "4321"]),
        "exDailyQ": report(
            "除權息日期 代號 除權息前收盤價 權/息 現金股利 每仟股無償配股 現金增資股數 現金增資認購價 按持股比例仟股認購 除權息參考價",
            ["1151211", "6488", "100", "除息", "5", "0", "0", "0", "0", "95"],
            [day, "6489", "100", "除權息", "1", "100", "0", "0", "0", "90"],
            [day, "6490", "100", "除權", "0", "0", "1,000", "45", "100", "95"],
            [day, "6491", "100", "除權", "0", "10", "1,000", "45", "100", "95"],
            [day, "00679B", "100", "除息", "3", "0", "0", "0", "0", "97"]),
        "revivt": report("恢復買賣日期 股票代號 最後交易日之收盤價格 減資原因 詳細資料 恢復買賣參考價",
                         [day, "6173", "100", "彌補虧損", "", "125"]),
    }


def _getter(reports, calls=None, db=None):
    def get(url, *, params, timeout):
        if db is not None:
            assert not db.in_transaction()
        endpoint = url.rsplit("/", 1)[1]
        if endpoint == "TWTAUU":
            assert url == "https://www.twse.com.tw/exchangeReport/TWTAUU"
        if calls is not None:
            calls.append((endpoint, params))
        key = params["STK_NO"] if endpoint == "TWT49UDetail" else endpoint
        report = reports[key]
        if isinstance(report, Exception):
            raise report
        if "startDate" in params:
            if endpoint in {"exDailyQ", "revivt"}:
                report = {"stat": "ok", "date": (params["startDate"]+"~"+params["endDate"]).replace("/", ""),
                          "tables": [{"totalCount": len(report["data"]), **report}]}
            elif report != EMPTY_STATUS:
                report = {"strDate": params["startDate"], "endDate": params["endDate"], **report}
        return SimpleNamespace(status_code=200, json=lambda: report)
    return get


def _refresh(db, end=DAY, reports=None):
    result = refresh_official_corporate_actions_archive(
        db, as_of_date=end, request_get=_getter(reports or _reports()))
    db.commit()
    return result


def _run_durable_stage(db, stage, scope, *, handlers=None):
    from ai_stock_sentinel.daily_radar.jobs import stage_time
    from ai_stock_sentinel.daily_radar.work_executor import _execute_claim
    from ai_stock_sentinel.daily_radar.work_queue import claim_work, ensure_work

    now = stage_time(DAY, stage)
    identity = {"stage": stage, "date": str(DAY), **scope}
    work = ensure_work(db, identity=identity, stage=stage, run_date=DAY, scope=scope,
                       lane="auxiliary" if stage == "managed-raw" else "publication",
                       input_revision=fingerprint(identity), retry_at=now)
    claim = claim_work(db, work_id=work.id, now=now)
    assert claim is not None
    db.commit()
    _execute_claim(db, claim, handlers, now)
    assert work.state == "ready", (work.state, work.reason, work.result)
    return work.result


@pytest.mark.parametrize("schema", ["complete", "missing", "partial"])
def test_archive_load_in_read_only_collection(schema):
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        if schema == "complete":
            SharedBackgroundContext.__table__.create(engine)
            _refresh(session)
        elif schema == "partial":
            session.execute(text("CREATE TABLE shared_background_contexts "
                                 "(symbol, context_type, replay_key, as_of_date, payload)"))
            session.commit()
        statements = []
        event.listen(engine, "before_cursor_execute", lambda conn, cursor, sql, *rest: statements.append(sql))
        with read_only_collection(session):
            archives = load_official_corporate_actions_archives(session)
            assert session.scalar(select(1)) == 1
        if schema == "complete":
            assert set(archives) == {"TW", "TWO"}
            assert archives["TW"].end_date == DAY
        else:
            assert archives == {}
            assert not any("FROM shared_background_contexts" in sql for sql in statements)
        assert not any("SAVEPOINT" in sql for sql in statements)
    engine.dispose()


@pytest.mark.parametrize("missing", [None, "symbol", "context_type", "replay_key", "as_of_date", "freshness", "payload"])
def test_postgres_archive_metadata_prevents_invalid_select(missing):
    session = Mock()
    session.get_bind.return_value.dialect.name = "postgresql"
    columns = {"symbol", "context_type", "replay_key", "as_of_date", "freshness", "payload"}
    session.execute.return_value.all.side_effect = [[(c,) for c in columns if c != missing], []]
    assert load_official_corporate_actions_archives(session) == {}
    session.begin_nested.assert_not_called()
    queries = [" ".join(str(call.args[0]).split()) for call in session.execute.call_args_list]
    assert queries[0] == ("SELECT a.attname FROM pg_attribute a WHERE a.attrelid = "
                          "to_regclass('shared_background_contexts') AND a.attnum > 0 AND NOT a.attisdropped")
    assert len(queries) == (1 if missing else 2)
    if not missing:
        assert "FROM shared_background_contexts" in queries[1]


def test_market_reports_replay_identifiers_and_idempotent_upsert(db):
    calls = []
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(_reports(), calls))
    assert not batch.errors
    assert [params["STK_NO"] for key, params in calls if key == "TWT49UDetail"] == ["2885", "3706", "1234", "1235"]
    assert [p for key, p in calls if key == "TWTAVUDetail"] == [
        {"response": "json", "STK_NO": code, "FILE_DATE": "20261101"} for code in ("6176", "6177")]
    assert dict(calls)["TWT49U"] == {"response": "json", "startDate": "20251106", "endDate": "20261211"}
    assert dict(calls)["TWTAUU"] == dict(calls)["TWT49U"]
    assert dict(calls)["exDailyQ"]["startDate"] == "2025/11/06"
    for _ in range(2):
        persist_official_corporate_actions_archive(db, batch)
        db.commit()
    rows = db.scalars(select(SharedBackgroundContext)).all()
    assert len(rows) == 2
    for row in rows:
        market = row.payload["market"]
        assert len(row.symbol) <= SharedBackgroundContext.symbol.type.length
        assert row.payload["symbol"] == CORPORATE_ACTIONS_ARCHIVE_SYMBOLS[market]
        assert row.replay_key == f"{CORPORATE_ACTIONS_ARCHIVE_CONTEXT}:{market}:latest"
        assert row.as_of_date == DAY and row.freshness == "fresh"
        assert row.applicable_consumers == ["daily_radar", "analyze", "*"]
    archives = load_official_corporate_actions_archives(db)
    events = {s: v[0] for archive in archives.values() for s, v in archive.events_by_symbol.items()}
    assert "0050.TW" not in events and "00679B.TWO" not in events
    assert events["4321.TW"]["kind"] == "face_value"
    assert events["6173.TWO"]["kind"] == "reduction"
    for symbol in ("4321.TW", "6173.TWO", "6177.TW", "1235.TW", "6491.TWO"):
        assert events[symbol]["status"] == "unsupported" and events[symbol]["reason"]


@pytest.mark.parametrize("symbol,price,ratio", [
    (SYMBOL, 97, 1), ("2885.TW", 80, 1.25), ("3706.TW", 90, 1.1), ("1234.TW", 95, 1),
    ("6176.TW", 122.5, .8), (OTC, 95, 1), ("6489.TWO", 90, 1.1), ("6490.TWO", 95, 1),
    ("1101.TW", 100, 1),
])
def test_adjusted_ohlcv_is_anchored_on_the_last_official_day(symbol, price, ratio):
    archive = collect_official_corporate_actions_archive(DAY, request_get=_getter(_reports())).archives[symbol.split(".")[1]]
    bars = [_bar(symbol, DAY-timedelta(days=1)), _bar(symbol, DAY, 92)]
    adjusted, info = compute_official_adjusted_bars(symbol, bars, archive)
    assert adjusted is not None, info
    assert info == {"events_applied": int(price != 100), "archive_start_date": "2025-11-06",
                    "archive_end_date": str(DAY)}
    for key in ("open", "high", "low", "close"):
        assert float(getattr(adjusted[0], key)) == pytest.approx(float(getattr(bars[0], key))*price/100)
        assert getattr(adjusted[-1], key) == getattr(bars[-1], key)
    assert adjusted[0].volume == round(1001 * ratio) and adjusted[-1].volume == 1001
    assert bars[0].close == 100


def _action_reports():
    reports = _reports()
    reports["TWTAUU"]["data"][0] = ["115/12/11", "2323", "100", "退還股款", "2323,20261101", "121.25"]
    detail = reports["TWTAVUDetail"]["data"][0]
    detail[0], detail[4] = "2323", "1 元/股"
    cells = {
        "股票代號/股票名稱:": "6173/甲", "恢復買賣日期:": "115/12/11", "停止買賣日期:": "115/12/01",
        "每壹仟股換發新股票:": "800 股", "每股退還股款:": "2 元/股",
        "現金增資總股數:": "NA", "現金增資認購價:": "NA", "現金增資配股率:": "NA",
    }
    html = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in cells.items())
    reports["revivt"]["data"][0][3:] = ["現金減資", html, "122.50"]
    reports["TWTB8U"].update(
        fields=["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價", "詳細資料"],
        data=[["115/12/11", "6949", "100", "5.00", "6949,20261201,20261211"]])
    reports["TWTB7U"] = {
        "stat": "OK", "params": {"date": "20261211"},
        "fields": ["恢復買賣日期", "股票代號", "變更股票面額換股率", "變更前面額", "變更後面額", "恢復買賣參考價"],
        "data": [["115/12/11", "6949", "20", "10", "0.50", "6949  ,20261201,20261211"]],
    }
    return reports


@pytest.mark.parametrize("symbol", ["6141.TW", "4534.TWO"])
def test_loss_reduction_adjusts_once_and_refreshes_without_a_second_detail(symbol):
    from test_next_open_corporate_actions import loss_reduction_case

    case = loss_reduction_case(symbol)
    market, resume = symbol.split(".")[1], case.days[-1]
    calls, prior = [], {}
    for _ in range(2):
        batch = collect_official_corporate_actions_archive(
            resume, markets=[market], request_get=_getter(case.reports, calls), existing_archives=prior)
        assert not batch.errors
        archive = batch.archives[market]
        event, = archive.events_by_symbol[symbol]
        assert (event["status"], event["kind"], event["halt_start"]) == ("supported", "reduction", str(case.days[2]))
        assert event["share_ratio"] == .8 and event["price_factor"] == 1 / event["share_ratio"]
        bars = [_bar(symbol, case.days[1]), _bar(symbol, resume, 125)]
        adjusted, info = compute_official_adjusted_bars(symbol, bars, archive)
        assert info["events_applied"] == 1 and [b.close for b in adjusted] == [125, 125]
        assert [b.volume for b in adjusted] == [801, 1001]
        prior = batch.archives
    details = [params for path, params in calls if path == "TWTAVUDetail"]
    if market == "TW":
        assert details == [{"response": "json", "STK_NO": "6141", "FILE_DATE": "20261209"}]
        case.reports["TWTAUU"]["data"][0][3] = "退還股款"
        batch = collect_official_corporate_actions_archive(
            resume, markets=[market], request_get=_getter(case.reports), existing_archives=prior)
        assert batch.archives[market].events_by_symbol[symbol][0]["status"] == "unsupported"
    else:
        assert not details and [path for path, _ in calls].count("revivt") == 2


@pytest.mark.parametrize("symbol", ["6141.TW", "4534.TWO"])
@pytest.mark.parametrize("defect", ["refund", "reference", "issue", "zero_cash_reduction"])
def test_loss_reduction_declines_contradictory_terms(symbol, defect):
    from test_next_open_corporate_actions import loss_reduction_case

    case = loss_reduction_case(symbol)
    market = symbol.split(".")[1]
    notice = case.reports["TWTAUU" if market == "TW" else "revivt"]["data"][0]
    if defect == "reference":
        notice[-1] = "125.02"
    elif defect == "zero_cash_reduction":
        notice[3] = "退還股款" if market == "TW" else "現金減資"
    elif market == "TW":
        detail = case.reports["TWTAVUDetail"]["data"][0]
        if defect == "refund":
            detail[3] = "1 元/股"
        else:
            detail[5] = "1 股"
    else:
        notice[4] = (notice[4].replace("0.00000000 元/股", "1 元/股") if defect == "refund"
                     else notice[4].replace("NA", "1 股", 1))
    batch = collect_official_corporate_actions_archive(case.days[-1], markets=[market], request_get=_getter(case.reports))
    event, = batch.archives[market].events_by_symbol[symbol]
    assert event["status"] == "unsupported" and "price_factor" not in event


@pytest.mark.parametrize("field,value", [
    ("原股每股配發現金股利：", "0.001 元/股"), ("每股退還股款：", ""),
    ("每壹仟股換發新股票：", "1000 股"), ("停止買賣日期：", "115/12/21"),
    ("b. 員工認購：", "1 股"),
])
def test_loss_reduction_rejects_invalid_or_incomplete_twse_detail(field, value):
    from test_next_open_corporate_actions import loss_reduction_case

    case = loss_reduction_case("6141.TW")
    detail = case.reports["TWTAVUDetail"]
    if field in detail["fields"]:
        detail["data"][0][detail["fields"].index(field)] = value
    else:
        detail["fields"].append(field)
        detail["data"][0].append(value)
    batch = collect_official_corporate_actions_archive(case.days[-1], markets=["TW"], request_get=_getter(case.reports))
    event, = batch.archives["TW"].events_by_symbol["6141.TW"]
    assert event["status"] == "unsupported"


@pytest.mark.parametrize("symbol,kind,price,ratio", [
    ("2323.TW", "reduction", 121.25, .8), ("6173.TWO", "reduction", 122.5, .8),
    ("6949.TW", "face_value", 5, 20),
])
def test_verified_action_adjusts_only_pre_event_prices_and_volume(symbol, kind, price, ratio):
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(_action_reports()))
    archive = batch.archives[symbol.split(".")[1]]
    event, = archive.events_by_symbol[symbol]
    assert event["kind"] == kind and event["status"] == "supported"
    bars = [_bar(symbol, date(2026, 11, 30)), _bar(symbol, DAY, price)]
    adjusted, info = compute_official_adjusted_bars(symbol, bars, archive)
    assert info["events_applied"] == 1
    assert [float(b.close) for b in adjusted] == [price, price]
    assert [b.volume for b in adjusted] == [round(1001 * ratio), 1001]


@pytest.mark.parametrize("day,notice,conflict", [
    ("115/11/30", "息", False), ("115/12/01", "息", True),
    ("115/12/05", "權息", True), ("115/12/11", "息", True),
])
def test_reduction_checks_current_halt_interval_even_on_reuse(day, notice, conflict):
    reports = _action_reports()
    existing = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives
    reports["TWT49U"]["data"].append([day, "2323", "100", "1", "99", notice, "2323,20261211"])
    for prior in (None, existing):
        if prior:
            reports["TWTAVUDetail"] = TimeoutError()
        archive = collect_official_corporate_actions_archive(
            DAY, request_get=_getter(reports), existing_archives=prior).archives["TW"]
        reduction = next(e for e in archive.events_by_symbol["2323.TW"] if e["kind"] == "reduction")
        assert reduction["status"] == ("unsupported" if conflict else "supported")


@pytest.mark.parametrize("day,conflict", [
    ("115/11/30", False), ("115/12/01", True), ("115/12/05", True), ("115/12/11", True),
])
def test_tpex_reduction_checks_distributions_through_resumption(day, conflict):
    reports = _action_reports()
    reports["exDailyQ"]["data"].append([day, "6173", "100", "除息", "1", "0", "0", "0", "0", "99"])
    archive = collect_official_corporate_actions_archive(
        DAY, markets=["TWO"], request_get=_getter(reports)).archives["TWO"]
    dividend, reduction = archive.events_by_symbol["6173.TWO"]
    assert dividend["status"] == "supported"
    assert reduction["kind"] == "reduction"
    if conflict:
        assert reduction["status"] == "unsupported" and reduction["reason"] == "unsupported_reduction"
        bars = [_bar("6173.TWO", date(2026, 11, 30)), _bar("6173.TWO", DAY, 122.5)]
        assert compute_official_adjusted_bars("6173.TWO", bars, archive) == (None, "unsupported_corporate_action")
    else:
        assert reduction["status"] == "supported" and reduction["halt_start"] == "2026-12-01"


@pytest.mark.parametrize("endpoint,index,value,symbol", [
    ("TWTAUU", 5, "122.50", "2323.TW"), ("TWTAVUDetail", 4, "98 元/股", "2323.TW"),
    ("TWTAVUDetail", 4, "", "2323.TW"), ("TWTAVUDetail", 5, "1 股", "2323.TW"),
    ("revivt", 5, "123", "6173.TWO"), ("revivt", 4, "", "6173.TWO"),
    ("revivt", 3, "彌補虧損", "6173.TWO"), ("revivt", 2, "2", "6173.TWO"),
    ("TWTB8U", 3, "4.95", "6949.TW"), ("TWTB7U", 0, "115/12/10", "6949.TW"),
    ("TWTB7U", 1, "2330", "6949.TW"), ("TWTB7U", 2, "10", "6949.TW"),
    ("TWTB7U", 3, "0", "6949.TW"), ("TWTB7U", 4, "10", "6949.TW"),
    ("TWTB7U", 5, "6949,20261202,20261211", "6949.TW"), ("TWTB7U", 5, "4", "6949.TW"),
])
def test_unverified_action_terms_fail_closed(endpoint, index, value, symbol):
    reports = _action_reports()
    reports[endpoint]["data"][0][index] = value
    archive = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives[symbol.split(".")[1]]
    event, = archive.events_by_symbol[symbol]
    assert event["status"] == "unsupported"
    assert event["reason"] in {"unsupported_reduction", "unsupported_face_value", "invalid_terms"}


def test_face_value_requires_agreement_with_numeric_detail_quote():
    reports = _action_reports()
    reports["TWTB7U"]["fields"][3:5] = ["舊面額", "新面額"]
    reports["TWTB7U"]["data"][0][5] = "5.00"
    event, = collect_official_corporate_actions_archive(
        DAY, request_get=_getter(reports)).archives["TW"].events_by_symbol["6949.TW"]
    assert event["status"] == "supported" and event["price_factor"] == .05 and event["share_ratio"] == 20


@pytest.mark.parametrize("path,symbol", [("TWTAUU", "2323.TW"), ("TWTB8U", "6949.TW"), ("revivt", "6173.TWO")])
def test_missing_numeric_reference_is_not_proof(path, symbol):
    reports = _action_reports()
    report = reports[path]
    index = report["fields"].index("恢復買賣參考價")
    report["fields"].pop(index)
    for row in report["data"]:
        row.pop(index)
    archive = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives[symbol.split(".")[1]]
    assert archive.events_by_symbol[symbol][0]["status"] == "unsupported"


def test_legacy_archive_can_reuse_verified_terms_but_must_resolve_possible_halt_overlap():
    reports = _reports()
    legacy = CorporateActionsArchive("TW", date(2026, 1, 1), DAY, {
        "2885.TW": [{"effective_date": str(DAY), "kind": "stock_distribution", "status": "supported",
                     "previous_close": 100, "price_factor": .8, "share_ratio": 1.25}],
        "6176.TW": [{"effective_date": str(DAY), "kind": "reduction", "status": "supported",
                     "previous_close": 100, "price_factor": 1.225, "share_ratio": .8}],
    })
    calls = []
    for overlap in (False, True):
        if overlap:
            reports["TWT49U"]["data"].append(["115/12/02", "6176", "100", "1", "99", "息", "6176,20261202"])
        events = collect_official_corporate_actions_archive(
            DAY, request_get=_getter(reports, calls), existing_archives={"TW": legacy}).archives["TW"].events_by_symbol
        assert "2885" not in [p.get("STK_NO") for _, p in calls]
        assert any(k == "TWTAVUDetail" and p["STK_NO"] == "6176" for k, p in calls) == overlap
        reduction, = (e for e in events["6176.TW"] if e["kind"] == "reduction")
        assert reduction["status"] == ("unsupported" if overlap else "supported")


def test_legacy_stock_distribution_does_not_mask_changed_cash_notice():
    reports = _reports()
    legacy = CorporateActionsArchive("TW", date(2026, 1, 1), DAY, {
        "2885.TW": [{"effective_date": str(DAY), "kind": "stock_distribution", "status": "supported",
                     "previous_close": 100, "price_factor": .8, "share_ratio": 1.25}],
    })
    reports["TWT49U"]["data"][2][5] = "權息"
    events = collect_official_corporate_actions_archive(
        DAY, request_get=_getter(reports), existing_archives={"TW": legacy}).archives["TW"].events_by_symbol
    assert events["2885.TW"][0]["reason"] == "invalid_terms"


@pytest.mark.parametrize("fault", ["http", "json", "empty", "empty_rows", "stat", "timeout"])
def test_detail_unavailable_preserves_supported_events_on_revalidation(fault):
    reports = _action_reports()
    existing = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives
    # A change to a non-price column requires a new check of the notice.
    for endpoint in ("TWT49U", "TWTAUU", "TWTB8U"):
        reports[endpoint]["fields"].append("備註")
        for row in reports[endpoint]["data"]:
            row.append("更新")
    calls = []

    def failed_detail(url, **kwargs):
        if not url.endswith(("TWT49UDetail", "TWTAVUDetail", "TWTB7U")):
            return _getter(reports)(url, **kwargs)
        calls.append(url.rsplit("/", 1)[1])
        if fault == "timeout":
            raise TimeoutError()
        if fault == "json":
            return SimpleNamespace(status_code=200, json=Mock(side_effect=JSONDecodeError("invalid", "", 0)))
        body = {"empty": {}, "empty_rows": {"stat": "OK", "fields": [], "data": []},
                "stat": {"stat": "查詢過於頻繁"}}.get(fault)
        return SimpleNamespace(status_code=429 if fault == "http" else 200, json=lambda: body)

    for prior in (None, existing):
        calls.clear()
        events = collect_official_corporate_actions_archive(
            DAY, request_get=failed_detail, existing_archives=prior).archives["TW"].events_by_symbol
        assert set(calls) == {"TWT49UDetail", "TWTAVUDetail", "TWTB7U"}
        for symbol in ("2885.TW", "2323.TW", "6949.TW"):
            if prior is None:
                assert events[symbol][0]["reason"] == "detail_unavailable"
            else:
                assert events[symbol] == existing["TW"].events_by_symbol[symbol]


def test_changed_price_or_terms_require_fresh_verified_detail():
    reports = _action_reports()
    existing = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives
    reports["TWT49U"]["data"][2][2] = "101"
    reports["TWTAUU"]["data"][0][4] = "2323,20261102"
    reports["TWTAVUDetail"]["params"] = {"FILE_DATE": "20261101"}
    reports["TWTB8U"]["data"][0][3] = "4.50"
    events = collect_official_corporate_actions_archive(
        DAY, request_get=_getter(reports), existing_archives=existing).archives["TW"].events_by_symbol
    for symbol in ("2885.TW", "2323.TW", "6949.TW"):
        assert events[symbol][0]["reason"] == "invalid_terms"


def test_refresh_reuses_only_matching_supported_details_outside_transaction(db):
    reports = _action_reports()
    _refresh(db, reports=reports)
    old = load_official_corporate_actions_archives(db)
    db.rollback()
    calls = []
    result = refresh_official_corporate_actions_archive(
        db, as_of_date=DAY + timedelta(days=1), request_get=_getter(reports, calls, db))
    db.commit()
    assert result["status"] == "completed"
    assert [(path, p.get("STK_NO")) for path, p in calls if "startDate" not in p] == [
        ("TWT49UDetail", "1235"), ("TWTAVUDetail", "6177")]
    assert load_official_corporate_actions_archives(db)["TW"].events_by_symbol == old["TW"].events_by_symbol


def test_durable_refresh_reuses_previous_market_details(db, monkeypatch):
    reports = _action_reports()
    _refresh(db, reports=reports)
    calls = []
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: tomorrow)
    monkeypatch.setattr(OfficialTaiwanMarketBarProvider, "fetch_market",
                        lambda self, market, trade_date: [_bar(SYMBOL, trade_date)])
    monkeypatch.setattr(market_events, "build_corporate_actions_request_get",
                        lambda **kwargs: _getter(reports, calls, db))
    claim = SimpleNamespace(scope={"market": "TW"}, run_date=tomorrow)
    collected = WorkHandlers(db).collect_market_bars(claim)
    assert not db.in_transaction()
    assert collected.apply(db)["result"]["corporate_actions_archive"] == "refreshed"
    db.commit()
    assert [(path, p.get("STK_NO")) for path, p in calls if "startDate" not in p] == [
        ("TWT49UDetail", "1235"), ("TWTAVUDetail", "6177")]
    archives = load_official_corporate_actions_archives(db)
    assert archives["TW"].end_date == tomorrow and archives["TWO"].end_date == DAY


@pytest.mark.parametrize("column,changed", [(2, "99"), (4, "2323,20261102")])
def test_contradictory_notice_and_unavailable_detail_cannot_replace_verified_market(db, column, changed):
    reports = _action_reports()
    _refresh(db, reports=reports)
    previous = load_official_corporate_actions_archives(db)["TW"]
    db.rollback()
    reports["TWTAUU"]["data"][0][column] = changed
    reports["TWTAVUDetail"] = TimeoutError()
    result = _refresh(db, DAY + timedelta(days=1), reports)
    assert result["status"] == "partial" and result["markets_written"] == ["TWO"]
    assert load_official_corporate_actions_archives(db)["TW"] == previous


@pytest.mark.parametrize("path,symbol,empty", [
    ("TWTAUU", "2323.TW", True), ("TWTAUU", "2323.TW", False),
    ("TWT49U", "2330.TW", False), ("TWTB8U", "6949.TW", True),
    ("exDailyQ", "6488.TWO", False), ("revivt", "6173.TWO", True),
])
def test_missing_supported_event_preserves_only_affected_market(db, path, symbol, empty):
    reports = _action_reports()
    assert _refresh(db, reports=reports)["status"] == "completed"
    market = symbol.split(".")[1]
    previous = load_official_corporate_actions_archives(db)[market]
    assert previous.events_by_symbol[symbol][0]["status"] == "supported"
    reports[path]["data"] = [] if empty else reports[path]["data"][1:]
    if path == "TWTAUU" and not empty:
        # Same stock and date, but a dividend cannot stand in for a reduction.
        reports["TWT49U"]["data"].append(["115/12/11", "2323", "100", "1", "99", "息", "2323,20261211"])
    tomorrow = DAY + timedelta(days=1)
    result = _refresh(db, tomorrow, reports)
    assert result["status"] == "partial" and result["markets_written"] == (["TWO"] if market == "TW" else ["TW"])
    assert result["errors"] == [{"market": market, "dataset": path, "error": "ValueError"}]
    latest = load_official_corporate_actions_archives(db)[market]
    assert latest == previous
    bars = [_bar(symbol, date(2026, 11, 30)), _bar(symbol, tomorrow)]
    assert compute_official_adjusted_bars(symbol, bars, latest) == (None, "corporate_actions_archive_not_covered")


def test_supported_event_can_drop_only_after_leaving_lookback(db):
    reports = _reports()
    reports["TWT49U"]["data"].append(["114/11/06", "2317", "100", "3", "97", "息", "2317,20251106"])
    assert _refresh(db, reports=reports)["status"] == "completed"
    previous = load_official_corporate_actions_archives(db)["TW"]
    event, = previous.events_by_symbol["2317.TW"]
    assert event["status"] == "supported" and event["effective_date"] == str(DAY - timedelta(days=400))
    assert _refresh(db)["status"] == "partial"
    assert _refresh(db, DAY + timedelta(days=1))["status"] == "completed"
    assert "2317.TW" not in load_official_corporate_actions_archives(db)["TW"].events_by_symbol


def test_compounds_only_later_events_even_when_archive_is_unsorted():
    bars = [_bar(day=DAY-timedelta(days=i)) for i in reversed(range(4))]
    def event(i, factor, ratio):
        return dict(status="supported", effective_date=str(bars[i].trade_date), previous_close=100,
                    price_factor=factor, share_ratio=ratio)
    events = [event(3, .9, 1.1), event(0, .6, 1), event(1, .8, 1.25)]
    archive = CorporateActionsArchive("TW", bars[0].trade_date, DAY, {SYMBOL: events})
    adjusted, info = compute_official_adjusted_bars(SYMBOL, bars, archive)
    assert info["events_applied"] == 2
    assert [b.close for b in adjusted] == [72, 90, 90, 100]
    assert [b.volume for b in adjusted] == [1376, 1101, 1101, 1001]


def test_coverage_bad_prices_unsupported_and_anchor_disagreement_fail_closed():
    first = DAY-timedelta(days=1)
    bars = [_bar(day=first), _bar()]
    archive = collect_official_corporate_actions_archive(DAY, request_get=_getter(_reports())).archives["TW"]
    for missing in (None, replace(archive, start_date=DAY), replace(archive, end_date=first)):
        assert compute_official_adjusted_bars(SYMBOL, bars, missing) == (None, "corporate_actions_archive_not_covered")
    for invalid in (dict(volume=-1), dict(high=98), dict(low=101), dict(close=float("nan")),
                    dict(open=0), dict(is_final=False), dict(symbol="1101.TW")):
        assert compute_official_adjusted_bars(SYMBOL, [replace(bars[0], **invalid), bars[1]], archive)[0] is None
    for symbol in ("AAPL", "0050.TW", "4321.TW"):
        assert compute_official_adjusted_bars(symbol, [_bar(symbol, first), _bar(symbol)], archive)[0] is None
    assert compute_official_adjusted_bars(SYMBOL, [], archive)[0] is None
    assert compute_official_adjusted_bars(SYMBOL, [_bar(day=first, price=101), bars[1]], archive) == (
        None, "corporate_action_anchor_mismatch")
    archive.events_by_symbol[SYMBOL] *= 2
    assert compute_official_adjusted_bars(SYMBOL, bars, archive) == (None, "corporate_action_anchor_mismatch")


@pytest.mark.parametrize("fault", ["timeout", "range", "count", "invalid_status"])
def test_failed_market_never_replaces_valid_archive(db, fault):
    assert _refresh(db)["status"] == "completed"
    reports = _reports()
    if fault == "count":
        reports["revivt"]["totalCount"] = 7
    elif fault == "range":
        reports["TWT49U"]["endDate"] = "20251201"
    elif fault == "invalid_status":
        reports["TWT49U"]["stat"] = "ok"
    else:
        reports["TWTB8U"] = TimeoutError("private transport details")
    result = _refresh(db, DAY+timedelta(days=1), reports)
    failed = "TWO" if fault == "count" else "TW"
    assert result["status"] == "partial" and result["errors"][0]["market"] == failed
    assert "private transport" not in str(result)
    latest = load_official_corporate_actions_archives(db)
    assert latest[failed].end_date == DAY
    assert latest["TW" if failed == "TWO" else "TWO"].end_date == DAY+timedelta(days=1)
    _refresh(db)
    assert load_official_corporate_actions_archives(db) == latest


@pytest.mark.parametrize("path", ["TWT49U", "TWTAUU", "TWTB8U"])
def test_undated_empty_report_preserves_tw_archive_and_refreshes_two(db, path):
    assert _refresh(db)["status"] == "completed"
    previous = load_official_corporate_actions_archives(db)["TW"]
    tomorrow = DAY + timedelta(days=1)
    result = _refresh(db, tomorrow, _reports() | {path: EMPTY_STATUS})
    assert result["status"] == "partial" and result["markets_written"] == ["TWO"]
    assert result["errors"][0]["market"] == "TW" and result["errors"][0]["dataset"] == path
    latest = load_official_corporate_actions_archives(db)
    assert latest["TW"] == previous
    assert latest["TWO"].end_date == tomorrow


def test_dated_empty_twse_reports_are_valid():
    reports = _reports()
    for path in ("TWT49U", "TWTAUU", "TWTB8U"):
        reports[path]["data"] = []
    reports["TWT49U"]["params"] = {"startDate": "20251106", "endDate": "20261211"}
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports))
    assert not batch.errors and batch.archives["TW"].events_by_symbol == {}


@pytest.mark.parametrize("field", ["停止買賣前收盤價格", "減資原因", "詳細資料"])
def test_empty_twse_reduction_report_requires_all_terms(field):
    reports = _reports()
    reports["TWTAUU"]["data"] = []
    reports["TWTAUU"]["fields"].remove(field)
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports))
    assert "TW" not in batch.archives and batch.errors[0]["dataset"] == "TWTAUU"


@pytest.mark.parametrize("path", ["TWT49U", "TWTAUU", "TWTB8U"])
@pytest.mark.parametrize("params", [None, {"startDate": "20251106", "endDate": "20261210"}])
def test_invalid_twse_params_override_other_date_echoes(path, params):
    reports = _reports()
    reports[path]["params"] = params
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports))
    assert "TW" not in batch.archives and batch.errors[0]["dataset"] == path


@pytest.mark.parametrize("quote", [None, "", "0", "--", "97"])
def test_tpex_rights_require_verifiable_reference_prices(quote):
    reports = _reports()
    report = reports["exDailyQ"]
    if quote is None:
        report["fields"].remove("除權息參考價")
        for row in report["data"]:
            row.pop()
    else:
        for row in report["data"][1:3]:
            row[-1] = quote
    archive = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives["TWO"]
    assert archive.events_by_symbol[OTC][0]["status"] == "supported"
    for symbol in ("6489.TWO", "6490.TWO"):
        assert archive.events_by_symbol[symbol][0]["status"] == "unsupported"
        bars = [_bar(symbol, DAY-timedelta(days=1)), _bar(symbol)]
        assert compute_official_adjusted_bars(symbol, bars, archive) == (None, "unsupported_corporate_action")


@pytest.mark.parametrize("difference,status", [("0.01", "supported"), ("0.02", "unsupported")])
def test_reference_price_tolerance(difference, status):
    reports = _reports()
    reports["TWT49U"]["data"][0][4] = str(97 + Decimal(difference))
    reports["exDailyQ"]["data"][0][-1] = str(95 + Decimal(difference))
    archives = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports)).archives
    assert archives["TW"].events_by_symbol[SYMBOL][0]["status"] == status
    assert archives["TWO"].events_by_symbol[OTC][0]["status"] == status


@pytest.mark.parametrize("anchor,previous,accepted", [
    (5, 5.04, False), (5, 5.01, True), (5, 5.011, False),
    (4, 4.008, True), (4, 4.009, False), (100, 100.02, False),
])
def test_previous_close_must_meet_both_anchor_limits(anchor, previous, accepted):
    bars = [_bar(day=DAY-timedelta(days=1), price=anchor), _bar(price=anchor)]
    event = dict(status="supported", effective_date=str(DAY), previous_close=previous,
                 price_factor=.95, share_ratio=1)
    archive = CorporateActionsArchive("TW", bars[0].trade_date, DAY, {SYMBOL: [event]})
    adjusted, info = compute_official_adjusted_bars(SYMBOL, bars, archive)
    if accepted:
        assert adjusted and info["events_applied"] == 1
    else:
        assert (adjusted, info) == (None, "corporate_action_anchor_mismatch")


def test_unverifiable_terms_or_details_block_only_the_affected_stock():
    reports = _reports()
    reports["TWT49U"]["data"][0][4] = "95"
    reports["2885"] = TimeoutError()
    reports["3706"]["data"][0][0] = "9999"
    reports["TWTAVUDetail"]["data"][0][5] = "1 股"
    reports["exDailyQ"]["data"][0][5] = "--"
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(reports))
    assert set(batch.archives) == {"TW", "TWO"}
    for symbol in (SYMBOL, "2885.TW", "3706.TW", "6176.TW", OTC):
        event = batch.archives[symbol.split(".")[1]].events_by_symbol[symbol][0]
        assert event["status"] == "unsupported" and event["reason"]


@pytest.mark.parametrize("mode", ["official_only", "official_first"])
def test_radar_prepares_the_full_window_and_never_reads_again(db, mode):
    _seed(db)
    _seed(db, OTC, DAY-timedelta(days=1))
    _refresh(db)
    fallback = Mock(spec=YFinanceBatchTechnicalFetcher)
    fetcher = LocalFirstBatchTechnicalFetcher(db, provider_mode=mode, fallback_fetcher=fallback)
    # The latest official BIGINT volume must survive even above float's exact integer range.
    latest = replace(_bar(price=94), volume=2**53+1)
    fetcher.prepare_fetch([SYMBOL, OTC], run_date=DAY, official_bars=[latest, _bar(OTC, price=92)])
    db.rollback()
    results = fetcher.fetch([SYMBOL, OTC], run_date=DAY)
    assert not db.in_transaction()
    fallback.fetch.assert_not_called()
    assert results[SYMBOL]["ohlcv"]["volume"] == latest.volume
    for symbol, close, previous in ((SYMBOL, 94, 97), (OTC, 92, 95)):
        payload = results[symbol]
        assert payload["ohlcv"]["close"] == close and payload["ohlcv"]["previous_close"] == previous
        assert payload["source_provenance"] == {
            "provider": "taiwan_daily_bars", "adjustment_provider": "official_corporate_actions",
            "events_applied": 1, "archive_coverage": {"start_date": "2025-11-06", "end_date": str(DAY)}}
        assert payload["signal_quote"]["price_basis"] == "adjusted_price"
        assert payload["signal_quote"]["provider"] == _bar(symbol).source_provider
        assert valid_raw_quote(payload, symbol, DAY)


@pytest.mark.parametrize("stage,symbol", [("ohlcv", SYMBOL), ("managed-raw", OTC)])
def test_durable_technical_stage_persists_official_adjustments(db, monkeypatch, stage, symbol):
    from ai_stock_sentinel.daily_radar import pipeline_support
    from ai_stock_sentinel.daily_radar.jobs import prepared_generation

    monkeypatch.setenv("DAILY_RADAR_TW_OHLCV_PROVIDER_MODE", "official_first")
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "true")
    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", "true")
    monkeypatch.setattr(pipeline_support, "resolve_symbol_industry", lambda symbol: "半導體")
    monkeypatch.setattr(YFinanceBatchTechnicalFetcher, "fetch", lambda *a, **kw: pytest.fail("unexpected fallback"))
    _seed(db, symbol)
    _refresh(db)
    prepared = DailyRadarPreparedRun(run_date=DAY, market="TW", selected_symbols=[SYMBOL], universe=[], symbol_count=1)
    db.add(prepared)
    db.flush()
    scope = {"symbol": symbol, "generation": prepared_generation(prepared)}
    if stage == "managed-raw":
        scope["managed_symbols"] = [symbol]
    result = _run_durable_stage(db, stage, scope)
    assert result["target_ready"] is True
    row = db.scalar(select(StockRawData).where(StockRawData.symbol == symbol, StockRawData.record_date == DAY))
    assert row.raw_data_is_final
    assert row.technical["source_provenance"]["adjustment_provider"] == "official_corporate_actions"
    assert row.technical["ohlcv"]["previous_close"] == (97 if symbol == SYMBOL else 95)


def test_durable_technical_cache_tracks_archive_coverage_and_symbol_events(db, monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_TW_OHLCV_PROVIDER_MODE", "official_first")
    _seed(db)
    fallback = Mock(spec=YFinanceBatchTechnicalFetcher)
    fallback.fetch.return_value = {SYMBOL: {"source_provider": "yfinance"}}
    claim = SimpleNamespace(scope={"symbol": SYMBOL}, run_date=DAY)

    def capture():
        fetcher = LocalFirstBatchTechnicalFetcher(db, fallback_fetcher=fallback)
        collection = prepare_daily_radar_raw_payloads(db, DAY, [SYMBOL], technical_fetcher=fetcher)
        db.rollback()
        payloads, _ = WorkHandlers(db)._capture_technical_payloads(collection, claim)
        return payloads[SYMBOL]

    assert capture()["source_provider"] == "yfinance"
    _refresh(db)
    official = capture()
    assert official["source_provenance"]["adjustment_provider"] == "official_corporate_actions"
    assert official["ohlcv"]["previous_close"] == 97
    reports = _reports()
    reports["TWT49U"]["data"][0][3:5] = ["4", "96"]
    _refresh(db, reports=reports)
    assert capture()["ohlcv"]["previous_close"] == 96
    fallback.fetch.assert_called_once_with([SYMBOL], run_date=DAY)
    snapshots = db.scalars(select(RadarSourceSnapshot).order_by(RadarSourceSnapshot.id)).all()
    assert len({row.request_hash for row in snapshots}) == 3
    assert snapshots[0].request["params"]["corporate_actions_archive"] == {"covered": False}
    latest = load_official_corporate_actions_archives(db)["TW"]
    assert snapshots[-1].request["params"]["corporate_actions_archive"] == {
        "covered": True, "start_date": str(latest.start_date), "end_date": str(DAY),
        "events_sha256": fingerprint(latest.events_by_symbol[SYMBOL]),
    }


def test_durable_technical_cache_requires_archive_coverage_from_first_bar(db):
    _seed(db)
    fallback = Mock(spec=YFinanceBatchTechnicalFetcher)
    fallback.fetch.return_value = {SYMBOL: {"source_provider": "yfinance"}}
    fetcher = LocalFirstBatchTechnicalFetcher(db, provider_mode="official_first", fallback_fetcher=fallback)
    collection = prepare_daily_radar_raw_payloads(db, DAY, [SYMBOL], technical_fetcher=fetcher)
    db.rollback()
    first_date = fetcher._history.unadjusted[SYMBOL][0].trade_date
    fetcher._history.archives["TW"] = CorporateActionsArchive("TW", first_date + timedelta(days=1), DAY, {})
    claim = SimpleNamespace(scope={"symbol": SYMBOL}, run_date=DAY)
    payloads, _ = WorkHandlers(db)._capture_technical_payloads(collection, claim)
    assert payloads[SYMBOL]["source_provider"] == "yfinance"
    snapshot = db.scalars(select(RadarSourceSnapshot)).one()
    assert snapshot.request["params"]["corporate_actions_archive"] == {"covered": False}


@pytest.mark.parametrize("symbol,reason", [(SYMBOL, "corporate_actions_archive_not_covered"),
                                           ("4321.TW", "unsupported_corporate_action")])
def test_radar_only_falls_back_for_ineligible_symbols(db, symbol, reason, monkeypatch):
    _seed(db, symbol)
    if symbol != SYMBOL:
        _refresh(db)
    else:
        result = _refresh(db, reports=_reports() | {"TWT49U": EMPTY_STATUS})
        assert result["markets_written"] == ["TWO"] and result["errors"][0]["dataset"] == "TWT49U"
    fetch = Mock(return_value={symbol: {"source_provider": "yfinance"}})
    monkeypatch.setattr(YFinanceBatchTechnicalFetcher, "fetch", fetch)
    radar = LocalFirstBatchTechnicalFetcher(db, provider_mode="official_first")
    assert radar.fetch([symbol], run_date=DAY)[symbol]["source_provider"] == "yfinance"
    fetch.assert_called_once_with([symbol], run_date=DAY)
    assert radar.diagnostics[symbol]["official_adjustment"] == reason
    assert not LocalFirstBatchTechnicalFetcher(db, provider_mode="official_only").fetch([symbol], run_date=DAY)
    assert fetch.call_count == 1


@pytest.mark.parametrize("days_after,clock,symbol,covered,official", [
    (0, "13:30", SYMBOL, True, True), (1, "17:00", OTC, True, True), (2, "17:00", SYMBOL, True, True),
    (0, "13:29", SYMBOL, True, False), (3, "13:35", SYMBOL, True, False),
    (0, "17:00", SYMBOL, False, False), (0, "17:00", "4321.TW", True, False),
    (0, "17:00", "AAPL", True, False),
])
def test_analyze_uses_crawl_node_only_on_miss(db, monkeypatch, days_after, clock, symbol, covered, official):
    if symbol != "AAPL":
        _seed(db, symbol)
    if covered:
        _refresh(db)
    else:
        result = _refresh(db, reports=_reports() | {"TWT49U": EMPTY_STATUS})
        assert result["markets_written"] == ["TWO"] and result["errors"][0]["dataset"] == "TWT49U"
    today = DAY + timedelta(days=days_after)
    now = datetime.fromisoformat(f"{today}T{clock}:00+08:00")
    monkeypatch.setattr(analysis, "datetime", SimpleNamespace(now=lambda tz: now))
    monkeypatch.setattr(analysis, "_today_taipei", lambda: today)
    exists = Mock()
    monkeypatch.setattr(analysis, "_check_symbol_exists", exists)
    monkeypatch.setattr(analysis, "resolve_symbol_name", lambda _: "甲")
    monkeypatch.setattr(analysis, "_with_analyze_response_contexts", lambda response, *a, **k: response)
    monkeypatch.setattr(analysis, "fetch_and_store_raw_data", Mock())
    monkeypatch.setattr(analysis, "backfill_yesterday_indicators", Mock())
    monkeypatch.setattr(analysis, "load_yesterday_context", lambda *a: None)
    crawler = Mock()
    crawler.fetch_basic_snapshot.return_value = StockSnapshot(
        symbol, "USD" if symbol == "AAPL" else "TWD", 111, 110, 110, 112, 109, 5, [110, 111], now.isoformat())
    graph = SimpleNamespace(invoke=lambda state: state | crawl_node(state, crawler=crawler))
    if symbol == "AAPL":
        # AnalyzeRequest rejects US tickers at HTTP validation (test_api.py).
        # Exercise the handler's fallback independently of that public restriction.
        payload = SimpleNamespace(symbol=symbol, should_persist_result=False)
        data = analysis.analyze(payload, graph, db, SimpleNamespace(id=1)).model_dump()
        exists.assert_called_once_with(symbol)
    else:
        monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(id=1))
        monkeypatch.setitem(app.dependency_overrides, analysis.get_graph, lambda: graph)
        response = TestClient(app).post("/analyze", json={"symbol": symbol, "persist_result": False})
        assert response.status_code == 200
        exists.assert_not_called()
        data = response.json()
    snapshot = data["snapshot"]
    if official:
        crawler.fetch_basic_snapshot.assert_not_called()
        assert "official_taiwan_bars" in data["data_sources"] and "yfinance" not in data["data_sources"]
        assert snapshot["history_source"] == "official_adjusted_bars"
        assert snapshot["history_adjustment"] == "official_corporate_actions"
        assert snapshot["volume_source"] == "history_fallback"
        assert snapshot["exchange"] == ("TWSE" if symbol == SYMBOL else "TPEX")
        assert snapshot["current_price"] == 100 and snapshot["previous_close"] == (97 if symbol == SYMBOL else 95)
        assert snapshot["data_dates"]["ohlcv"] == str(DAY)
        for field in ("open", "high", "low", "close", "volume"):
            assert len(snapshot[f"recent_{field}s"]) == 65
            assert snapshot[f"recent_{field}_dates"] == snapshot["recent_close_dates"]
    else:
        crawler.fetch_basic_snapshot.assert_called_once_with(symbol=symbol)
        assert snapshot["current_price"] == 111 and "yfinance" in data["data_sources"]


def test_non_taiwan_symbols_never_use_official_archives(db):
    assert not has_local_taiwan_symbol(db, "AAPL")
    assert build_official_taiwan_snapshot(db, "AAPL", today=DAY) is None
    assert not db.in_transaction()
    fallback = Mock(spec=YFinanceBatchTechnicalFetcher)
    fallback.fetch.return_value = {"AAPL": {"source_provider": "yfinance"}}
    fetcher = LocalFirstBatchTechnicalFetcher(db, provider_mode="official_first", fallback_fetcher=fallback)
    assert fetcher.fetch(["AAPL"], run_date=DAY)["AAPL"]["source_provider"] == "yfinance"


def test_snapshot_rejects_short_history_or_symbol_behind_the_market(db):
    _refresh(db)
    _seed(db, end=DAY-timedelta(days=1))
    _seed(db, "1101.TW", n=59)
    for symbol in (SYMBOL, "1101.TW"):
        assert has_local_taiwan_symbol(db, symbol, today=DAY)
        assert build_official_taiwan_snapshot(db, symbol, today=DAY) is None
    assert build_official_taiwan_snapshot(db, SYMBOL, today=DAY+timedelta(days=8)) is None


@pytest.mark.parametrize("days_back,proof,accepted", [
    (0, "none", True), (1, "open", False), (1, "closed", True), (1, "none", False),
    (1, "incomplete", False), (1, "conflict", False), (2, "closed", False), (7, "week_closed", False),
])
def test_weekend_snapshot_requires_friday_or_proven_last_session(db, days_back, proof, accepted):
    saturday = DAY + timedelta(days=1)
    latest = DAY - timedelta(days=days_back)
    _seed(db, end=latest)
    _refresh(db)
    if proof != "none":
        through = DAY - timedelta(days=1) if proof == "incomplete" else DAY
        closed = (DAY,) if proof == "closed" else ()
        if proof == "week_closed":
            closed = tuple(DAY - timedelta(days=i) for i in range(5))
        calendars = [calendar(DAY-timedelta(days=7), through, closed)]
        if proof == "conflict":
            calendars.append(calendar(DAY-timedelta(days=7), saturday, closed=(DAY,)))
        for evidence in calendars:
            db.add(DailyRadarPreparedRun(run_date=evidence.through, market="TW", selected_symbols=[],
                universe=[], symbol_count=0, step_statuses={CALENDAR_STEP: evidence.payload()}))
        db.commit()
    snapshot = build_official_taiwan_snapshot(db, SYMBOL, today=saturday)
    if accepted:
        assert snapshot and snapshot.data_dates["ohlcv"] == str(latest)
        profile = build_technical_profile_from_snapshot(asdict(snapshot), is_final=True)
        context = profile["technical_indicators"]["input_context"]
        assert context["volume_source"] == "history_fallback"
        assert context["volume_data_date"] == str(latest)
        assert context["volume_state"] == "full_day"
    else:
        assert snapshot is None


def test_stale_symbol_still_requires_existence_check(db, monkeypatch):
    _seed(db, n=1)
    today = DAY + timedelta(days=31)
    assert not has_local_taiwan_symbol(db, SYMBOL, today=DAY-timedelta(days=1))
    assert has_local_taiwan_symbol(db, SYMBOL, today=today-timedelta(days=1))
    assert not has_local_taiwan_symbol(db, SYMBOL, today=today)
    monkeypatch.setattr(analysis, "_today_taipei", lambda: today)
    exists = Mock(return_value=False)
    monkeypatch.setattr(analysis, "check_symbol_exists", exists)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(id=1))
    monkeypatch.setitem(app.dependency_overrides, analysis.get_graph, lambda: Mock())
    response = TestClient(app).post("/analyze", json={"symbol": SYMBOL, "persist_result": False})
    assert response.status_code == 404
    exists.assert_called_once_with(SYMBOL)


def test_future_archive_cannot_replace_latest_or_block_next_refresh(db, monkeypatch):
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.official_adjusted_bars.today_taipei", lambda: DAY)
    _refresh(db)
    before = load_official_corporate_actions_archives(db)
    future = DAY + timedelta(days=15)
    get = Mock()
    skipped = refresh_official_corporate_actions_archive(db, as_of_date=future, request_get=get)
    assert skipped == {"status": "skipped", "reason": "future_as_of_date_rejected",
                       "markets_written": [], "records_written": 0, "errors": []}
    get.assert_not_called()
    batch = collect_official_corporate_actions_archive(future, request_get=_getter(_reports()))
    # A future second market must also prevent a partial write of the first one.
    batch.archives["TW"] = replace(before["TW"], events_by_symbol={})
    assert persist_official_corporate_actions_archive(db, batch, max_as_of_date=DAY) == skipped
    db.commit()
    assert load_official_corporate_actions_archives(db) == before
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.official_adjusted_bars.today_taipei", lambda: tomorrow)
    assert _refresh(db, tomorrow)["markets_written"] == ["TW", "TWO"]
    assert {a.end_date for a in load_official_corporate_actions_archives(db).values()} == {tomorrow}


@pytest.mark.parametrize("endpoint", ["refresh-market-events", "refresh-market-bars"])
def test_archive_budget_is_not_an_http_query_parameter(endpoint):
    operation = app.openapi()["paths"][f"/internal/daily-radar/{endpoint}"]["post"]
    query = {p["name"] for p in operation.get("parameters", []) if p["in"] == "query"}
    assert query.isdisjoint({"budget_seconds", "max_attempts"})


def test_only_durable_archive_caps_timeout_and_attempts_to_remaining_budget(monkeypatch):
    clock = Mock(return_value=0.0)
    request = Mock()
    monkeypatch.setattr(market_events, "monotonic", clock)
    monkeypatch.setattr(market_events, "official_request_get", request)
    durable_get = market_events.build_corporate_actions_request_get(budget_seconds=90.0, max_attempts=1)
    endpoint_get = market_events.get_corporate_actions_request_get()

    durable_get("archive", timeout=5)
    request.assert_called_once_with("archive", timeout=5, max_attempts=1)
    clock.return_value = 89.5
    durable_get("archive", timeout=15)
    request.assert_called_with("archive", timeout=0.5, max_attempts=1)
    clock.return_value = 90.0
    with pytest.raises(market_events.ArchiveDeadlineExceeded):
        durable_get("archive")
    assert request.call_count == 2

    clock.return_value = 239.5
    endpoint_get("archive", timeout=15)
    request.assert_called_with("archive", timeout=15)
    clock.return_value = 240.0
    with pytest.raises(market_events.ArchiveDeadlineExceeded):
        endpoint_get("archive")
    assert request.call_count == 3


def test_single_day_bars_refresh_only_when_needed_and_outside_the_transaction(db, monkeypatch):
    calls = []
    get = _getter(_reports(), calls, db)
    provider = SimpleNamespace(fetch_market=lambda market, trade_date: [
        _bar(SYMBOL if market == "TW" else OTC, trade_date)])
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-only")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, dependencies.get_taiwan_market_bar_provider, lambda: provider)
    monkeypatch.setitem(app.dependency_overrides, market_events.get_corporate_actions_request_get, lambda: get)
    client = TestClient(app, headers={"X-Internal-Token": "test-only"})
    path = "/internal/daily-radar/refresh-market-bars"
    result = client.post(path, json={"start_date": "2026-12-10", "end_date": str(DAY)})
    assert result.json()["status"] == "completed" and not calls
    monkeypatch.setattr(dependencies, "_backend_today", lambda: DAY-timedelta(days=1))
    future = client.post(path, json={"run_date": str(DAY)}).json()
    assert future["corporate_actions_archive"]["reason"] == "future_as_of_date_rejected"
    assert not calls and not load_official_corporate_actions_archives(db)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: DAY)
    assert client.post(path, json={"run_date": str(DAY)}).json()["status"] == "completed"
    assert calls and set(load_official_corporate_actions_archives(db)) == {"TW", "TWO"}
    calls.clear()
    assert client.post(path, json={"run_date": str(DAY)}).json()["status"] == "completed"
    assert not calls


@pytest.mark.parametrize("case,status", [
    ("missing", "refreshed"), ("covered", "reused"), ("historical", "skipped"),
    ("future", "skipped"), ("timeout", "failed"), ("exception", "failed"),
])
def test_durable_market_bars_archive_refresh(db, monkeypatch, case, status, caplog):
    scope = {"market": "TWO"}
    trade_date = DAY
    if case == "historical":
        trade_date -= timedelta(days=1)
        scope["trade_date"] = str(trade_date)
    if case == "covered":
        _refresh(db)
    today = DAY - timedelta(days=1) if case == "future" else DAY
    monkeypatch.setattr(dependencies, "_backend_today", lambda: today)
    calls = []
    clock = [0.0]
    get = _getter(_reports(), calls, db)

    def fetch_bars(self, *, market, trade_date):
        assert not db.in_transaction() and not calls
        return [_bar(OTC, trade_date)]

    def request(url, *, max_attempts, **kwargs):
        assert max_attempts == 1
        if case == "timeout":
            clock[0] += 90
        return get(url, **kwargs)

    factory = Mock(wraps=market_events.build_corporate_actions_request_get)
    if case == "exception":
        factory.side_effect = TimeoutError("transport unavailable")
    monkeypatch.setattr(OfficialTaiwanMarketBarProvider, "fetch_market", fetch_bars)
    monkeypatch.setattr(market_events, "build_corporate_actions_request_get", factory)
    monkeypatch.setattr(market_events, "monotonic", lambda: clock[0])
    monkeypatch.setattr(market_events, "official_request_get", request)
    result = _run_durable_stage(db, "market-bars", scope, handlers=WorkHandlers(db))
    assert result["records_written"] == 1
    bar = db.scalar(select(TaiwanDailyBar))
    assert (bar.symbol, bar.trade_date, bar.is_final) == (OTC, trade_date, True)
    assert result["corporate_actions_archive"] == status
    archives = load_official_corporate_actions_archives(db)
    if case in {"covered", "historical", "future"}:
        factory.assert_not_called()
        assert not calls
        assert set(archives) == ({"TW", "TWO"} if case == "covered" else set())
    else:
        factory.assert_called_once_with(budget_seconds=90.0, max_attempts=1)
        if case == "missing":
            assert [endpoint for endpoint, _ in calls] == ["exDailyQ", "revivt"]
            assert set(archives) == {"TWO"} and archives["TWO"].end_date == trade_date
        else:
            assert not archives
            assert len(calls) == (1 if case == "timeout" else 0)
            assert any(record.levelname == "WARNING" for record in caplog.records)


def test_events_route_preserves_primary_counts_and_also_commits_archive(db, monkeypatch):
    from test_market_events import DAY as event_day, PATH, _reports as announcements, _transport
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(dependencies, "_backend_today", lambda: event_day)
    monkeypatch.setattr(market_events, "official_request_get", _transport(announcements(), {}))
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, market_events.get_corporate_actions_request_get,
                        lambda: _getter(_reports(), db=db))
    response = TestClient(app).post(PATH, headers={"X-Internal-Token": "test-only"})
    data = response.json()
    assert data["status"] == "completed" and data["datasets_succeeded"] == 6
    assert data["corporate_actions_archive"]["markets_written"] == ["TW", "TWO"]
    db.rollback()
    assert {a.end_date for a in load_official_corporate_actions_archives(db).values()} == {event_day}


def test_archive_deadline_stops_before_overwriting_partial_market(db, monkeypatch):
    # Keep a second detail outstanding when the first uncached request runs out of time.
    _refresh(db, reports=_reports() | {"2885": TimeoutError()})
    now = [0]
    get = _getter(_reports())
    def slow(url, **kwargs):
        if url.endswith("TWT49UDetail"):
            now[0] = 300
        return get(url, **kwargs)
    monkeypatch.setattr(market_events, "monotonic", lambda: now[0])
    monkeypatch.setattr(market_events, "official_request_get", slow)
    result = refresh_official_corporate_actions_archive(
        db, as_of_date=DAY+timedelta(days=1), request_get=market_events.get_corporate_actions_request_get())
    assert result["status"] == "failed" and not result["markets_written"]
    assert {a.end_date for a in load_official_corporate_actions_archives(db).values()} == {DAY}


def test_legacy_adjusted_rows_still_have_priority_over_yahoo(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import raw_data
    _seed(db)
    read = raw_data.get_taiwan_daily_bars
    def legacy(session, **kwargs):
        rows = read(session, **(kwargs | {"adjustment_mode": "unadjusted"}))
        if kwargs["adjustment_mode"] == "adjusted":
            for row in rows:
                session.expunge(row)
                row.adjustment_mode = "adjusted"
                row.close = Decimal(99)
        return rows
    monkeypatch.setattr(raw_data, "get_taiwan_daily_bars", legacy)
    fallback = Mock(spec=YFinanceBatchTechnicalFetcher)
    radar = LocalFirstBatchTechnicalFetcher(db, provider_mode="official_first", fallback_fetcher=fallback)
    result = radar.fetch([SYMBOL], run_date=DAY)
    assert result[SYMBOL]["ohlcv"]["close"] == 99
    assert "source_provenance" not in result[SYMBOL]
    fallback.fetch.assert_not_called()


def test_missing_optional_tables_leave_caller_session_usable():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        assert not has_local_taiwan_symbol(session, SYMBOL)
        assert build_official_taiwan_snapshot(session, SYMBOL, today=DAY) is None
        assert load_official_corporate_actions_archives(session) == {}
        assert session.scalar(select(1)) == 1
    engine.dispose()


def test_postgres_upsert_uses_the_existing_replay_constraint():
    from sqlalchemy.dialects import postgresql
    session = Mock()
    session.get_bind.return_value.dialect.name = "postgresql"
    batch = collect_official_corporate_actions_archive(DAY, request_get=_getter(_reports()))
    persist_official_corporate_actions_archive(session, batch)
    assert session.execute.call_count == 2
    for call in session.execute.call_args_list:
        statement = call.args[0].compile(dialect=postgresql.dialect())
        assert "ON CONFLICT (symbol, context_type, replay_key) DO UPDATE" in str(statement)
        assert len(statement.params["symbol"]) <= 20
