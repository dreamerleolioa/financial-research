"""Replay public 2026-11-04 OHLC, action reports and Yahoo chart data."""
import json
from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider, _mark_conflicts
from ai_stock_sentinel.daily_radar import research_validation
from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION, run_research_validation
from ai_stock_sentinel.daily_radar.schemas import DailyRadarForwardValidationRunRequest
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult as Result
from test_daily_radar_forward_validation import _add_candidate, _add_run
from test_forward_validation_memory import engine_with_tables


TARGET = date(2026, 11, 4)
FIELDS = ("open", "high", "low", "close", "volume", "dividends", "stock_splits")
HALT_DAYS = ["2026-10-07", "2026-10-08", *(f"2026-10-{d}" for d in range(12, 17))]
CASES = [
    ("2885.TW", date(2026, 8, 5), 60, "stock_distribution_in_window", 8),
    ("3706.TW", date(2026, 8, 5), 60, "stock_distribution_in_window", 24),
    ("6173.TWO", date(2026, 10, 2), 20, "cash_reduction_halt_in_window", 2),
]


def _iso_roc(value):
    y, m, d = value.split("/")
    return str(date(int(y) + 1911, int(m), int(d)))


def loss_reduction_case(symbol):
    """Synthetic prices and exchange reports for the November and December halts."""
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_radar_price_acceptance import CANDIDATE, bar

    code, market = symbol.split(".")
    listed = market == "TW"
    if listed:
        days = [date(2026, 12, d) for d in (9, 10, 11, 14, 15, 16, 17, 18, 21)]
        resume, halt = "115/12/21", "115/12/11"
    else:
        days = [date(2026, 11, d) for d in (3, 4, 5, 6, 9, 10, 11, 12, 13, 16)]
        resume, halt = "115/11/16", "115/11/05"

    def report(fields, *rows):
        return {"stat": "OK", "fields": fields.split(), "data": list(rows)}

    if listed:
        reports = {
            "TWT49U": report("資料日期 股票代號 除權息前收盤價 權/息 詳細資料 權值+息值"),
            "TWTB8U": report("恢復買賣日期 股票代號"),
            "TWTAUU": report("恢復買賣日期 股票代號 停止買賣前收盤價格 減資原因 詳細資料 恢復買賣參考價",
                             [resume, code, "100", "彌補虧損", f"{code},20261209", "125"]),
            "TWTAVUDetail": report(
                "股票代號： 停止買賣日期： 每壹仟股換發新股票： 每股退還股款： 原股每股配發現金股利： "
                "減資並(有償)現金增資： 每股認購金額： 按股東持股比例每千股認購：",
                [code, halt, "800 股", "0.000000 元/股", "0 元/股", "0 股", "0 元/股", "0 股"]),
        }
    else:
        cells = {"股票代號/股票名稱:": code + "/測試", "恢復買賣日期:": resume, "停止買賣日期:": halt,
                 "每壹仟股換發新股票:": "800 股", "每股退還股款:": "0.00000000 元/股",
                 "現金增資總股數:": "NA", "現金增資認購價:": "NA", "現金增資配股率:": "NA"}
        html = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in cells.items())
        reports = {
            "exDailyQ": report("除權息日期 代號 除權息前收盤價 權/息 現金股利 每仟股無償配股 "
                               "現金增資股數 現金增資認購價 按持股比例仟股認購"),
            "revivt": report("恢復買賣日期 股票代號 最後交易日之收盤價格 減資原因 詳細資料 減資恢復買賣開始日參考價格",
                             [resume, code, "100", "彌補虧損", html, "125"]),
        }

    def receipt(path, params, raw):
        host = "www.tpex.org.tw" if path.startswith("/www/") else "www.twse.com.tw"
        return {"source_url": f"https://{host}{path}?{urlencode(params)}", "snapshot_sha256": fingerprint(raw),
                "captured_at": "2026-12-21T10:00:00Z"}

    def capture(path, params):
        name = path.rsplit("/", 1)[-1]
        raw = reports[name]
        if "startDate" in params:
            start, end = (params[k].replace("/", "") for k in ("startDate", "endDate"))
            if not start <= days[-1].strftime("%Y%m%d") <= end:
                raw = raw | {"data": []}
            raw = (raw | {"strDate": start, "endDate": end} if listed else
                   {"stat": "ok", "date": f"{start}~{end}", "tables": [raw | {"totalCount": len(raw["data"])}]})
        return raw, receipt(path, params, raw)

    month = days[0].strftime("%Y%m01")
    index_source = receipt("/indicesReport/MI_5MINS_HIST", {"date": month}, month)
    stock_source = (receipt("/exchangeReport/STOCK_DAY", {"date": month, "stockNo": code}, code) if listed else
                    receipt("/www/zh-tw/afterTrading/tradingStock", {"date": days[0].strftime("%Y/%m/01"), "code": code}, code))
    index = [bar(d, 20000, "twse_index_history") | {"official_price_report": index_source} for d in days]
    stock = [bar(d, 125 if d == days[-1] else 100, "twse_stock_day" if listed else "tpex_trading_stock")
             | {"official_price_report": stock_source} for d in (*days[:2], days[-1])]

    def history(ticker, *, start_date, end_date, max_rows=None):
        rows = index if ticker == "TAIEX" else stock
        return [r for r in rows if str(start_date) <= r["date"] <= str(end_date)][:max_rows]

    vendor = {"volume": 1000, "dividends": 0, "stock_splits": 0, "price_source": "yfinance"}
    yahoo = [bar(d, 125) | vendor for d in (*days[:2], days[-1])]
    yahoo[-1]["stock_splits"] = 0.8
    benchmark = [r | vendor for r in index]
    def fetch(symbols, *, start_date, end_date):
        return {s: [r for r in (benchmark if s == "TAIEX" else yahoo)
                    if str(start_date) <= r["date"] <= str(end_date)] for s in symbols}

    provider = SimpleNamespace(official_research_history=history, capture_twse_report=capture,
                               capture_tpex_report=capture, fetch=fetch, diagnostics=[])
    candidate = dict(CANDIDATE, symbol=symbol, record_date=str(days[0]), data_dates={"ohlcv": str(days[0])})
    return SimpleNamespace(candidate=candidate, days=days, yahoo=yahoo, benchmark=benchmark, reports=reports,
                           provider=provider, calendar=SimpleNamespace(sessions=days, through=days[-1]))


@pytest.mark.parametrize("symbol", ["6141.TW", "4534.TWO"])
def test_loss_reduction_next_open_settles_and_replays(symbol):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches

    case = loss_reduction_case(symbol)
    days = case.days
    official = OfficialPriceCollector(case.provider, return_basis="next_open").collect(symbol, days[0], days[-1])
    assert not official.unavailable_dates
    row = research_validation._evaluate_locked_next_open(
        case.candidate, days, yahoo=case.yahoo, benchmark=case.benchmark, official=official,
        provider=case.provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    assert (row["status"], row["skip_reason"]) == ("skipped", "loss_reduction_halt_in_window")
    assert row["skip_reason"] in research_validation.RESEARCH_TERMINAL_REASONS
    proof = row["outcome"][actions.PROVENANCE_KEY]
    assert proof["event"] == official.events[0]["action"]
    assert proof["event"]["type"] == "loss_reduction" and proof["event"]["cash_per_share"] == 0
    assert proof["halt_dates"] == list(map(str, days[2:-1]))
    assert proof["yahoo_adjusted_dates"] == [str(days[1])]

    def matches(result):
        return terminal_evidence_matches(case.candidate, result, basis="next_open", sessions=days[1:], as_of_date=days[-1])

    assert matches(row)
    for key, value in (("type", "cash_reduction"), ("cash_per_share", 0.01), ("share_ratio", 1),
                       ("previous_close", 90), ("halt_start", str(days[0]))):
        changed = deepcopy(row)
        changed["outcome"][actions.PROVENANCE_KEY]["event"][key] = value
        assert not matches(changed)
    assert not matches(row | {"skip_reason": actions.CASH_REDUCTION_HALT})
    changed = [official.events[0] | {"action": proof["event"] | {"cash_per_share": 1}}]
    assert not research_validation._recovery_matches_official_events(row, changed, days)
    without_terms = [{k: v for k, v in official.events[0].items() if k != "action"}]
    assert not research_validation._recovery_matches_official_events(row, without_terms, days)
    case.yahoo[-1]["dividends"] = 0.01
    with pytest.raises(ValueError, match="provider_event_mismatch"):
        actions.prove_window(symbol, days[0], len(days) - 1, days[-1], yahoo_rows=case.yahoo,
                             benchmark_rows=case.benchmark, marked_rows=[], provider=case.provider)


@pytest.mark.parametrize("symbol", ["6141.TW", "4534.TWO"])
def test_loss_reduction_requires_a_resumption_quote_on_every_path(symbol):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar import signal_action_evidence, trading_status
    from ai_stock_sentinel.daily_radar.official_adjusted_bars import collect_official_corporate_actions_archive
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from test_official_adjusted_bars import _getter

    case = loss_reduction_case(symbol)
    days, market = case.days, symbol.split(".")[1]
    report = case.reports["TWTAUU" if market == "TW" else "revivt"]
    report["fields"].pop()
    report["data"][0].pop()
    assert set(report["fields"]).isdisjoint(actions.RESUMPTION_PRICE_FIELDS)
    with pytest.raises(ValueError, match="invalid_resumption_price"):
        actions.prove_window(symbol, days[0], len(days) - 1, days[-1], yahoo_rows=case.yahoo,
                             benchmark_rows=case.benchmark, marked_rows=[], provider=case.provider)
    with pytest.raises(ValueError, match="invalid_resumption_price"):
        trading_status._parse_suspension(case.provider, symbol, days[2])
    official = OfficialPriceCollector(case.provider).collect(symbol, days[0], days[-1])
    assert not official.events and str(days[-1]) in official.unavailable_dates
    assert signal_action_evidence.classify_action(case.candidate, days, official) is None
    row = research_validation._evaluate_locked_next_open(
        case.candidate, days, yahoo=case.yahoo, benchmark=case.benchmark, official=official,
        provider=case.provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    assert row["status"] == "skipped" and row["skip_reason"] not in research_validation.RESEARCH_TERMINAL_REASONS
    batch = collect_official_corporate_actions_archive(days[-1], markets=[market], request_get=_getter(case.reports))
    event, = batch.archives[market].events_by_symbol[symbol]
    assert event["status"] == "unsupported" and "price_factor" not in event


def otc_halt_case(defect=None):
    """Use the actual monthly report parser for both the stock and the index."""
    case = loss_reduction_case("4534.TWO")
    index, stock = [], []
    for day in case.days:
        label = f"115/{day:%m/%d}"
        index.append([label, *([20000] * 4)])
        if day in case.days[2:-1]:
            stock.append([label, "0", "--", "--", "--", "--"])
        else:
            stock.append([label, "1000", *([125 if day == case.days[-1] else 100] * 4)])
    if defect == "partial":
        stock[2][2] = "100"
    elif defect == "volume":
        stock[2][1] = "1"
    elif defect == "duplicate":
        stock.append([stock[0][0], "0", "--", "--", "--", "--"])
    elif defect == "wrong_month":
        stock[2][0] = "115/10/05"
    case.reports["MI_5MINS_HIST"] = {
        "stat": "OK", "date": "20261101", "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
        "data": index,
    }
    case.reports["tradingStock"] = {
        "stat": "ok", "date": "20261101", "code": "4534",
        "tables": [{"fields": ["日 期", "成交張數", "開盤", "最高", "最低", "收盤"],
                    "data": stock, "totalCount": len(stock)}],
    }
    provider = RecoveringResearchPriceProvider()
    provider.capture_twse_report = case.provider.capture_twse_report
    provider.capture_tpex_report = case.provider.capture_tpex_report
    provider.fetch = case.provider.fetch
    case.provider = provider
    return case


@pytest.mark.parametrize("defect", ["duplicate", "wrong_month"])
def test_otc_placeholder_dates_are_checked_before_filtering(defect):
    case = otc_halt_case(defect)
    with pytest.raises(ValueError, match="official_research_row_dates_invalid"):
        case.provider.official_research_history("4534.TWO", start_date=case.days[0], end_date=case.days[-1])
    assert case.provider.official_no_trade_evidence(
        "4534.TWO", start_date=case.days[0], end_date=case.days[-1]) == ({}, {})


@pytest.mark.parametrize("defect", [None, "partial", "volume"])
@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_otc_loss_halt_accepts_only_confirmed_no_trade_placeholders(basis, defect):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches

    case = otc_halt_case(defect)
    symbol, days = case.candidate["symbol"], case.days
    official = OfficialPriceCollector(case.provider, return_basis=basis).collect(symbol, days[0], days[-1])
    halted = set(map(str, days[2:-1]))
    damaged = {str(days[2])} if defect else set()
    assert not official.unavailable_dates
    assert set(official.no_trade_dates) == halted - damaged
    assert set(official.stock) & halted == damaged
    assert official.partial_stock_dates == damaged
    if basis == "signal_close":
        classified = signal.classify_action(case.candidate, days, official)
        if defect:
            assert classified is None
        else:
            reason, proof = classified
            assert reason == "loss_reduction_halt_in_window"
            assert signal.matches(proof, reason, symbol, list(map(str, days)))
        return

    def prove():
        return actions.prove_window(symbol, days[0], len(days) - 1, days[-1], yahoo_rows=case.yahoo,
                                    benchmark_rows=case.benchmark, marked_rows=[], provider=case.provider)

    if defect:
        with pytest.raises(ValueError, match="invalid_price_row"):
            prove()
    else:
        assert prove()[0] == "loss_reduction_halt_in_window"
    row = research_validation._evaluate_locked_next_open(
        case.candidate, days, yahoo=case.yahoo, benchmark=case.benchmark, official=official,
        provider=case.provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    assert row["status"] == "skipped"
    if defect:
        assert row["skip_reason"] not in research_validation.RESEARCH_TERMINAL_REASONS
    else:
        assert row["skip_reason"] == "loss_reduction_halt_in_window"
        assert terminal_evidence_matches(case.candidate, row, basis=basis, sessions=days[1:], as_of_date=days[-1])


def test_loss_reduction_precision_requires_a_split_only_chart_and_zero_vendor_cash():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_radar_reduction_precision import chart

    symbol = "4534.TWO"
    case = loss_reduction_case(symbol)
    notice = case.reports["revivt"]["data"][0]
    notice[4] = notice[4].replace("800 股", "542.04915120 股")
    ratio = .5420491512
    notice[5] = str(round(100 / ratio, 2))
    for bar in case.yahoo[:-1]:
        bar.update(dict.fromkeys(("open", "high", "low", "close"), 100 / ratio))
    case.yahoo[-1]["stock_splits"] = 0
    case.yahoo.insert(2, {"date": "2026-11-05", "volume": 0, "stock_splits": .54204913, "dividends": 0})
    raw = chart()
    record = raw["chart"]["result"][0]
    record["meta"]["symbol"] = symbol
    refund = record["events"].pop("dividends")
    # A caller without an explicit loss reduction must still prove a positive refund.
    assert actions.reduction_precision(raw, symbol, case.days[2], "542.04915120", .54204913, 0) is None

    def capture(ticker, day):
        assert ticker == symbol and day == case.days[2]
        return raw, {"source_url": f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
                     "?period1=1793808000&period2=1793894400&interval=1d&events=div%2Csplits",
                     "captured_at": "2026-11-19T01:00:00Z", "snapshot_sha256": fingerprint(raw)}

    def prove():
        return actions.prove_window(symbol, case.days[0], len(case.days) - 1, case.days[-1], yahoo_rows=case.yahoo,
                                    benchmark_rows=case.benchmark, marked_rows=[], provider=case.provider)

    case.provider.capture_split_day = capture
    reason, proof = prove()
    assert proof["evidence_version"] == actions.REDUCTION_PRECISION_VERSION
    assert actions.valid_precision_version(proof, proof["event"], reason)
    assert not actions.valid_precision_version(proof, proof["event"], actions.CASH_REDUCTION_HALT)
    record["events"]["dividends"] = refund
    with pytest.raises(ValueError, match="provider_event_mismatch"):
        prove()


@pytest.fixture
def replay(monkeypatch):
    archive = json.loads((Path(__file__).parent / "fixtures/next_open_corporate_actions.json").read_text())
    engine = engine_with_tables()
    fault = set()
    calls = []

    def official_get(url, *, params, **kwargs):
        endpoint = url.rsplit("/", 1)[1]
        calls.append(endpoint)
        if endpoint in {"STOCK_DAY", "MI_5MINS_HIST", "tradingStock"}:
            month = date.fromisoformat(params["date"].replace("/", "-"))
            code = params.get("stockNo", params.get("code", "index"))
            key = f"tpex-{params['code']}" if endpoint == "tradingStock" else f"twse-{code}"
            result = archive[f"{key}-{month.month}"]
            table = result.get("tables", [result])[0]
            for reason, day in (("missing_index", "115/10/19"), ("missing_official_stock", "115/10/19")):
                if reason in fault and ((code == "index") == (reason == "missing_index")):
                    data = [row for row in table["data"] if row[0] != day]
                    table = table | {"data": data, ("totalCount" if "tables" in result else "total"): len(data)}
                    return result | ({"tables": [table]} if "tables" in result else table)
            return result
        if endpoint == "TWT49UDetail":
            return archive[f"twse-rights-{params['STK_NO']}"]
        if endpoint == "TWTAVUDetail":
            assert (params["STK_NO"], params["FILE_DATE"]) == ("6548", "20261006")
            return archive["twse-reduction-detail-example"]
        start = params["startDate"].replace("/", "")
        end = params["endDate"].replace("/", "")
        if "report_timeout" in fault:
            raise TimeoutError("test timeout")
        if endpoint == "TWT49U":
            report = archive["twse-rights"]
            rows = [row for row in report["data"] if start <=
                    f"{int(row[0][:3]) + 1911}{row[0][4:6]}{row[0][7:9]}" <= end]
            return report | {"strDate": start, "endDate": end, "data": rows}
        if endpoint in {"exDailyQ", "revivt"}:
            report = archive["tpex-reduction-record"]
            table = report["tables"][0]
            count = 999 if "truncated_report" in fault else len(table["data"])
            distributions = archive.get("tpex-distributions", [])
            return report | {"date": f"{start}~{end}",
                             "tables": [table | {"totalCount": count}] if endpoint == "revivt" else
                             [{"fields": ["除權息日期", "代號", "除權息前收盤價", "權/息", "現金股利",
                                          "每仟股無償配股", "現金增資股數", "現金增資認購價",
                                          "按持股比例仟股認購"],
                               "data": distributions, "totalCount": len(distributions)}]}
        assert endpoint in {"TWTAUU", "TWTB8U"}
        if endpoint == "TWTAUU":
            return {"stat": "OK", "strDate": start, "endDate": end,
                    "fields": ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "減資原因", "詳細資料"],
                    "data": archive.get("twse-reductions", [])}
        return {"stat": "OK", "strDate": start, "endDate": end,
                "fields": ["恢復買賣日期", "股票代號"], "data": []}

    def yahoo(symbols, *, start_date, end_date):
        output = {}
        for symbol in symbols:
            code = "index" if symbol == "TAIEX" else symbol.split(".")[0]
            rows = archive[f"yahoo-{code}"]
            rows = [dict(zip(("date", *FIELDS), row)) | {"price_source": "yfinance",
                    "price_basis": "unadjusted_price", "corporate_actions_checked": True}
                    for row in rows if str(start_date) <= row[0] <= str(end_date)]
            if symbol == "6173.TWO":
                if "missing_yahoo_stock" in fault:
                    rows = [row for row in rows if row["date"] != "2026-10-19"]
                if "nonzero_halt" in fault:
                    next(row for row in rows if row["date"] == HALT_DAYS[0])["volume"] = 1
                if "unexplained_quote" in fault:
                    next(row for row in rows if row["date"] == "2026-10-19")["high"] += 1
            output[symbol] = rows
        return output

    def mark_archived_conflicts(prices, **_):
        # Represent the existing daily final archive comparison without populating a second history store.
        result = {symbol: [dict(row) for row in series] for symbol, series in prices.items()}
        for symbol, series in result.items():
            if symbol == "TAIEX":
                continue
            code, market = symbol.split(".")
            prefix = "twse" if market == "TW" else "tpex"
            official = {_iso_roc(row[0]): {f: v for f, v in zip(FIELDS, row[3:7])}
                        for key, payload in archive.items() if key.startswith(f"{prefix}-{code}-")
                        for row in payload.get("tables", [payload])[0]["data"]}
            _mark_conflicts({row["date"]: row for row in series}, official)
        return result

    def run(symbol, signal, window, *, seed=False, extra_symbols=(), target=TARGET):
        if seed:
            with Session(engine) as db:
                saved_run = _add_run(db, run_date=signal)
                for ticker in (symbol, *extra_symbols):
                    candidate = _add_candidate(db, saved_run, symbol=ticker)
                    db.add(Result(candidate_id=candidate.id, window_days=window,
                                  validation_version=RESEARCH_VALIDATION_VERSION, status="skipped",
                                  signal_date=signal, benchmark_symbol="TAIEX", evaluation_as_of_date=target,
                                  skip_reason="conflicting_price_records", outcome={"expected_target_date": str(target)}))
                db.commit()
        provider = RecoveringResearchPriceProvider(official_getter=official_get)
        monkeypatch.setattr(provider, "fetch", yahoo)
        monkeypatch.setattr(provider, "repair", mark_archived_conflicts)
        request = DailyRadarForwardValidationRunRequest(return_basis="next_open", as_of_date=target,
                                                       start_date=signal, end_date=signal, windows=[window])
        with Session(engine) as db:
            result = run_research_validation(db, request, as_of_date=target, price_provider=provider)
            db.commit()
            return result

    yield archive, fault, engine, run, calls
    engine.dispose()


@pytest.mark.parametrize("symbol,signal,window,reason,adjusted_count", CASES)
def test_reviewed_windows_stop_retrying_with_official_evidence(replay, symbol, signal, window, reason, adjusted_count):
    _, _, engine, run, calls = replay
    result = run(symbol, signal, window, seed=True)
    assert result["validated_count"] == 0
    assert result["terminal_skipped_count"] == 1
    assert result["report"]["remaining_retryable_window_count"] == 0
    with Session(engine) as db:
        row = db.scalars(select(Result)).one()
        assert row.status == "skipped"
        assert row.skip_reason == reason
        assert row.outcome["expected_target_date"] == str(TARGET)
        evidence = row.outcome["official_corporate_action"]
        assert len(evidence["yahoo_adjusted_dates"]) == adjusted_count
        assert evidence["halt_dates"] == (HALT_DAYS if symbol.endswith(".TWO") else [])
        assert "2026-10-23" not in evidence["session_dates"]
        assert evidence["sources"] and all(len(s["snapshot_sha256"]) == 64 for s in evidence["sources"])
        from types import SimpleNamespace
        from ai_stock_sentinel.daily_radar.readiness import classify_window
        from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
        evaluated_candidate = forward_validation_candidates_from_runs(db, market='TW',
            start_date=signal, end_date=signal, candidate_ids=[row.candidate_id])[0]
        calendar = SimpleNamespace(through=TARGET, sessions=tuple([signal] + [
            date.fromisoformat(d) for d in evidence['session_dates']]))
        state, _, _ = classify_window(evaluated_candidate, {'status': row.status, 'skip_reason': row.skip_reason,
            'target_date': str(row.target_date) if row.target_date else None,
            'evaluation_as_of_date': str(row.evaluation_as_of_date), 'outcome': row.outcome},
            basis='next_open', window=window, as_of_date=TARGET, calendar=calendar)
        assert state == 'terminal'
    before = calls[:]
    assert run(symbol, signal, window)["records_written"] == 0
    assert calls == before


@pytest.mark.parametrize("defect", [
    "missing_official_stock", "missing_yahoo_stock", "missing_index", "unexplained_quote",
    "nonzero_halt", "report_timeout", "truncated_report",
])
def test_6173_keeps_retryable_with_unexplained_or_unavailable_evidence(replay, defect):
    _, fault, engine, run, _ = replay
    fault.add(defect)
    result = run("6173.TWO", date(2026, 10, 2), 20, seed=True)
    assert result["terminal_skipped_count"] == 0
    assert result["report"]["remaining_retryable_window_count"] == 1
    with Session(engine) as db:
        row = db.scalars(select(Result)).one()
        assert row.skip_reason == "conflicting_price_records"
        assert "official_corporate_action" not in row.outcome


def test_cash_reduction_works_for_another_symbol_and_window(replay):
    archive, _, engine, run, _ = replay
    # Independent symbol, signal and window, with the same market report schema.
    for month in (10, 11):
        source = archive[f"tpex-6173-{month}"]
        archive[f"tpex-6548-{month}"] = source | {"code": "6548"}
    archive["yahoo-6548"] = archive["yahoo-6173"]
    table = archive["tpex-reduction-record"]["tables"][0]
    table["data"] = [[str(value).replace("6173", "6548") for value in row] for row in table["data"]]
    result = run("6548.TWO", date(2026, 10, 5), 19, seed=True)
    assert result["terminal_skipped_count"] == 1
    assert result["report"]["remaining_retryable_window_count"] == 0
    with Session(engine) as db:
        assert db.scalars(select(Result)).one().outcome["official_corporate_action"]["event"]["symbol"] == "6548.TWO"


def test_listed_cash_reduction_uses_twse_detail_identity_and_terms(replay):
    archive, _, engine, run, _ = replay
    for month in (10, 11):
        source = archive[f"tpex-6173-{month}"]
        rows = source["tables"][0]["data"]
        archive[f"twse-6548-{month}"] = {
            "date": source["date"], "title": "6548 月行情", "stat": "OK",
            "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
            "data": rows,
        }
    archive["yahoo-6548"] = archive["yahoo-6173"]
    archive["twse-reductions"] = [["115/10/19", "6548", "284.00", "退還股款", "6548  ,20261006"]]
    detail = archive["twse-reduction-detail-example"]
    detail["data"][0][:5] = ["6548", "測試個股", "115/10/07", "940 股", "0.6 元/股"]
    assert run("6548.TW", date(2026, 10, 5), 19, seed=True)["terminal_skipped_count"] == 1
    with Session(engine) as db:
        proof = db.scalars(select(Result)).one().outcome["official_corporate_action"]
        assert proof["halt_dates"] == HALT_DAYS
        assert any("TWTAVUDetail" in s["source_url"] for s in proof["sources"])


def test_tpex_distribution_and_unrelated_real_gap_in_the_same_batch(replay):
    archive, _, engine, run, _ = replay
    for month in (8, 9, 10, 11):
        source = archive[f"twse-2885-{month}"]
        fields = ["日 期", "成交張數", "成交仟元", "開盤", "最高", "最低", "收盤"]
        for code in ("6548", "8044"):
            archive[f"tpex-{code}-{month}"] = {
                "date": source["date"], "code": code, "stat": "ok",
                "tables": [{"fields": fields, "data": [row[:7] for row in source["data"]],
                            "totalCount": len(source["data"])}],
            }
    archive["tpex-reduction-record"]["tables"][0]["data"] = []
    archive["tpex-distributions"] = [["115/08/18", "6548", "68.30", "除權", "0", "40", "0", "0", "0"]]
    archive["yahoo-6548"] = archive["yahoo-2885"]
    archive["yahoo-8044"] = [
        [row[0], *(price * 1.04 if row[0] < "2026-08-18" else price for price in row[1:5]), row[5], 0, 0]
        for row in archive["yahoo-2885"] if row[0] != "2026-11-04"
    ]
    result = run("6548.TWO", date(2026, 8, 5), 60, seed=True, extra_symbols=("8044.TWO",))
    assert result["terminal_skipped_count"] == 1
    assert result["retryable_skipped_count"] == 1
    assert result["report"]["remaining_retryable_window_count"] == 1
    assert result["report"]["current_run_gaps"][0]["missing_dates"] == ["2026-11-04"]
    with Session(engine) as db:
        assert {row.candidate.symbol: row.skip_reason for row in db.scalars(select(Result))} == {
            "6548.TWO": "stock_distribution_in_window", "8044.TWO": "missing_future_price",
        }


def test_stale_in_flight_evaluation_does_not_reopen_proven_terminal_result(replay):
    _, _, engine, run, _ = replay
    assert run("6173.TWO", date(2026, 10, 2), 20, seed=True)["terminal_skipped_count"] == 1
    with Session(engine) as db:
        row = db.scalars(select(Result)).one()
        result = upsert_forward_validation_results(db, [{
            "candidate_id": row.candidate_id, "symbol": "6173.TWO", "window_days": 20,
            "signal_date": "2026-10-02", "benchmark_symbol": "TAIEX",
            "validation_version": RESEARCH_VALIDATION_VERSION, "evaluation_as_of_date": TARGET,
            "status": "skipped", "skip_reason": "conflicting_price_records", "outcome": {},
        }])
        assert result["records_written"] == 0
        assert row.skip_reason == "cash_reduction_halt_in_window"


def test_official_calendar_ignores_a_holiday_in_the_prepared_calendar(replay, monkeypatch):
    _, _, engine, run, _ = replay
    monkeypatch.setattr(research_validation, "load_benchmark_calendar_from_prepared_market_context",
                        lambda *args, **kwargs: [date(2026, 10, 23)])
    result = run("6173.TWO", date(2026, 10, 2), 20, seed=True)
    assert result["terminal_skipped_count"] == 1
    with Session(engine) as db:
        outcome = db.scalars(select(Result)).one().outcome
        assert outcome["expected_target_date"] == "2026-11-04"
        assert outcome["missing_dates"] == []
        assert outcome["official_corporate_action"]["prior_expected_target_date"] == "2026-11-03"
        assert "2026-10-23" not in outcome["official_corporate_action"]["session_dates"]


def test_small_unexplained_reduction_ratio_difference_keeps_window_open(replay):
    archive, _, engine, run, _ = replay
    split = next(row for row in archive["yahoo-6173"] if row[-1] not in (0, 1))
    split[-1] -= 0.0000000212  # Same difference as the two 3714.TW next-open windows.
    result = run("6173.TWO", date(2026, 10, 5), 19, seed=True)
    assert result["terminal_skipped_count"] == 0
    with Session(engine) as db:
        assert db.scalars(select(Result)).one().skip_reason != "cash_reduction_halt_in_window"
