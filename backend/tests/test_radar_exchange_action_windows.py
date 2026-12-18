from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceEvidence, accept_signal_close_prices
from test_radar_jobs import db
from test_radar_price_acceptance import CANDIDATE, DAYS, SIGNAL, TARGET, bar, official


def test_signal_raw_cash_dividend_requires_the_complete_official_explanation():
    from dataclasses import replace

    stock = [bar(SIGNAL, 100), bar(TARGET, 98)]
    vendor = [row | {"price_source": "yfinance", "open_observed": True} for row in stock]
    dividend = {
        "family": "rights",
        "notice": "息",
        "effective_date": str(TARGET),
        "previous_close": 100,
        "cash_dividend": 2,
    }
    evidence = replace(official(stock, [dividend]), event_coverage=frozenset(map(str, DAYS)))
    result = accept_signal_close_prices(CANDIDATE, DAYS, vendor, evidence)
    assert result.stock and result.stock[-1]["close"] == 100
    assert accept_signal_close_prices(
        CANDIDATE, DAYS, [vendor[0] | {"open_observed": False}, vendor[1]], evidence
    ).reason
    assert accept_signal_close_prices(CANDIDATE, DAYS, [stock[0], vendor[1]], evidence).reason
    for bad in (dict(dividend, previous_close=99), dict(dividend, notice="權息")):
        assert accept_signal_close_prices(CANDIDATE, DAYS, vendor, official(stock, [bad])).reason
    assert accept_signal_close_prices(CANDIDATE, DAYS, vendor[:-1], evidence).reason
    assert accept_signal_close_prices(CANDIDATE, DAYS, vendor, replace(evidence, benchmark={})).reason
    changed = [vendor[0], vendor[1] | {"low": 97}]
    assert accept_signal_close_prices(CANDIDATE, DAYS, changed, evidence).reason


def reduction_window(*, report_end="2026-06-08"):
    from ai_stock_sentinel.daily_radar.price_acceptance import EventReport

    days = [str(SIGNAL), str(TARGET), "2026-06-05", "2026-06-08"]
    receipt = {
        "source_url": "https://www.twse.com.tw/exchangeReport/TWTAUU",
        "captured_at": "2026-06-08T12:00:00Z",
        "snapshot_sha256": "a" * 64,
    }

    def src(path):
        return receipt | {"source_url": "https://www.twse.com.tw" + path}

    stock = {
        d: bar(d, 100 if d == days[0] else 105)
        | {"official_price_report": src("/exchangeReport/STOCK_DAY?date=20260601&stockNo=5880")}
        for d in (days[0], days[-1])
    }
    bench = {
        d: bar(d, 1000) | {"official_price_report": src("/indicesReport/MI_5MINS_HIST?date=20260601")}
        for d in days
    }
    event = {
        "type": "cash_reduction",
        "symbol": CANDIDATE["symbol"],
        "effective_date": days[-1],
        "halt_start": days[1],
        "share_ratio": 0.94,
        "cash_per_share": 0.6,
        "previous_close": 100,
    }
    reports = tuple(
        EventReport(days[0], report_end, src(path + "?startDate=20260603&endDate=" + report_end.replace("-", "")))
        for path in ("/exchangeReport/TWTAUU", "/rwd/zh/exRight/TWT49U", "/rwd/zh/change/TWTB8U")
    )
    import json
    from pathlib import Path
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from dataclasses import replace

    notice = {
        "stat": "OK",
        "strDate": "20260603",
        "endDate": report_end.replace("-", ""),
        "fields": ["股票代號", "恢復買賣日期", "減資原因", "詳細資料", "停止買賣前收盤價格"],
        "data": [["5880", "115/06/08", "退還股款", "5880,20260601", "100"]],
    }
    reports = (
        replace(
            reports[0], source=reports[0].source | {"snapshot_sha256": fingerprint(notice)}, payload=notice
        ),
        *reports[1:],
    )
    raw = json.loads((Path(__file__).parent / "fixtures/next_open_corporate_actions.json").read_text())[
        "twse-reduction-detail-example"
    ]
    raw["data"][0][:5] = ["5880", "測試", "115/06/04", "940 股", "0.6 元/股"]
    detail = src("/rwd/zh/reducation/TWTAVUDetail?response=json&STK_NO=5880&FILE_DATE=20260601") | {
        "snapshot_sha256": fingerprint(raw)
    }
    source = OfficialPriceEvidence(
        stock,
        bench,
        [{"family": "reduction", "effective_date": days[-1], "action": event}],
        (*reports, EventReport(days[-1], days[-1], detail, True, raw)),
        frozenset(days),
    )
    return days, source


def test_signal_cash_reduction_needs_exact_halt_and_official_evidence():
    from ai_stock_sentinel.daily_radar.signal_action_evidence import VERSION, classify_action, matches

    days, source = reduction_window()
    reason, proof = classify_action(CANDIDATE, days, source)
    assert proof["version"] == VERSION and "companion_cash_dividends" not in proof
    assert matches(proof, reason, CANDIDATE["symbol"], days)
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    changed = deepcopy(proof)
    changed["action"]["share_ratio"] = 0.95
    changed["sha256"] = fingerprint({k: v for k, v in changed.items() if k != "sha256"})
    assert not matches(changed, reason, CANDIDATE["symbol"], days)
    changed = deepcopy(proof)
    url, notice = next(
        (url, payload) for url, payload in changed["action_reports"].items() if "TWTAUU?" in url
    )
    notice["data"].append([*notice["data"][0][:1], "115/06/05", *notice["data"][0][2:]])
    listing = next(r for r in changed["sources"] if r["source_url"] == url)
    listing["snapshot_sha256"] = fingerprint(notice)
    changed["sha256"] = fingerprint({k: v for k, v in changed.items() if k != "sha256"})
    assert not matches(changed, reason, CANDIDATE["symbol"], days)

    assert classify_action(CANDIDATE, [days[0], days[1], days[-1]], source) is None
    assert not matches(proof, reason, "2330.TW", days)
    assert not matches(proof, reason, CANDIDATE["symbol"], days[1:])
    source.stock[days[1]] = source.stock[days[0]] | {"date": days[1]}
    assert classify_action(CANDIDATE, days, source) is None


@pytest.mark.parametrize("symbol", ["6141.TW", "4534.TWO"])
def test_loss_reduction_signal_close_reparses_official_evidence(symbol):
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.forward_validation import SIGNAL_TERMINAL_REASONS
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    from test_next_open_corporate_actions import loss_reduction_case

    case = loss_reduction_case(symbol)
    days = case.days
    official = OfficialPriceCollector(case.provider, return_basis="signal_close").collect(symbol, days[0], days[-1])
    assert not official.unavailable_dates and set(map(str, days)) <= official.event_coverage
    row, = _collect_locked_signal_prices(
        [case.candidate], None, calendar=case.calendar,
        request=SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: official, fetch_prices=lambda *a, **kw: {})
    assert (row["status"], row["skip_reason"]) == ("skipped", "loss_reduction_halt_in_window")
    assert row["skip_reason"] in SIGNAL_TERMINAL_REASONS

    def matches(result):
        return terminal_evidence_matches(case.candidate, result, basis="signal_close",
                                         sessions=days[1:], as_of_date=days[-1])

    assert matches(row)
    for defect in ("refund", "issue", "reference", "missing_reference", "halt", "cash", "wrong_type"):
        changed = deepcopy(row)
        proof = changed["outcome"][signal.KEY]
        if defect in ("halt", "cash", "wrong_type"):
            proof["action"].update({"halt": {"halt_start": str(days[0])}, "cash": {"cash_per_share": 0.1},
                                    "wrong_type": {"type": "cash_reduction"}}[defect])
        else:
            key = "revivt"
            if symbol.endswith(".TW"):
                key = "TWTAUU" if defect in ("reference", "missing_reference") else "TWTAVUDetail"
            url, raw = next((u, r) for u, r in proof["action_reports"].items() if key in u)
            table = raw.get("tables", [raw])[0]
            record = table["data"][0]
            if defect == "missing_reference":
                table["fields"].pop()
                record.pop()
            elif defect == "reference":
                record[-1] = "126"
            elif key == "TWTAVUDetail":
                record[3 if defect == "refund" else 5] = "1 元/股" if defect == "refund" else "1 股"
            else:
                record[4] = (record[4].replace("0.00000000 元/股", "1 元/股") if defect == "refund"
                             else record[4].replace("NA", "1 股", 1))
            next(s for s in proof["sources"] if s["source_url"] == url)["snapshot_sha256"] = fingerprint(raw)
        proof["sha256"] = fingerprint({k: v for k, v in proof.items() if k != "sha256"})
        assert not matches(changed), defect


def test_reduction_with_dividend_after_resumption_stays_in_review():
    from dataclasses import replace
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.signal_action_evidence import classify_action
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    dividend_day = "2026-06-09"
    dates, evidence = reduction_window(report_end=dividend_day)
    resumed = dates[-1]
    days = list(map(date.fromisoformat, [*dates, dividend_day]))
    dividend = {"family": "rights", "notice": "息", "effective_date": dividend_day,
                "previous_close": 105, "cash_dividend": 2}
    listing = {"stat": "OK", "strDate": "20260603", "endDate": "20260609",
               "fields": ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
               "data": [["115年06月09日", "5880", "105", "息", "5880,20260609"]]}
    reports = tuple(replace(r, payload=listing, source=r.source | {"snapshot_sha256": fingerprint(listing)})
                    if twse.EX_RIGHTS + "?" in r.source["source_url"] else r for r in evidence.report_sources)
    evidence = replace(
        evidence, events=[*evidence.events, dividend], report_sources=reports, event_coverage=frozenset(map(str, days)),
        stock=evidence.stock | {dividend_day: bar(dividend_day, 103) | {
            "official_price_report": evidence.stock[resumed]["official_price_report"]}},
        benchmark=evidence.benchmark | {dividend_day: evidence.benchmark[resumed] | {"date": dividend_day}},
    )
    # The listing alone cannot establish a pure dividend without its captured detail.
    assert classify_action(CANDIDATE, days, evidence) is None
    row, = _collect_locked_signal_prices(
        [CANDIDATE], None, calendar=SimpleNamespace(sessions=days, through=days[-1]),
        request=SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence, fetch_prices=lambda *args, **kwargs: {},
    )
    assert (row["status"], row["skip_reason"]) == ("skipped", "official_corporate_action_in_window")
    assert row["outcome"]["official_event_review"]["events"] == evidence.events


def reduction_dividend_window(*, dividend_days=("2026-09-23",), notice="息", detail_changes=None, loss=False):
    import json
    from pathlib import Path
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE, receipt

    dates = ["2026-09-22", "2026-09-23", "2026-10-01", "2026-11-10", "2026-11-11",
             "2026-11-12", "2026-11-23", "2026-11-24"]
    days = list(map(date.fromisoformat, dates))
    closes = dict(zip(dates, (35, 33.5, 32, 31, None, None, 36.25, 34.75), strict=True))
    stock, index, yahoo = [], [], []
    for day, close in closes.items():
        month = day[:7].replace("-", "") + "01"
        params = {"response": "json", "date": month}
        index.append(bar(day, 22000, "twse_index_history") | {"official_price_report":
            receipt("/indicesReport/MI_5MINS_HIST", params, month)})
        if close is not None:
            stock.append(bar(day, close, "twse_stock_day") | {"official_price_report":
                receipt("/exchangeReport/STOCK_DAY", params | {"stockNo": "1808"}, month)})
            price = close / 0.8 if day < "2026-11-23" else close
            cash = (1.875 if day < "2026-11-23" else 1.5) if day in dividend_days else 0
            yahoo.append(bar(day, price, "yfinance") | {"volume": 1000, "stock_splits": 0, "dividends": cash})
        elif day == ("2026-11-11" if loss else "2026-11-12"):
            yahoo.append(bar(day, 0, "yfinance") | {"volume": 0, "stock_splits": 0.8, "dividends": 0 if loss else 2})
    benchmark = [r | {"price_source": "yfinance", "stock_splits": 0, "dividends": 0} for r in index]
    reduction_detail = json.loads((Path(__file__).parent / "fixtures/next_open_corporate_actions.json").read_text())[
        "twse-reduction-detail-example"]
    reduction_detail["data"][0][:5] = ["1808", "潤隆", "115/11/11", "800 股", "0 元/股" if loss else "2.00 元/股"]

    def capture(path, params):
        if path == actions.TWSE_REDUCTION_DETAIL:
            assert params == {"response": "json", "STK_NO": "1808", "FILE_DATE": "20261102"}
            raw = reduction_detail
        elif path == twse.RIGHTS_DETAIL:
            assert params["STK_NO"] == "1808" and str(date.fromisoformat(params["T1"])) in dividend_days
            row = {"股票代號": "1808", CASH: "1.50 元／股", FREE: "0 股", BONUS: "0 股", ISSUE: "0 股",
                   "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"} | (detail_changes or {})
            raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        else:
            first, last = (str(date.fromisoformat(params[k])) for k in ("startDate", "endDate"))
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "減資原因", "詳細資料", "恢復買賣參考價"], "data": []}
            if path == twse.REDUCTION and first <= "2026-11-23" <= last:
                raw["data"].append(["115/11/23", "1808", "31.00", "彌補虧損" if loss else "退還股款",
                                    "1808,20261102", "38.75" if loss else "36.25"])
            if path == twse.EX_RIGHTS:
                raw["fields"] = ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"]
                for day in dividend_days:
                    if first <= day <= last:
                        previous = max(d for d, close in closes.items() if d < day and close is not None)
                        raw["data"].append(["115/" + day[5:].replace("-", "/"), "1808", str(closes[previous]),
                                            notice, "1808," + day.replace("-", "")])
        return raw, receipt(path, params, raw)

    def history(symbol, *, start_date, end_date, max_rows=None):
        rows = index if symbol == "TAIEX" else stock
        return [r for r in rows if str(start_date) <= r["date"] <= str(end_date)][:max_rows]

    def fetch(symbols, *, start_date, end_date):
        return {symbol: [r for r in (benchmark if symbol == "TAIEX" else yahoo)
                         if str(start_date) <= r["date"] <= str(end_date)] for symbol in symbols}

    provider = SimpleNamespace(official_research_history=history, capture_twse_report=capture, fetch=fetch, diagnostics=[])
    candidate = dict(CANDIDATE, symbol="1808.TW", record_date=dates[0], data_dates={"ohlcv": dates[0]},
                     input_snapshot={"ohlcv": {"close": 35}})
    evidence = OfficialPriceCollector(provider, return_basis="signal_close").collect("1808.TW", days[0], days[-1])
    return SimpleNamespace(candidate=candidate, days=days, dates=dates, yahoo=yahoo, benchmark=benchmark,
                           provider=provider, official=evidence, calendar=SimpleNamespace(sessions=days, through=days[-1]))


def prove_reduction_dividends(case):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    return actions.prove_window("1808.TW", case.days[0], len(case.days) - 1, case.days[-1],
                                yahoo_rows=case.yahoo, benchmark_rows=case.benchmark, marked_rows=[], provider=case.provider)


def test_loss_reduction_keeps_a_separate_cash_dividend_on_its_own_session():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches

    case = reduction_dividend_window(loss=True)
    reason, proof = signal.classify_action(case.candidate, case.days, case.official)
    assert reason == actions.LOSS_REDUCTION_HALT and proof["action"]["cash_per_share"] == 0
    assert proof["companion_cash_dividends"][0]["cash_per_share"] == 1.5
    assert signal.matches(proof, reason, "1808.TW", case.dates, published_close=35)
    row = _evaluate_locked_next_open(
        case.candidate, case.days, yahoo=case.yahoo, benchmark=case.benchmark, official=case.official,
        provider=case.provider, as_of_date=case.days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    assert row["skip_reason"] == reason
    assert terminal_evidence_matches(case.candidate, row, basis="next_open", sessions=case.days[1:], as_of_date=case.days[-1])
    case.yahoo[4]["dividends"] = 1.5
    with pytest.raises(ValueError, match="provider_event_mismatch"):
        prove_reduction_dividends(case)


@pytest.mark.parametrize(("before_cash", "dividend_days"), [
    (1.875, ("2026-09-23",)), (1.5, ("2026-09-23", "2026-11-24")),
])
def test_reduction_dividends_settle_on_both_lanes_and_replay_offline(before_cash, dividend_days):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open, _recovery_matches_official_events
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    case = reduction_dividend_window(dividend_days=dividend_days)
    case.yahoo[1]["dividends"] = before_cash
    reason, proof = prove_reduction_dividends(case)
    assert reason == actions.CASH_REDUCTION_HALT
    assert proof["halt_dates"] == ["2026-11-11", "2026-11-12"]
    assert proof["event"] == {"effective_date": "2026-11-23", "halt_start": "2026-11-11", "type": "cash_reduction",
                              "symbol": "1808.TW", "share_ratio": 0.8, "cash_per_share": 2, "previous_close": 31}
    reason, signal_proof = signal.classify_action(case.candidate, case.days, case.official)
    assert reason == actions.CASH_REDUCTION_HALT and signal_proof["version"] != signal.VERSION
    assert "companion_cash_dividend_reports" not in signal_proof
    assert signal.matches(signal_proof, reason, "1808.TW", case.dates, published_close=35)
    expected = [("2026-09-23", 35, 1.5)]
    if "2026-11-24" in dividend_days:
        expected.append(("2026-11-24", 36.25, 1.5))
    for evidence in (proof, signal_proof):
        dividends = evidence["companion_cash_dividends"]
        assert [(d["effective_date"], d["previous_close"], d["cash_per_share"]) for d in dividends] == expected
        assert all(d["source"] in evidence["sources"] for d in dividends)
    signal_row, = _collect_locked_signal_prices(
        [case.candidate], None, calendar=case.calendar,
        request=SimpleNamespace(windows=[len(case.days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: case.official, fetch_prices=lambda *args, **kwargs: {})
    next_row = _evaluate_locked_next_open(
        case.candidate, case.days, yahoo=case.yahoo, benchmark=case.benchmark, official=case.official,
        provider=case.provider, as_of_date=case.days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    for lane, row in (("signal_close", signal_row), ("next_open", next_row)):
        assert (row["status"], row["skip_reason"]) == ("skipped", actions.CASH_REDUCTION_HALT)
        assert terminal_evidence_matches(case.candidate, row, basis=lane, sessions=case.days[1:], as_of_date=case.days[-1])
    assert _recovery_matches_official_events(next_row, case.official.events, case.days)
    for key, value in (("cash_dividend", 1.51), ("previous_close", 34.99), ("notice", "權")):
        changed = [dict(e, **{key: value}) if e["effective_date"] == "2026-09-23" else e for e in case.official.events]
        assert not _recovery_matches_official_events(next_row, changed, case.days)


def test_reduction_dividend_summary_round_trip_and_tampering(db):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.forward_validation import (
        persisted_forward_validation_outcomes, upsert_forward_validation_results,
    )
    from ai_stock_sentinel.daily_radar.readiness import classify_window
    from ai_stock_sentinel.daily_radar.research_validation import (
        RESEARCH_TERMINAL_REASONS, _evaluate_locked_next_open,
    )
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_daily_radar_validation_read import add_candidate, add_run
    from test_signal_mixed_distribution import FREE

    case = reduction_dividend_window()
    candidate = case.candidate
    stored = add_candidate(db, add_run(db, case.days[0]), candidate["symbol"])
    candidate["candidate_id"] = stored.id
    row = _evaluate_locked_next_open(
        candidate, case.days, yahoo=case.yahoo, benchmark=case.benchmark, official=case.official,
        provider=case.provider, as_of_date=case.days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)
    write = upsert_forward_validation_results(db, [row], terminal_skip_reasons=RESEARCH_TERMINAL_REASONS)
    assert write["terminal_skipped_count"] == 1
    db.commit()
    summary, = persisted_forward_validation_outcomes(
        db, [candidate], windows=[row["window_days"]], as_of_date=case.days[-1],
        validation_version=row["validation_version"])
    assert "reviewed_official_window" not in summary["outcome"]
    assert "reviewed_official_window_sha256" in summary["outcome"]

    def classify(result):
        return classify_window(candidate, result, basis="next_open", window=row["window_days"],
                               as_of_date=case.days[-1], calendar=case.calendar)[:2]

    for result in (summary, row):
        assert classify(result) == ("terminal", actions.CASH_REDUCTION_HALT)
        for defect in ("amount", "report", "extra_report", "missing_report", "non_cash"):
            altered = deepcopy(result)
            proof = altered["outcome"][actions.PROVENANCE_KEY]
            dividend, = proof["companion_cash_dividends"]
            reports = proof["companion_cash_dividend_reports"]
            source = dividend["source"]
            url = source["source_url"]
            if defect == "amount":
                dividend["cash_per_share"] += 1
            elif defect == "report":
                reports[url]["title"] = "changed"
            elif defect == "extra_report":
                reports["extra"] = reports[url]
            elif defect == "missing_report":
                del proof["companion_cash_dividend_reports"]
            else:
                raw = reports[url]
                raw["data"][0][raw["fields"].index(FREE)] = "1 股"
                receipt = next(s for s in proof["sources"] if s["source_url"] == url)
                receipt["snapshot_sha256"] = source["snapshot_sha256"] = fingerprint(raw)
            assert classify(altered) == ("retryable", "terminal_evidence_unverified"), defect


@pytest.mark.parametrize("defect", ["cash_per_share", "previous_close", "detail_cash", "missing_window",
                                    "missing_lock", "missing_window_hash", "null_lock"])
def test_locked_next_open_reduction_dividends_reject_tampering(defect):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_EVIDENCE, lock_reviewed_next_open
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
    from test_signal_mixed_distribution import CASH

    case = reduction_dividend_window()
    row = _evaluate_locked_next_open(
        case.candidate, case.days, yahoo=case.yahoo, benchmark=case.benchmark, official=case.official,
        provider=case.provider, as_of_date=case.days[-1], benchmark_symbol="TAIEX", calendar=case.calendar)

    def matches(row):
        return terminal_evidence_matches(case.candidate, row, basis="next_open", sessions=case.days[1:],
                                         as_of_date=case.days[-1])

    assert matches(row)
    payload = row["outcome"]
    dividend, = payload[actions.PROVENANCE_KEY]["companion_cash_dividends"]
    if defect == "missing_window":
        del payload["reviewed_official_window"]
    elif defect == "missing_lock":
        del payload[PRICE_EVIDENCE]
    elif defect == "missing_window_hash":
        del payload["reviewed_official_window_sha256"]
    elif defect == "null_lock":
        payload[PRICE_EVIDENCE] = None
    elif defect == "detail_cash":
        calls = payload["reviewed_official_window"]["event_replay"]["calls"]
        detail = next(call["value"][0] for call in calls if call["request"]["args"][0] == twse.RIGHTS_DETAIL)
        detail["data"][0][detail["fields"].index(CASH)] = "2.25 元／股"
    else:
        dividend[defect] = 2.25 if defect == "cash_per_share" else 34.99
    assert not matches(row)
    if defect in {"cash_per_share", "previous_close"}:
        # Even a fresh lock over the altered claim must agree with the original exchange data.
        assert not matches(lock_reviewed_next_open(row, case.official))
    if defect in {"cash_per_share", "previous_close", "detail_cash"}:
        # The intermediate proof must reject the same tampering before either lock field exists.
        del payload[PRICE_EVIDENCE]
        del payload["reviewed_official_window_sha256"]
        assert not matches(row)


@pytest.mark.parametrize(("day", "cash"), [("2026-09-23", 1.874999), ("2026-09-23", 0),
                                           ("2026-11-24", 1.875), ("2026-11-12", 2.1), ("2026-11-10", 1.5)])
def test_reduction_dividends_reject_unexplained_yahoo_cash(day, cash):
    case = reduction_dividend_window(dividend_days=("2026-09-23", "2026-11-24"))
    next(row for row in case.yahoo if row["date"] == day)["dividends"] = cash
    with pytest.raises(ValueError, match="official_corporate_action_provider_event_mismatch"):
        prove_reduction_dividends(case)


def test_reduction_dividends_reject_duplicate_vendor_marker_and_wrong_reference_close():
    case = reduction_dividend_window()
    case.yahoo.append(dict(case.yahoo[1]))
    with pytest.raises(ValueError, match="official_corporate_action_provider_event_mismatch"):
        prove_reduction_dividends(case)
    case.yahoo.pop()
    signal_bar, = case.provider.official_research_history("1808.TW", start_date=case.days[0], end_date=case.days[0])
    signal_bar.update(dict.fromkeys(("open", "high", "low", "close"), 35.01))
    with pytest.raises(ValueError, match="official_corporate_action_reference_close_mismatch"):
        prove_reduction_dividends(case)


@pytest.mark.parametrize("day", ["2026-11-11", "2026-11-12", "2026-11-23"])
def test_reduction_dividends_require_a_distinct_trading_session(day):
    from ai_stock_sentinel.daily_radar.signal_action_evidence import classify_action
    case = reduction_dividend_window(dividend_days=(day,))
    assert classify_action(case.candidate, case.days, case.official) is None
    if day == "2026-11-23":
        assert prove_reduction_dividends(case) is None
    else:
        with pytest.raises(ValueError, match="official_corporate_action_event_outside_sessions"):
            prove_reduction_dividends(case)


@pytest.mark.parametrize("defect", ["empty", "duplicate", "halt", "resumption", "other_stock", "extra_parameter",
                                    "duplicate_parameter", "port", "missing_receipt", "zero", "unrelated_reason"])
def test_next_open_reduction_dividends_require_bound_detail_receipts(defect):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.research_validation import _recovery_matches_official_events
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
    case = reduction_dividend_window()
    reason, proof = prove_reduction_dividends(case)
    dividends = proof["companion_cash_dividends"]
    dividend, = dividends
    source = dividend["source"]
    if defect == "empty":
        dividends.clear()
    elif defect == "duplicate":
        dividends.append(dict(dividend))
    elif defect in {"halt", "resumption"}:
        dividend["effective_date"] = "2026-11-12" if defect == "halt" else "2026-11-23"
        source["source_url"] = source["source_url"].replace("20260923", dividend["effective_date"].replace("-", ""))
    elif defect == "missing_receipt":
        proof["sources"].remove(source)
    elif defect == "zero":
        dividend["cash_per_share"] = 0
    elif defect == "unrelated_reason":
        reason = actions.STOCK_DISTRIBUTION
    else:
        old, new = {"other_stock": ("1808", "1809"), "extra_parameter": ("?response=", "?extra=1&response="),
                    "duplicate_parameter": ("?response=", "?response=json&response="),
                    "port": (".com.tw/", ".com.tw:8443/")}[defect]
        source["source_url"] = source["source_url"].replace(old, new)
    row = {"symbol": "1808.TW", "evaluation_as_of_date": case.dates[-1], "skip_reason": reason,
           "outcome": {"return_basis": "next_open", "price_basis": "unadjusted_price",
                       "expected_target_date": case.dates[-1], actions.PROVENANCE_KEY: proof}}
    assert not terminal_evidence_matches(case.candidate, row, basis="next_open", sessions=case.days[1:], as_of_date=case.days[-1])
    assert not _recovery_matches_official_events(row, case.official.events, case.days)


@pytest.mark.parametrize(("notice", "changes"), [
    ("權", {}), ("息", {"A. 按普通股股東持股比例每千股無償配股": "1 股"}),
    ("息", {"C. (有償) 現金增資": "1 股"}), ("息", {"B. 員工紅利轉增資": "1 股"}),
    ("息", {"每股認購金額": "1 元／股"}), ("息", {"按股東持股比例每千股認購": "1 股"}),
    ("息", {"(每股配發現金股利)除息": "0 元／股"}),
])
def test_reduction_dividends_require_pure_dividend_terms(notice, changes):
    from ai_stock_sentinel.daily_radar.signal_action_evidence import classify_action
    case = reduction_dividend_window(notice=notice, detail_changes=changes)
    assert prove_reduction_dividends(case) is None
    assert classify_action(case.candidate, case.days, case.official) is None


@pytest.mark.parametrize("defect", ["hash", "cash", "close", "shares", "missing_detail", "missing_listing",
                                    "unexplained_dividend", "unexplained_reduction", "summary", "date"])
def test_reduction_dividends_replay_rejects_incomplete_or_conflicting_reports(defect):
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    case = reduction_dividend_window()
    reason, proof = signal.classify_action(case.candidate, case.days, case.official)
    reports = proof["action_reports"]
    path = ("TWTAUU?response=json&startDate=202610" if defect == "unexplained_reduction" else
            "TWT49U?response=json&startDate=202609" if defect in {"close", "unexplained_dividend", "missing_listing"}
            else "TWT49UDetail?")
    url, report = next((u, r) for u, r in reports.items() if path in u)
    if defect in {"missing_detail", "missing_listing"}:
        del reports[url]
    elif defect == "unexplained_dividend":
        report["data"].append(["115/09/24", "1808", "33.5", "息", "1808,20260924"])
    elif defect == "unexplained_reduction":
        report["data"].append(["115/10/01", "1808", "33.5", "退還股款", "1808,20260925"])
    elif defect in {"summary", "date"}:
        proof["companion_cash_dividends"][0].update(
            {"cash_per_share": 2} if defect == "summary" else {"effective_date": "2026-11-11"})
    else:
        field, value = {"hash": ("(每股配發現金股利)除息", "1.500 元／股"), "cash": ("(每股配發現金股利)除息", "1.6 元／股"),
                        "close": ("除權息前收盤價", "34"), "shares": ("C. (有償) 現金增資", "1 股")}[defect]
        report["data"][0][report["fields"].index(field)] = value
    if defect != "hash":
        next(s for s in proof["sources"] if s["source_url"] == url)["snapshot_sha256"] = fingerprint(report)
    proof["sha256"] = fingerprint({k: v for k, v in proof.items() if k != "sha256"})
    assert not signal.matches(proof, reason, "1808.TW", case.dates)


def test_reduction_dividends_retry_official_and_vendor_suffix_gaps():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.research_validation import _action_waits_for_vendor_prices
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    case = reduction_dividend_window()
    official = replace(case.official, stock={}, retryable_price_dates=frozenset(case.dates))
    row, = _collect_locked_signal_prices(
        [case.candidate], None, calendar=case.calendar,
        request=SimpleNamespace(windows=[len(case.days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: official, fetch_prices=lambda *args, **kwargs: {})
    assert row["skip_reason"] == "validation_price_source_unavailable"
    for stock, benchmark, waits in ((case.yahoo[:-1], case.benchmark, True), (case.yahoo, case.benchmark[:-1], True),
                                    (case.yahoo[:-1], case.benchmark[:1] + case.benchmark[2:], False)):
        assert _action_waits_for_vendor_prices(case.official, case.days, stock, benchmark,
                                              symbol="1808.TW", source_unavailable=False) is waits


def test_listed_pure_distribution_with_next_month_dividend_stays_in_review():
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse
    from ai_stock_sentinel.calibration.research_prices import INDEX_URL, STOCK_URL
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.signal_action_evidence import classify_action
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE, receipt

    days = [date(2026, 6, 29), date(2026, 6, 30), date(2026, 7, 1)]
    symbol = CANDIDATE["symbol"]
    code = symbol.split(".")[0]
    candidate = CANDIDATE | {"record_date": str(days[0]), "data_dates": {"ohlcv": str(days[0])}}

    def history(ticker, *, start_date, end_date):
        index = ticker == "TAIEX"
        path = (INDEX_URL if index else STOCK_URL).removeprefix(twse.TWSE)
        params = {"date": start_date.strftime("%Y%m01")} | ({} if index else {"stockNo": code})
        prices = [1000, 1000, 1000] if index else [100, 90.91, 88.91]
        rows = [bar(d, p) for d, p in zip(days, prices) if start_date <= d <= end_date]
        return [r | {"official_price_report": receipt(path, params, rows)} for r in rows]

    def capture(path, params):
        if path == twse.RIGHTS_DETAIL:
            pure = params["T1"] == "20260630"
            row = {"股票代號": code, CASH: "0 元／股" if pure else "2 元／股", FREE: "100 股" if pure else "0 股",
                   BONUS: "0 股", ISSUE: "0 股", "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
            raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                june = params["endDate"] == "20260630"
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
                           data=[["115年06月30日", code, "100", "權", f"{code},20260630"] if june else
                                 ["115年07月01日", code, "90.91", "息", f"{code},20260701"]])
        return raw, receipt(path, params, raw)

    provider = SimpleNamespace(official_research_history=history, capture_twse_report=capture)
    collector = OfficialPriceCollector(provider, return_basis="signal_close")
    evidence = collector.collect(symbol, days[0], days[-1])
    assert [event["notice"] for event in evidence.events] == ["權", "息"]
    assert evidence.rights_terms[str(days[1])]["kind"] == "stock_distribution"
    assert classify_action(candidate, days[:2], evidence)[1]["action"]["cash_per_share"] == 0
    assert classify_action(candidate, days, evidence) is None


@pytest.mark.parametrize("symbol", ["9906.TW", "1815.TWO"])
def test_pure_distribution_anchor_replays_only_uniform_history(symbol):
    from datetime import timedelta
    from urllib.parse import urlencode
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider, TPEX, TPEX_STOCK_PATH
    from ai_stock_sentinel.daily_radar import signal_action_evidence as signal
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_radar_entry_action_scope import anchored_signal
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE, receipt

    days = [date(2026, 9, 9), date(2026, 9, 10)]
    if symbol == "9906.TW":
        # Simulate 60 benchmark sessions across all four monthly reports.
        target = date(2026, 12, 9)
        days.extend(sorted(d for n in range(89) if (d := target - timedelta(days=n)).weekday() < 5)[-59:])
        assert len(days) == 61
    code = symbol.split(".")[0]

    def capture(path, params):
        if path == twse.RIGHTS_DETAIL:
            row = {"股票代號": code, CASH: "0 元／股", FREE: "8.5 股", BONUS: "0 股",
                   ISSUE: "0 股", "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
            raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        elif "date" in params:
            unit = "價" if "stockNo" in params else "指數"
            raw = {"stat": "OK", "title": f"115年 {code} 各日成交資訊", "date": params["date"],
                   "fields": ["日期", "成交股數", "成交金額", *[k + unit for k in ("開盤", "最高", "最低", "收盤")]],
                   "data": [[f"115/{d:%m/%d}", 1000, 100000, *([100] * 4)] for d in days
                            if d.strftime("%Y%m01") == params["date"]]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
                           data=[["115年09月10日", code, "100", "權", f"{code},20260910"]]
                           if params["startDate"] <= "20260910" <= params["endDate"] else [])
        return raw, receipt(path, params, raw)

    def tpex(path, params):
        raw = {"stat": "ok", "code": code, "date": "20260909~20260910"}
        if path == TPEX_STOCK_PATH:
            raw["date"] = "20260901"
            fields = ["日 期", "開盤", "最高", "最低", "收盤"]
            rows = [[f"115/09/{d:%d}", *([100] * 4)] for d in days]
        elif path == actions.TPEX_DISTRIBUTIONS:
            fields = ["除權息日期", "代號", "除權息前收盤價", "權/息", "現金股利", "每仟股無償配股",
                      "現金增資股數", "現金增資認購價", "按持股比例仟股認購"]
            rows = [["115/09/10", code, "100", "除權", "0", "8.5", "0", "0", "0"]]
        else:
            fields = ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資原因", "詳細資料"]
            rows = []
        raw["tables"] = [{"fields": fields, "data": rows, "totalCount": len(rows)}]
        return raw, {"source_url": f"{TPEX}{path}?{urlencode(params)}", "snapshot_sha256": fingerprint(raw),
                     "captured_at": "2026-12-10T09:00:00+00:00"}

    provider = RecoveringResearchPriceProvider()
    provider.capture_twse_report, provider.capture_tpex_report = capture, tpex
    evidence = OfficialPriceCollector(provider, return_basis="signal_close").collect(symbol, days[0], days[-1])
    result = anchored_signal(symbol, days, evidence, .99158515)
    assert result["target_date"] == str(days[-1])
    stripped = deepcopy(result["outcome"][signal.KEY])
    stripped.pop("basis_evidence")
    stripped["sha256"] = fingerprint({k: v for k, v in stripped.items() if k != "sha256"})
    assert not signal.matches(stripped, result["skip_reason"], symbol, list(map(str, days)), published_close=99.158515)
    anchored_signal(symbol, days, evidence, .991, valid=False)


def test_signal_mixed_distribution_requires_a_unique_effective_date_for_each_companion():
    from ai_stock_sentinel.daily_radar.signal_action_evidence import _select_terminal_event

    distribution = {"family": "rights", "notice": "權息", "effective_date": "2026-06-04"}
    dividend = {"family": "rights", "notice": "息", "effective_date": "2026-06-05", "cash_dividend": 2}
    scope = {"2026-06-04", "2026-06-05"}
    terms = {"2026-06-04": {"kind": "stock_distribution", "cash_per_share": 1, "free_shares_per_thousand": 100}}
    assert _select_terminal_event([distribution, dividend], scope, terms, symbol="5880.TW") is not None
    assert _select_terminal_event([distribution, dividend, dict(dividend)], scope, terms, symbol="5880.TW") is None


def rights_window(symbol="2890.TW"):
    from dataclasses import replace

    stock = [bar(SIGNAL, 100), bar(TARGET, 96)]
    receipt = {
        "source_url": "https://www.twse.com.tw/rwd/zh/exRight/TWT49UDetail?response=json&STK_NO=2890&T1=20260604",
        "captured_at": "2026-06-04T10:00:00Z",
        "snapshot_sha256": "a" * 64,
    }
    terms = {
        "date": str(TARGET),
        "symbol": symbol,
        "kind": "cash_rights_issue",
        "subscription_price": 50,
        "subscription_shares_per_thousand": 100,
        "source": receipt,
    }
    event = {"effective_date": str(TARGET), "family": "rights", "notice": "權", "previous_close": 100}
    basis = replace(
        official(stock, [event]), rights_terms={str(TARGET): terms}, event_coverage=frozenset(map(str, DAYS))
    )
    return dict(CANDIDATE, symbol=symbol), stock, basis


def test_signal_cash_issue_locks_the_official_reference_factor():
    from dataclasses import replace

    candidate, stock, evidence = rights_window()
    vendor = [r | {"open_observed": True} for r in stock]
    assert accept_signal_close_prices(candidate, DAYS, stock, evidence).reason
    assert accept_signal_close_prices(
        candidate, DAYS, [vendor[0], vendor[1] | {"open_observed": False}], evidence
    ).reason
    adjusted = accept_signal_close_prices(candidate, DAYS, vendor, evidence)
    assert adjusted.stock and adjusted.stock[-1]["close"] == pytest.approx(96 * 110 / 105)
    assert adjusted.proof["rights_terms"][0]["subscription_price"] == 50
    assert accept_signal_close_prices(candidate, DAYS, [stock[0], stock[1] | {"low": 94}], evidence).reason
    assert accept_signal_close_prices(candidate, DAYS, stock, replace(evidence, rights_terms={})).reason
    changed = [dict(evidence.events[0], previous_close=99)]
    assert accept_signal_close_prices(candidate, DAYS, stock, replace(evidence, events=changed)).reason


def test_listed_cash_issue_reuses_legacy_signal_price_lock(db):
    from dataclasses import replace
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector, PRICE_EVIDENCE
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    from ai_stock_sentinel.daily_radar.validation_preparation import ValidationAcceptanceConflict
    from test_daily_radar_validation_read import add_candidate, add_run
    from test_signal_mixed_distribution import BONUS, CASH, FREE, ISSUE, receipt

    candidate, stock, basis = rights_window()
    stored = add_candidate(db, add_run(db, SIGNAL), candidate["symbol"])
    stored.input_snapshot = candidate["input_snapshot"]
    candidate["candidate_id"] = stored.id
    detail = {"股票代號": "2890", CASH: "0 元／股", FREE: "0 股", BONUS: "0 股", ISSUE: "1000 股",
              "每股認購金額": "50 元／股", "按股東持股比例每千股認購": "100 股"}

    def capture(path, params):
        if path == twse.RIGHTS_DETAIL:
            raw = {"stat": "ok", "fields": list(detail), "data": [list(detail.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
                           data=[["115年06月04日", "2890", "100", "權", "2890,20260604"]])
        return raw, receipt(path, params, raw)

    def official_history(symbol, **kwargs):
        return list(basis.benchmark.values()) if symbol == "TAIEX" else stock

    provider = SimpleNamespace(capture_twse_report=capture, official_research_history=official_history)
    collector = OfficialPriceCollector(provider, return_basis="signal_close")
    vendor = [row | {"open_observed": True} for row in stock]

    def evaluate(evidence):
        row, = _collect_locked_signal_prices(
            [candidate], None, calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
            request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
            collect_official=lambda *args: evidence, fetch_prices=lambda *args, **kw: {candidate["symbol"]: vendor},
        )
        assert row["status"] == "validated"
        return row

    official = collector.collect(candidate["symbol"], SIGNAL, TARGET)
    # The old collector recorded this detail only in rights_terms, alongside three market reports.
    market_reports = tuple(r for r in official.report_sources if not r.detail)
    legacy = evaluate(replace(official, report_sources=market_reports))
    legacy_proof = legacy["outcome"][PRICE_EVIDENCE]
    assert len(legacy_proof["event_reports"]) == 3
    assert legacy_proof["sha256"] == "917b50f347a28ca8546dc97072758c3f0e249f8e54e7fe066ae1ae559d8fd7a9"
    assert upsert_forward_validation_results(db, [legacy])["records_written"] == 1
    current = evaluate(official)
    assert current["outcome"][PRICE_EVIDENCE]["sha256"] == legacy_proof["sha256"]
    assert upsert_forward_validation_results(db, [current])["records_written"] == 0

    for key, value in (("備註", "交易所更正明細"), ("每股認購金額", "51 元／股")):
        previous = detail.copy()
        detail[key] = value
        changed = evaluate(collector.collect(candidate["symbol"], SIGNAL, TARGET))
        with pytest.raises(ValidationAcceptanceConflict, match="validation_price_version_changed"):
            upsert_forward_validation_results(db, [changed])
        detail.clear()
        detail.update(previous)


@pytest.mark.parametrize("notice", ["除權", "權"])
def test_otc_subscription_uses_raw_next_open_and_verifies_index_and_cash(notice):
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms, supported_cash_issue_window

    candidate, stock, evidence = rights_window("8042.TWO")
    evidence.events[0]["notice"] = notice
    evidence.rights_terms[str(TARGET)]["source"]["source_url"] = (
        "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate=2026/06/03&endDate=2026/06/04"
    )
    raw = {"權/息": notice, "現金股利": "0", "每仟股無償配股": "0", "現金增資股數": "1000",
           "現金增資認購價": "50", "按持股比例仟股認購": "100"}
    terms = read_terms(candidate["symbol"], TARGET, raw, evidence.rights_terms[str(TARGET)]["source"], None)
    assert terms["kind"] == "cash_rights_issue"
    assert supported_cash_issue_window(evidence.events, str(SIGNAL), str(TARGET), lambda event: terms)
    vendor = [
        r
        | {
            "price_source": "yfinance",
            "stock_splits": 0,
            "dividends": 0,
            "corporate_actions_checked": True,
            "price_basis": "unadjusted_price",
        }
        for r in stock
    ]
    bench = [
        r | {"dividends": 0, "stock_splits": 0, "price_source": "yfinance"}
        for r in evidence.benchmark.values()
    ]

    def accept(stock_rows, index_rows):
        return accept_rights_prices(
            candidate, DAYS, stock_rows, evidence, basis="next_open", vendor_benchmark=index_rows
        )

    result = accept(vendor, bench)
    assert result and result.stock[-1]["open"] == stock[-1]["open"]
    assert result.stock[-1]["dividends"] == 0
    assert accept([vendor[0] | {"dividends": 5}, vendor[1]], bench)
    signal = {
        k: v
        for k, v in vendor[0].items()
        if k not in {"dividends", "stock_splits", "corporate_actions_checked"}
    }
    assert accept([signal, vendor[1]], bench)
    assert accept([vendor[0], vendor[1] | {"low": 96.001}], bench) is None
    assert accept(vendor, [bench[0], bench[1] | {"low": bench[1]["close"] + 0.001}]) is None
    assert accept(vendor, bench[:-1]) is None
    assert accept([vendor[0], vendor[1] | {"stock_splits": 2}], bench) is None
    assert accept(vendor, [bench[0], bench[1] | {"low": 9900}]) is None


@pytest.fixture
def tpex_mixed_issue_row():
    return {
        "權/息": "除權息", "現金股利": "18.00773559", "每仟股無償配股": "0",
        "現金增資股數": "20000000", "現金增資認購價": "290.00", "按持股比例仟股認購": "46.22447459",
    }


def test_tpex_mixed_issue_uses_exchange_terms_without_mops(tpex_mixed_issue_row):
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    def unexpected_disclosure(*args):
        pytest.fail("TPEX cash and subscription terms come from exDailyQ")

    def read(row):
        return read_terms("3260.TWO", date(2026, 9, 21), row, {}, None, disclosures=unexpected_disclosure)

    terms = read(tpex_mixed_issue_row)
    assert terms["kind"] == "cash_rights_issue"
    assert terms["cash_per_share"] == 18.00773559
    assert terms["issued_shares"] == 20000000
    assert "cash_disclosure" not in terms
    assert read(tpex_mixed_issue_row | {"每仟股無償配股": "10"}) is None


@pytest.fixture
def tpex_mixed_issue_window(tpex_mixed_issue_row):
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    signal, target = date(2026, 9, 18), date(2026, 9, 21)
    days = [signal, target]
    symbol = "3260.TWO"
    candidate = dict(CANDIDATE, symbol=symbol, record_date=str(signal), data_dates={"ohlcv": str(signal)},
                     input_snapshot={"ohlcv": {"close": 396.50}})
    receipt = {
        "source_url": "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate=2026/09/18&endDate=2026/09/21",
        "captured_at": "2026-09-21T10:00:00Z", "snapshot_sha256": "a" * 64,
    }
    terms = read_terms(symbol, target, tpex_mixed_issue_row, receipt, None)
    stock = [bar(signal, 396.50, "tpex_test"), bar(target, 375., "tpex_test")]
    event = {"family": "rights", "notice": "除權息", "effective_date": str(target), "previous_close": 396.50}
    evidence = OfficialPriceEvidence(
        {r["date"]: r for r in stock}, {str(day): bar(day, 10000) for day in days}, [event],
        event_coverage=frozenset(map(str, days)), rights_terms={str(target): terms},
    )
    return candidate, days, stock, evidence


@pytest.mark.parametrize("basis", ["next_open", "signal_close"])
@pytest.mark.parametrize("issued", ["20000000", "0"])
def test_tpex_mixed_issue_collected_from_exdailyq(tpex_mixed_issue_row, basis, issued):
    from urllib.parse import urlencode
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.calibration.research_prices import TPEX
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector, PRICE_EVIDENCE
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    signal, target = date(2026, 9, 18), date(2026, 9, 21)
    days = [signal, target]
    symbol = "3260.TWO"
    candidate = dict(CANDIDATE, symbol=symbol, record_date=str(signal), data_dates={"ohlcv": str(signal)},
                     input_snapshot={"ohlcv": {"close": 396.50}})
    stock = [bar(signal, 396.50, "tpex_test"), bar(target, 375, "tpex_test")]
    index = [bar(day, 10000) for day in days]

    def capture(path, params):
        if path == actions.TPEX_DISTRIBUTIONS:
            row = {"除權息日期": "115/09/21", "代號": "3260", "除權息前收盤價": "396.50",
                   **tpex_mixed_issue_row, "現金增資股數": issued}
            table = {"fields": list(row), "data": [list(row.values())], "totalCount": 1}
        else:
            assert path == actions.TPEX_REDUCTIONS
            table = {"fields": ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資原因", "詳細資料"],
                     "data": [], "totalCount": 0}
        raw = {"stat": "OK", "date": "20260918~20260921", "tables": [table]}
        return raw, {"source_url": f"{TPEX}{path}?{urlencode(params)}", "snapshot_sha256": fingerprint(raw),
                     "captured_at": "2026-09-21T10:00:00Z"}

    provider = SimpleNamespace(
        official_research_history=lambda ticker, **_: index if ticker == "TAIEX" else stock,
        capture_tpex_report=capture,
        capture_rights_disclosures=lambda *args: pytest.fail("exDailyQ already contains the TPEX terms"),
    )
    official = OfficialPriceCollector(provider, return_basis=basis).collect(symbol, signal, target)
    assert [event["notice"] for event in official.events] == ["除權息"]
    if issued == "0":
        assert official.rights_terms == {}
    else:
        assert official.rights_terms[str(target)]["kind"] == "cash_rights_issue"

    if basis == "next_open":
        yahoo = [row | {"price_source": "yfinance", "price_basis": "unadjusted_price", "stock_splits": 0,
                        "corporate_actions_checked": True, "dividends": 18.007736 if row["date"] == str(target) else 0}
                 for row in stock]
        benchmark = [row | {"stock_splits": 0, "dividends": 0} for row in index]
        result = _evaluate_locked_next_open(candidate, days, yahoo=yahoo, benchmark=benchmark, official=official,
            provider=provider, as_of_date=target, benchmark_symbol="TAIEX", calendar=SimpleNamespace(sessions=days))
        if issued == "0":
            assert result["skip_reason"] == "official_corporate_action_in_window"
        else:
            assert result["status"] == "validated"
            proof, = result["outcome"][PRICE_EVIDENCE]["rights_terms"]
            assert (proof["symbol"], proof["date"], proof["kind"]) == (symbol, str(target), "cash_rights_issue")
            assert (proof["issued_shares"], proof["cash_per_share"]) == (20000000, 18.00773559)
            assert proof["source"]["source_url"] == TPEX + actions.TPEX_DISTRIBUTIONS
    else:
        adjusted = [bar(signal, 396.50 - 18.00773559, "yfinance"), bar(target, 375, "yfinance")]
        result = accept_signal_close_prices(candidate, days, [r | {"open_observed": True} for r in adjusted], official)
        assert result.reason == ("official_corporate_action_in_window" if issued == "0" else None)


def test_tpex_mixed_issue_next_open_locks_raw_price_and_official_cash(tpex_mixed_issue_window):
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices
    from ai_stock_sentinel.daily_radar.rights_terms import supported_cash_issue_window

    candidate, days, stock, evidence = tpex_mixed_issue_window
    vendor = [r | {"price_basis": "unadjusted_price", "corporate_actions_checked": True, "stock_splits": 0,
                   "dividends": 0, "price_source": "yfinance"} for r in stock]
    benchmark = [r | {"stock_splits": 0, "dividends": 0} for r in evidence.benchmark.values()]

    def accept(cash):
        return accept_rights_prices(candidate, days, [vendor[0], vendor[1] | {"dividends": cash}], evidence,
                                    basis="next_open", vendor_benchmark=benchmark)

    def supported():
        return supported_cash_issue_window(evidence.events, *map(str, days),
                                           lambda e: evidence.rights_terms.get(e["effective_date"]))

    assert supported()
    result = accept(18.007736)
    assert result and result.stock[1]["open"] == stock[1]["open"]
    assert result.stock[1]["dividends"] == 18.00773559
    term, = result.proof["rights_terms"]
    assert term["cash_per_share"] == 18.00773559
    assert term["subscription_price"] == 290 and term["subscription_shares_per_thousand"] == 46.22447459
    for incorrect in (18.007735, 18.01, 18.0077358):
        assert accept(incorrect) is None
    evidence.events[0]["notice"] = "權息"
    assert not supported()
    assert accept(18.007736) is None


def test_tpex_mixed_issue_signal_close_checks_dividend_only_prices(tpex_mixed_issue_window):
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices

    candidate, days, stock, evidence = tpex_mixed_issue_window
    vendor = [bar(days[0], 396.50 - 18.00773559, "yfinance"), bar(days[1], stock[1]["close"], "yfinance")]
    vendor = [r | {"open_observed": True} for r in vendor]
    result = accept_rights_prices(candidate, days, vendor, evidence, basis="signal_close")
    rate = 46.22447459 / 1000
    factor = (396.50 - 18.00773559 + 290 * rate) / ((1 + rate) * 396.50)
    assert result and result.stock[1]["close"] == pytest.approx(stock[1]["close"] / factor)
    assert result.proof["rights_terms"][0]["cash_per_share"] == 18.00773559
    vendor[0]["low"] -= .01
    assert accept_rights_prices(candidate, days, vendor, evidence, basis="signal_close") is None


def test_two_issues_verify_each_reference_and_the_rights_applicable_to_each_date():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices

    candidate, _, source = rights_window()
    days = [SIGNAL, TARGET, date(2026, 6, 5)]
    stock = [bar(d, v) for d, v in zip(days, [100, 105, 110], strict=True)]
    benchmark = [bar(d, 1000) for d in days]
    first = source.events[0]
    second = dict(first, effective_date=str(days[-1]), previous_close=105)
    terms = source.rights_terms[str(TARGET)]
    source = replace(
        source,
        events=[second, first],
        stock={r["date"]: r for r in stock},
        benchmark={r["date"]: r for r in benchmark},
        rights_terms={
            str(TARGET): terms,
            str(days[-1]): dict(
                terms,
                date=str(days[-1]),
                subscription_price=90,
                source=terms["source"]
                | {"source_url": terms["source"]["source_url"].replace("20260604", "20260605")},
            ),
        },
        event_coverage=frozenset(map(str, days)),
    )
    factor2 = (105 + 9) / 1.1 / 105
    vendor = [
        r
        | {k: r[k] * (factor2 if i == 1 else 1) for k in ("open", "high", "low", "close")}
        | {
            "corporate_actions_checked": True,
            "price_basis": "unadjusted_price",
            "dividends": 0,
            "stock_splits": 0,
        }
        for i, r in enumerate(stock)
    ]
    bm = [r | {"dividends": 0, "stock_splits": 0} for r in benchmark]

    def accept(rows, official=source):
        return accept_rights_prices(candidate, days, rows, official, basis="next_open", vendor_benchmark=bm)

    passed = accept(vendor)
    assert passed and len(passed.proof["rights_terms"]) == 2
    assert passed.stock == [
        r
        | {
            "price_basis": "unadjusted_price",
            "corporate_actions_checked": True,
            "corporate_action_source": "official_reports",
            "dividends": 0,
            "stock_splits": 0,
        }
        for r in stock
    ]
    assert accept(vendor, replace(source, events=[first, first, second])) is None
    assert accept(vendor, replace(source, events=[first, dict(second, previous_close=100)])) is None
    assert accept([*vendor[:-1], vendor[-1] | {"low": 109}]) is None


def test_signal_action_round_trip_and_conflicting_validated_return(db):
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
    from ai_stock_sentinel.daily_radar.readiness import classify_window
    from ai_stock_sentinel.daily_radar.signal_action_evidence import KEY
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
    from test_daily_radar_validation_read import add_run, add_candidate

    dates, evidence = reduction_window()
    days = list(map(date.fromisoformat, dates))
    calendar = SimpleNamespace(sessions=days, through=days[-1])
    stored = add_candidate(db, add_run(db, SIGNAL), CANDIDATE["symbol"])
    candidate = CANDIDATE | {"candidate_id": stored.id}
    (row,) = _collect_locked_signal_prices(
        [candidate],
        None,
        calendar=calendar,
        request=SimpleNamespace(windows=[3], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence,
        fetch_prices=lambda *args, **kwargs: {},
    )
    assert row["skip_reason"] == "cash_reduction_halt_in_window"
    active_day = dates[0]
    quote = evidence.stock[active_day]
    (conflicting,) = _collect_locked_signal_prices(
        [candidate],
        None,
        calendar=calendar,
        request=SimpleNamespace(windows=[3], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence,
        fetch_prices=lambda *args, **kwargs: {candidate["symbol"]: [quote, quote | {"close": 99}]},
    )
    assert conflicting["skip_reason"] == "conflicting_price_records"
    result = upsert_forward_validation_results(db, [row], calendar=calendar)
    assert result["terminal_skipped_count"] == 1
    saved = db.scalar(select(DailyRadarForwardValidationResult))
    assert (
        classify_window(
            candidate,
            dict(row, outcome=saved.outcome),
            basis="signal_close",
            window=3,
            as_of_date=days[-1],
            calendar=calendar,
        )[0]
        == "terminal"
    )
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["records_written"] == 0
    bad = deepcopy(row)
    bad["outcome"][KEY]["action"]["share_ratio"] = 0.95
    with pytest.raises(ValueError, match="invalid_signal_action_evidence"):
        upsert_forward_validation_results(db, [bad], calendar=calendar)
    saved.status, saved.skip_reason, saved.outcome = (
        "skipped",
        "conflicting_price_records",
        {"conflict_fields": ["open"]},
    )
    db.flush()
    conflict = upsert_forward_validation_results(db, [row], calendar=calendar)
    assert conflict["preserved_conflicts"][0]["reason"] == "conflicting_price_records"
    assert saved.outcome == {"conflict_fields": ["open"]}
    # A pre-existing validated row owns its value, and the disagreement reaches the worker.
    saved.status, saved.skip_reason, saved.outcome = "validated", None, {"forward_return_pct": 3}
    db.flush()
    # Another writer committed after collection had recorded an absent result.
    expected = {(stored.id, row["window_days"], row["validation_version"]): None}
    conflict = upsert_forward_validation_results(db, [row], calendar=calendar, expected_revisions=expected)
    assert conflict["preserved_conflicts"][0]["reason"] == "validated_return_conflicts_with_corporate_action"
    assert saved.outcome == {"forward_return_pct": 3}


def test_unavailable_rights_detail_waits_for_the_provider():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.price_acceptance import refused_prices

    _, _, evidence = rights_window()
    unavailable = replace(evidence, unavailable_terms=frozenset({str(TARGET)}))
    row = {"target_date": str(TARGET)}
    assert (
        refused_prices(
            row,
            "official_corporate_action_in_window",
            unavailable,
            sessions=DAYS,
            event_requires_prices=False,
        )["skip_reason"]
        == "validation_price_source_unavailable"
    )
    assert (
        refused_prices(
            row,
            "official_corporate_action_in_window",
            unavailable,
            sessions=[SIGNAL],
            event_requires_prices=False,
        )["skip_reason"]
        == "official_corporate_action_in_window"
    )


def test_signal_reduction_rejects_partial_trading_inside_official_halt(monkeypatch):
    from ai_stock_sentinel.daily_radar import next_open_action_scope
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.signal_action_evidence import classify_action

    days, evidence = reduction_window()
    partial_day = date.fromisoformat(days[2])

    def history(symbol, *, start_date, end_date):
        return list((evidence.benchmark if symbol == "TAIEX" else evidence.stock).values())

    def events(symbol, start, end, collector, **kwargs):
        collector.sources.extend(evidence.report_sources)
        return evidence.events

    monkeypatch.setattr(next_open_action_scope, "_events", events)
    provider = SimpleNamespace(
        official_research_history=history, has_partial_official_price=lambda symbol, day: day == partial_day
    )
    collected = OfficialPriceCollector(provider).collect(
        CANDIDATE["symbol"], SIGNAL, date.fromisoformat(days[-1])
    )
    assert classify_action(CANDIDATE, days, collected) is None


def test_malformed_rights_detail_is_an_isolated_data_error():
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    with pytest.raises(ValueError, match="invalid_report"):
        read_terms("2890.TW", TARGET, {}, {}, lambda *args: ([], {}))


def test_cash_issue_vendor_outage_remains_retryable():
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy

    candidate, stock, evidence = rights_window()

    def busy(*args, **kwargs):
        raise SourceDependencyBusy(["yahoo"], None)

    def evaluate(fetch):
        (row,) = _collect_locked_signal_prices(
            [candidate],
            None,
            calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
            request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
            collect_official=lambda *args: evidence,
            fetch_prices=fetch,
        )
        return row

    assert evaluate(lambda *args, **kwargs: {})["skip_reason"] == "validation_price_source_unavailable"
    later = date(2026, 6, 8)
    another = dict(candidate, candidate_id=2, record_date="2026-06-05")
    mixed = _collect_locked_signal_prices(
        [candidate, another],
        None,
        calendar=SimpleNamespace(sessions=[*DAYS, date(2026, 6, 5), later], through=later),
        request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence,
        fetch_prices=lambda *args, **kwargs: {candidate["symbol"]: [bar(later, 100)]},
    )
    assert mixed[0]["skip_reason"] == "validation_price_source_unavailable"
    assert evaluate(busy)["skip_reason"] == "validation_price_source_unavailable"
    assert (
        evaluate(lambda *args, **kwargs: {candidate["symbol"]: [r | {"open_observed": True} for r in stock]})[
            "status"
        ]
        == "validated"
    )


@pytest.mark.parametrize("source", ["stock", "benchmark"])
def test_cash_issue_retries_only_a_temporary_official_price_gap(source):
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    candidate, stock, evidence = rights_window()
    vendor = [row | {"open_observed": True} for row in stock]

    def evaluate(official_prices):
        (row,) = _collect_locked_signal_prices(
            [candidate], None, calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
            request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
            collect_official=lambda *args: official_prices,
            fetch_prices=lambda *args, **kwargs: {candidate["symbol"]: vendor},
        )
        return row

    missing = replace(evidence, **{source: {}})
    delayed = replace(missing, retryable_price_dates=frozenset({str(TARGET)}))
    assert evaluate(delayed)["skip_reason"] == "validation_price_source_unavailable"
    disqualifier = {"family": "face_value", "effective_date": str(TARGET)}
    unsupported = replace(delayed, events=[*delayed.events, disqualifier])
    assert evaluate(unsupported)["skip_reason"] == "official_corporate_action_in_window"
    assert evaluate(missing)["skip_reason"] == "official_corporate_action_in_window"
    unrelated_outage = replace(missing, retryable_price_dates=frozenset({"2020-01-01"}))
    assert evaluate(unrelated_outage)["skip_reason"] == "official_corporate_action_in_window"
    assert evaluate(evidence)["status"] == "validated"


def test_a_paid_issue_and_a_separate_mixed_distribution_remain_in_review():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    candidate, stock, evidence = rights_window()
    later = date(2026, 6, 5)
    mixed = {"family": "rights", "notice": "權息", "effective_date": str(later), "previous_close": 96}
    official = replace(evidence, stock={}, events=[*evidence.events, mixed],
        event_coverage=frozenset(map(str, [*DAYS, later])),
        rights_terms=dict(evidence.rights_terms) | {str(later): {"kind": "stock_distribution", "cash_per_share": 2}},
        retryable_price_dates=frozenset({str(later)}))
    row, = _collect_locked_signal_prices([candidate], None, calendar=SimpleNamespace(sessions=[*DAYS, later], through=later),
        request=SimpleNamespace(windows=[2], benchmark_symbol="TAIEX"), collect_official=lambda *a: official,
        fetch_prices=lambda *a, **kw: {candidate["symbol"]: stock})
    assert row["skip_reason"] == "official_corporate_action_in_window"


@pytest.mark.parametrize("failed_report", ["stock", "benchmark"])
def test_optional_suspension_waits_do_not_extend_a_paid_issue_price_retry(db, monkeypatch, failed_report):
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from ai_stock_sentinel.daily_radar import trading_status
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.work_queue import ensure_work
    from ai_stock_sentinel.daily_radar.work_executor import price_retry_time

    now = datetime(2026, 6, 4, tzinfo=timezone.utc)
    short, long = now + timedelta(minutes=2), now + timedelta(hours=1)
    candidate, _, evidence = rights_window()
    gate = ensure_work(db, identity={"gate": "twse"}, stage="provider-gate", lane="source",
        run_date=None, scope={}, input_revision="a" * 64, retry_at=now)
    old = {gate.work_key: short.isoformat(), "monthly": short.isoformat()}
    store = SimpleNamespace(dependencies=old.copy())
    def blocked(*args):
        store.dependencies.update({gate.work_key: long.isoformat(), "suspension": long.isoformat()})
        raise OSError("suspension timeout")
    monkeypatch.setattr(trading_status, "collect_target_suspension", blocked)
    collector = OfficialPriceCollector(SimpleNamespace(source_store=store), return_basis="signal_close")
    # A successfully loaded stock report with no target quote may mean a halt.
    provider = collector.provider
    def history(symbol, **kwargs):
        if (symbol == "TAIEX") == (failed_report == "benchmark"):
            raise OSError("price timeout")
        return []
    provider.official_research_history = history
    from ai_stock_sentinel.daily_radar import next_open_action_scope
    monkeypatch.setattr(next_open_action_scope, "_events", lambda *a, **kw: [])
    monthly = collector._collect_range(candidate["symbol"], SIGNAL, TARGET)
    delayed = replace(monthly, events=evidence.events, rights_terms=evidence.rights_terms)
    monkeypatch.setattr(collector, "_collect_range", lambda *args: delayed)
    assert collector.collect(candidate["symbol"], SIGNAL, TARGET).suspension_error
    assert store.dependencies["suspension"] == long.isoformat()
    expected = short if failed_report == "stock" else long
    assert price_retry_time(db, now, store.dependencies, collector.optional_suspension_waits) == expected
    gate.state, gate.retry_at = "waiting_provider", long
    db.flush()
    assert price_retry_time(db, now, store.dependencies, collector.optional_suspension_waits) == long


def test_a_missing_price_report_for_a_whole_halted_month_cannot_prove_no_trades():
    from ai_stock_sentinel.daily_radar.signal_action_evidence import _covers_sources
    from ai_stock_sentinel.calibration.official_corporate_actions import CASH_REDUCTION_HALT
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse

    days = ["2026-05-29", "2026-06-01", "2026-06-30", "2026-07-01"]

    def receipt(path):
        return {
            "source_url": "https://www.twse.com.tw" + path,
            "snapshot_sha256": "a" * 64,
            "captured_at": "2026-07-01T10:00:00Z",
        }

    stock = lambda month: receipt(f"/exchangeReport/STOCK_DAY?stockNo=5880&date=2026{month}01")
    receipts = [
        receipt(f"{path}?startDate=20260529&endDate=20260701")
        for path in (twse.EX_RIGHTS, twse.REDUCTION, twse.FACE_VALUE)
    ]
    receipts += [receipt(f"/indicesReport/MI_5MINS_HIST?date=2026{m}01") for m in ("05", "06", "07")]
    receipts += [
        stock("05"),
        stock("07"),
        receipt("/rwd/zh/reducation/TWTAVUDetail?STK_NO=5880&FILE_DATE=20260528"),
    ]
    args = (CASH_REDUCTION_HALT, "5880.TW", days[-1], days[1], days)
    assert not _covers_sources(receipts, *args)
    assert _covers_sources(receipts + [stock("06")], *args)


def test_price_recovery_rejects_a_calendar_missing_an_official_session():
    from dataclasses import replace

    candidate, stock, evidence = rights_window()
    days = [SIGNAL, date(2026, 6, 5)]
    official_target = str(days[-1])
    evidence = replace(
        evidence,
        stock={r["date"]: r for r in [*stock, bar(days[-1], 96)]},
        benchmark={r["date"]: r for r in [*evidence.benchmark.values(), bar(days[-1], 10000)]},
        events=[evidence.events[0] | {"effective_date": official_target}],
        event_coverage=frozenset(map(str, [*DAYS, days[-1]])),
    )
    source = evidence.rights_terms[str(TARGET)]
    evidence = replace(
        evidence,
        rights_terms={
            official_target: source
            | {
                "date": official_target,
                "source": source["source"]
                | {"source_url": source["source"]["source_url"].replace("20260604", "20260605")},
            }
        },
    )
    vendor = [r | {"open_observed": True} for r in evidence.stock.values()]
    assert accept_signal_close_prices(candidate, days, vendor, evidence).reason
    dividend = {
        "family": "rights",
        "effective_date": official_target,
        "notice": "息",
        "cash_dividend": 2,
        "previous_close": 100,
    }
    assert accept_signal_close_prices(candidate, days, vendor, replace(evidence, events=[dividend])).reason


def test_same_day_cash_dividend_and_paid_issue_checks_both_price_bases():
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices

    candidate, stock, evidence = rights_window()
    event = evidence.events[0]
    event['notice'] = '權息'
    terms = evidence.rights_terms[str(TARGET)]
    terms['cash_per_share'] = 2.0
    # (100 - 2 + 0.1 * 50) / (1 + 0.1) on the effective day.
    factor = 103 / 110
    vendor = [r | {'open_observed': True, 'stock_splits': 0, 'corporate_actions_checked': True,
                   'price_basis': 'unadjusted_price', 'dividends': 2 if r['date'] == str(TARGET) else 0}
              for r in stock]
    adjusted = accept_signal_close_prices(candidate, DAYS, vendor, evidence)
    assert adjusted.stock and adjusted.stock[-1]['close'] == pytest.approx(96 / factor)
    benchmark = [r | {'dividends': 0, 'stock_splits': 0} for r in evidence.benchmark.values()]
    def research(bars):
        return accept_rights_prices(candidate, DAYS, bars, evidence, basis='next_open', vendor_benchmark=benchmark)
    result = research(vendor)
    assert result and result.stock[-1]['close'] == 96 and result.stock[-1]['dividends'] == 2
    assert not research([vendor[0], vendor[1] | {'dividends': 3}])
    terms.pop('cash_per_share')
    assert accept_signal_close_prices(candidate, DAYS, vendor, evidence).reason


def test_dividend_only_vendor_scale_and_rounded_cash_need_reconciled_mixed_terms():
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices

    candidate, stock, official = rights_window()
    official.events[0]['notice'] = '權息'
    terms = official.rights_terms[str(TARGET)]
    terms.update(cash_per_share=.471403, cash_disclosure={'declared_cash_per_share': '0.47140374'})
    scale = 1 - .47140374 / 100
    fields = ('open', 'high', 'low', 'close')
    adjusted = [r | {'open_observed': True} for r in stock]
    adjusted[0].update({k: stock[0][k] * scale for k in fields})
    accepted = accept_signal_close_prices(candidate, DAYS, adjusted, official)
    assert accepted.stock[-1]['close'] == pytest.approx(96 * 110 / (105 - .47140374))
    assert accept_signal_close_prices(candidate, DAYS, [adjusted[0] | {'low': adjusted[0]['low'] - .01},
                                                        adjusted[1]], official).reason
    vendor = [r | {'stock_splits': 0, 'corporate_actions_checked': True, 'price_basis': 'unadjusted_price',
                   'dividends': .471404 if r['date'] == str(TARGET) else 0} for r in stock]
    benchmark = [r | {'dividends': 0, 'stock_splits': 0} for r in official.benchmark.values()]
    def accept():
        return accept_rights_prices(candidate, DAYS, vendor, official, basis='next_open', vendor_benchmark=benchmark)
    for reported in (.471403, .47140374, .471404):
        vendor[-1]['dividends'] = reported
        result = accept()
        assert result.stock[-1]['close'] == 96
        assert result.stock[-1]['dividends'] == .47140374
    vendor[-1]['dividends'] = .4714033
    assert accept() is None
    vendor[-1]['dividends'] = .471404
    terms.pop('cash_disclosure')
    assert accept() is None


@pytest.mark.parametrize('late', ['stock', 'benchmark'])
def test_next_open_mixed_issue_retries_a_vendor_suffix_and_then_settles(late):
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
    candidate, stock, official = rights_window()
    official.events[0]['notice'] = '權息'
    official.rights_terms[str(TARGET)]['cash_per_share'] = 2.
    vendor = [r | {'stock_splits': 0, 'corporate_actions_checked': True, 'price_basis': 'unadjusted_price',
                   'dividends': 2. if r['date'] == str(TARGET) else 0} for r in stock]
    benchmark = [r | {'dividends': 0, 'stock_splits': 0} for r in official.benchmark.values()]
    def evaluate(stock_rows, index_rows):
        return _evaluate_locked_next_open(candidate, DAYS, yahoo=stock_rows, benchmark=index_rows,
            official=official, provider=SimpleNamespace(), as_of_date=TARGET, benchmark_symbol='TAIEX',
            calendar=SimpleNamespace(sessions=DAYS))
    pending = evaluate(vendor[:1] if late == 'stock' else vendor, benchmark[:1] if late == 'benchmark' else benchmark)
    assert pending['skip_reason'] == 'validation_price_source_unavailable'
    assert pending['outcome'].get('forward_return_pct') is None
    assert evaluate(vendor, benchmark)['status'] == 'validated'


@pytest.mark.parametrize(("symbol", "companion", "duplicate_date", "waits"), [
    ("2890.TW", "權", False, True),
    ("2890.TW", "息", False, False),
    ("2890.TW", "權", True, False),
    ("8042.TWO", "除權", False, False),
])
def test_next_open_distribution_only_waits_for_replayable_companions(symbol, companion, duplicate_date, waits):
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    candidate, stock, evidence = rights_window(symbol)
    later = date(2026, 6, 5)
    days = [*DAYS, later]
    first = str(TARGET)
    second = first if duplicate_date else str(later)
    stock_terms = {"kind": "stock_distribution", "free_shares_per_thousand": 100.0, "cash_per_share": 3.0}
    terms = {first: stock_terms}
    event = {"family": "rights", "notice": companion, "effective_date": second}
    if companion == "息":
        event["cash_dividend"] = 2.0
    elif second != first:
        terms[second] = {"kind": "cash_rights_issue"}
    evidence = replace(evidence, rights_terms=terms, event_coverage=frozenset(map(str, days)), events=[
        {"family": "rights", "effective_date": first, "notice": "權息" if symbol.endswith(".TW") else "除權息"}, event,
    ])
    row = _evaluate_locked_next_open(
        candidate, days, yahoo=stock, benchmark=list(evidence.benchmark.values()), official=evidence,
        provider=SimpleNamespace(), as_of_date=later, benchmark_symbol="TAIEX", calendar=SimpleNamespace(sessions=days),
    )
    assert row["skip_reason"] == ("validation_price_source_unavailable" if waits else "official_corporate_action_in_window")


def test_later_issue_can_scale_either_verified_dividend_representation():
    from datetime import timedelta
    from ai_stock_sentinel.daily_radar.rights_prices import _research_prices
    later = TARGET + timedelta(days=1)
    dates = [SIGNAL, TARGET, later]
    stock = [bar(d, 100.) for d in dates]
    benchmark = [bar(d, 1000.) | {'dividends': 0, 'stock_splits': 0} for d in dates]
    amounts = {str(TARGET): .47140374}
    terms = [{'date': str(TARGET), 'cash_per_share': .471403, 'cash_disclosure': {'declared_cash_per_share': '0.47140374'}}]
    for representation in (.471403, .47140374):
        source = [r | {'price_basis': 'unadjusted_price', 'stock_splits': 0, 'corporate_actions_checked': True,
                       'dividends': representation * .95 if r['date'] == str(TARGET) else 0} for r in stock]
        result = _research_prices(source, benchmark, stock, benchmark, {str(later): .95}, amounts, terms)
        assert result[0][1]['dividends'] == .47140374


def test_tpex_dividend_rounds_half_up_after_a_later_issue():
    from ai_stock_sentinel.daily_radar.rights_prices import _research_prices

    later = date(2026, 6, 5)
    stock = [bar(day, 100.) for day in [SIGNAL, TARGET, later]]
    benchmark = [bar(day, 1000.) | {"dividends": 0, "stock_splits": 0} for day in [SIGNAL, TARGET, later]]
    vendor = [r | {"price_basis": "unadjusted_price", "stock_splits": 0, "corporate_actions_checked": True,
                   "dividends": 0} for r in stock]
    cash = 18.00771
    terms = [{"symbol": "3260.TWO", "date": str(TARGET), "kind": "cash_rights_issue", "cash_per_share": cash}]

    def accept(reported):
        vendor[1]["dividends"] = reported
        return _research_prices(vendor, benchmark, stock, benchmark, {str(later): .95}, {str(TARGET): cash}, terms)

    # 18.00771 × .95 = 17.1073245, exactly halfway between two six-place amounts.
    assert accept(17.107325)[0][1]["dividends"] == cash
    assert accept(17.107324) is None


def test_signal_close_pure_distribution_and_reduction_retry_on_temporary_report_gap():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    candidate, stock, evidence = rights_window()
    pure_dist = replace(
        evidence,
        stock={},
        rights_terms={str(TARGET): {"kind": "stock_distribution", "free_shares_per_thousand": 10.0, "cash_per_share": 0.0}},
        retryable_price_dates=frozenset({str(TARGET)}),
    )
    row, = _collect_locked_signal_prices(
        [candidate], None, calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
        request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
        collect_official=lambda *a: pure_dist, fetch_prices=lambda *a, **kw: {},
    )
    assert row["skip_reason"] == "validation_price_source_unavailable"

    permanent_parse_error = replace(
        pure_dist,
        unavailable_dates=frozenset({str(TARGET)}),
        retryable_price_dates=frozenset(),
    )
    row_perm, = _collect_locked_signal_prices(
        [candidate], None, calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
        request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
        collect_official=lambda *a: permanent_parse_error, fetch_prices=lambda *a, **kw: {},
    )
    assert row_perm["skip_reason"] == "official_corporate_action_in_window"

    reduction = replace(
        evidence,
        events=[{"family": "reduction", "start_date": str(TARGET), "effective_date": str(TARGET),
                 "action": {"type": "cash_reduction", "halt_start": str(SIGNAL), "effective_date": str(TARGET)}}],
        rights_terms={},
        unavailable_dates=frozenset({str(SIGNAL)}),
        retryable_price_dates=frozenset({str(SIGNAL)}),
    )
    row2, = _collect_locked_signal_prices(
        [candidate], None, calendar=SimpleNamespace(sessions=DAYS, through=TARGET),
        request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
        collect_official=lambda *a: reduction, fetch_prices=lambda *a, **kw: {},
    )
    assert row2["skip_reason"] == "validation_price_source_unavailable"


@pytest.mark.parametrize(("missing_stock", "missing_index", "expected_reason"), [
    ("2026-06-10", None, "validation_price_source_unavailable"),
    ("2026-06-09", None, "official_corporate_action_in_window"),
    ("2026-06-08", None, "official_corporate_action_in_window"),
    ("2026-06-09", "2026-06-10", "official_corporate_action_in_window"),
    ("2026-06-10", "2026-06-05", "official_corporate_action_in_window"),
    ("2026-06-09", "unavailable", "official_corporate_action_in_window"),
    ("2026-06-10", "2026-06-10", "validation_price_source_unavailable"),
    (None, "2026-06-10", "validation_price_source_unavailable"),
    (None, "2026-06-04", "official_corporate_action_in_window"),
])
def test_next_open_reduction_distinguishes_post_halt_suffix_from_interior_gap(missing_stock, missing_index, expected_reason):
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    dates, evidence = reduction_window()
    resumed = dates[-1]
    dates += ["2026-06-09", "2026-06-10"]
    days = list(map(date.fromisoformat, dates))
    stock = dict(evidence.stock)
    for day in dates[-2:]:
        stock[day] = stock[resumed] | {"date": day}
    index = {day: bar(day, 1000) for day in dates}
    official = replace(evidence, stock=stock, benchmark=index, event_coverage=frozenset(dates))
    yahoo = [row for day, row in stock.items() if day != missing_stock]
    benchmark = [] if missing_index == "unavailable" else [row for day, row in index.items() if day != missing_index]
    row = _evaluate_locked_next_open(
        CANDIDATE, days, yahoo=yahoo, benchmark=benchmark, official=official,
        provider=SimpleNamespace(), as_of_date=days[-1], benchmark_symbol="TAIEX",
        calendar=SimpleNamespace(sessions=days), price_source_unavailable=missing_index == "unavailable",
    )
    assert row["skip_reason"] == expected_reason


def test_next_open_reduction_retries_when_yahoo_benchmark_suffix_is_missing():
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    candidate, stock, evidence = rights_window()
    reduction = replace(
        evidence,
        events=[{"family": "reduction", "start_date": str(TARGET), "effective_date": str(TARGET),
                 "action": {"type": "cash_reduction", "halt_start": str(SIGNAL), "effective_date": str(TARGET)}}],
        rights_terms={},
    )
    vendor = [r | {"stock_splits": 0, "corporate_actions_checked": True, "price_basis": "unadjusted_price", "dividends": 0}
              for r in stock]
    benchmark = [r | {"dividends": 0, "stock_splits": 0} for r in evidence.benchmark.values()]
    row = _evaluate_locked_next_open(
        candidate, DAYS, yahoo=vendor, benchmark=benchmark[:1], official=reduction,
        provider=SimpleNamespace(), as_of_date=TARGET, benchmark_symbol="TAIEX",
        calendar=SimpleNamespace(sessions=DAYS),
    )
    assert row["skip_reason"] == "validation_price_source_unavailable"

    # Listed TWSE mixed stock_distribution ("權息") must also retry when TAIEX suffix is missing.
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE
    mixed_event = replace(
        evidence,
        events=[{"family": "rights", "notice": "權息", "effective_date": str(TARGET), "previous_close": 100.0}],
        rights_terms={},
    )
    def capture_twse(path, params):
        detail = {"股票代號": "2890", CASH: "3 元／股", FREE: "100 股", BONUS: "0 股", ISSUE: "0 股",
                  "a. 公開承銷": "0 股", "b. 員工認購": "0 股", " c. 原股東認購": "0 股",
                  "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
        return {"stat": "ok", "fields": list(detail), "data": [list(detail.values())]}, {
            "source_url": f"https://www.twse.com.tw{path}?response=json&STK_NO=2890&T1={TARGET:%Y%m%d}",
            "captured_at": "2026-12-03T00:00:00+00:00", "snapshot_sha256": "a" * 64,
        }
    row_mixed = _evaluate_locked_next_open(
        candidate, DAYS, yahoo=vendor, benchmark=benchmark[:1], official=mixed_event,
        provider=SimpleNamespace(capture_twse_report=capture_twse), as_of_date=TARGET, benchmark_symbol="TAIEX",
        calendar=SimpleNamespace(sessions=DAYS),
    )
    assert row_mixed["skip_reason"] == "validation_price_source_unavailable"


def test_next_open_single_twse_cash_issue_on_entry_date_is_validated():
    from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices

    candidate, stock, official = rights_window()
    terms = official.rights_terms[str(TARGET)]
    rate = terms["subscription_shares_per_thousand"] / 1000
    factor = (100.0 + terms["subscription_price"] * rate) / (1 + rate) / 100.0
    vendor = [
        stock[0] | {k: stock[0][k] * factor for k in ("open", "high", "low", "close")}
        | {"stock_splits": 0, "corporate_actions_checked": True, "price_basis": "unadjusted_price", "dividends": 0},
        stock[1] | {"stock_splits": 0, "corporate_actions_checked": True, "price_basis": "unadjusted_price", "dividends": 0},
    ]
    benchmark = [r | {"dividends": 0, "stock_splits": 0} for r in official.benchmark.values()]
    accepted = accept_rights_prices(candidate, DAYS, vendor, official, basis="next_open", vendor_benchmark=benchmark)
    assert accepted is not None and accepted.reason is None
    assert accepted.stock[1]["close"] == 96.0


def companion_window(issue_count=1, *, range_distribution_notice="權息",
                     issue_sessions=(date(2026, 9, 10), date(2026, 9, 11)), issue_prices_from=None,
                     dividend=3.0, official_cash="3 元／股"):
    from urllib.parse import urlencode
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE

    d0, d1, d2 = date(2026, 9, 4), date(2026, 9, 8), date(2026, 9, 9)
    d4 = issue_sessions[-1]
    days = [d0, d1, d2, *issue_sessions]
    stock_raw = [bar(d0, 92.5), bar(d1, 91.3), bar(d2, 80.3),
                 *(bar(d, 60.1) for d in issue_sessions[:-1]), bar(d4, 59.0)]
    index_raw = [bar(d, 22000.0) | {"price_source": "twse_index_history", "official_price_report": {
        "source_url": f"{twse.TWSE}/indicesReport/MI_5MINS_HIST?response=json&date={d:%Y%m}01",
        "captured_at": "2026-12-03T00:00:00+00:00", "snapshot_sha256": "1" * 64,
    }} for d in days]
    for d, r in zip(days, stock_raw):
        r["price_source"] = "twse_stock_day"
        r["official_price_report"] = {
            "source_url": f"{twse.TWSE}/exchangeReport/STOCK_DAY?response=json&date={d:%Y%m}01&stockNo=3706",
            "captured_at": "2026-12-03T00:00:00+00:00", "snapshot_sha256": "2" * 64,
        }
    dist_factor = 1 / 1.1
    rate = 65.75641004 / 1000
    issue_factor = ((60.1 + 52.0 * rate) / (1 + rate) / 60.1) ** issue_count

    def scaled(r, f, *, split=0, div=0):
        return (r | {k: r[k] * f for k in ("open", "high", "low", "close")}
                | {"price_source": "yfinance", "price_basis": "unadjusted_price", "volume": 1000,
                   "stock_splits": split, "dividends": div, "corporate_actions_checked": True})

    yahoo = []
    for day, raw in zip(days, stock_raw):
        price_factor = dist_factor if day < d2 else 1.0
        if (issue_prices_from or d0) <= day < d4:
            price_factor *= issue_factor
        yahoo.append(scaled(raw, price_factor, split=1.1 if day == d2 else 0, div=dividend if day == d2 else 0))
    benchmark = [r | {"price_source": "yfinance", "dividends": 0, "stock_splits": 0, "volume": 1000} for r in index_raw]
    conflict_dates = {r["date"] for r, raw in zip(yahoo[1:], stock_raw[1:]) if r["close"] != raw["close"]}
    marked = [r | ({"ohlc_conflict_fields": ["close"]} if r["date"] in conflict_dates else {}) for r in yahoo]

    def capture_twse(path, params):
        if path == twse.EX_RIGHTS:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
                   "data": [["115年09月09日", "3706", "91.30", range_distribution_notice, "3706,20260909"],
                            *([[f"115年{d4:%m月%d日}", "3706", "60.10", "權", f"3706,{d4:%Y%m%d}"]] * issue_count)]}
        elif path == twse.RIGHTS_DETAIL and params["T1"] == "20260909":
            row = {"股票代號": "3706", CASH: official_cash, FREE: "100 股", BONUS: "0 股", ISSUE: "0 股",
                   "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        elif path == twse.RIGHTS_DETAIL and params["T1"] == d4.strftime("%Y%m%d"):
            row = {"股票代號": "3706", CASH: "0 元／股", FREE: "0 股", BONUS: "0 股", ISSUE: "120,000,000 股",
                   "每股認購金額": "52 元／股", "按股東持股比例每千股認購": "65.75641004 股"}
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "減資原因", "詳細資料"], "data": []}
        return raw, {"source_url": f"{twse.TWSE}{path}?{urlencode(params)}",
                     "captured_at": "2026-12-03T00:00:00+00:00", "snapshot_sha256": fingerprint(raw)}

    cand = {"candidate_id": 3464, "symbol": "3706.TW", "record_date": str(d0), "data_dates": {"ohlcv": str(d0)},
            "input_snapshot": {"ohlcv": {"close": 92.5}}}
    official = OfficialPriceEvidence(
        {r["date"]: r for r in stock_raw},
        {r["date"]: r for r in index_raw},
        [
            {"family": "rights", "notice": "權息", "effective_date": str(d2), "previous_close": 91.3},
            {"family": "rights", "notice": "權", "effective_date": str(d4), "previous_close": 60.1},
        ],
        event_coverage=frozenset(map(str, days)),
        rights_terms={
            str(d2): {"symbol": "3706.TW", "date": str(d2), "kind": "stock_distribution",
                      "cash_per_share": 3.0, "free_shares_per_thousand": 100.0},
            str(d4): {"symbol": "3706.TW", "date": str(d4), "kind": "cash_rights_issue",
                      "subscription_price": 52.0, "subscription_shares_per_thousand": 65.75641004,
                      "source": capture_twse(twse.RIGHTS_DETAIL, {"response": "json", "STK_NO": "3706",
                                                                  "T1": d4.strftime("%Y%m%d")})[1]},
        },
    )
    eval_provider = SimpleNamespace(
        fetch=lambda sym, *a, **kw: benchmark if sym == "TAIEX" else yahoo,
        capture_twse_report=capture_twse,
        official_research_history=lambda sym, **kw: index_raw if sym == "TAIEX" else stock_raw,
        diagnostics=[],
    )
    cal = SimpleNamespace(sessions=days, through=d4)
    return cand, days, yahoo, benchmark, marked, official, eval_provider, cal


def test_next_open_stock_distribution_with_companion_cash_rights_issue_settles():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, marked, official, eval_provider, cal = companion_window()
    d0, d1, d2, _, d4 = days
    reason, proof = actions.prove_window(
        "3706.TW", d0, 4, d4, yahoo_rows=yahoo, benchmark_rows=benchmark, marked_rows=marked, provider=eval_provider,
    )
    assert reason == actions.STOCK_DISTRIBUTION
    assert proof["event"]["effective_date"] == str(d2)
    assert proof["yahoo_adjusted_dates"] == [str(d1)]
    assert proof["companion_cash_issues"] == [{
        "effective_date": str(d4), "previous_close": 60.1,
        "subscription_price": 52.0, "subscription_shares_per_thousand": 65.75641004,
        "source": official.rights_terms[str(d4)]["source"],
    }]

    for late_yahoo, late_bench in ((yahoo[:-1], benchmark), (yahoo, benchmark[:-1])):
        pending = _evaluate_locked_next_open(
            cand, days, yahoo=late_yahoo, benchmark=late_bench, official=official,
            provider=eval_provider, as_of_date=d4, benchmark_symbol="TAIEX",
            calendar=cal,
        )
        assert pending["skip_reason"] == "validation_price_source_unavailable"
    settled = _evaluate_locked_next_open(
        cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
        provider=eval_provider, as_of_date=d4, benchmark_symbol="TAIEX",
        calendar=cal,
    )
    assert (settled["status"], settled["skip_reason"]) == ("skipped", actions.STOCK_DISTRIBUTION)
    assert settled["outcome"][actions.PROVENANCE_KEY]["companion_cash_issues"] == proof["companion_cash_issues"]


def november_companion_window(*, issue_prices_from=date(2026, 11, 25), dividend=2.975053, official_cash="3 元／股"):
    return companion_window(issue_sessions=(date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)),
                            issue_prices_from=issue_prices_from, dividend=dividend, official_cash=official_cash)


@pytest.mark.parametrize(("issue_prices_from", "dividend"), [
    (date(2026, 11, 25), 2.975053),
    (date(2026, 9, 4), 3.0),
])
def test_november_companion_proves_distribution_and_terminal_evidence(issue_prices_from, dividend):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches

    cand, days, yahoo, benchmark, marked, official, provider, _ = november_companion_window(
        issue_prices_from=issue_prices_from, dividend=dividend)
    reason, proof = actions.prove_window(cand["symbol"], days[0], len(days) - 1, days[-1], yahoo_rows=yahoo,
                                         benchmark_rows=benchmark, marked_rows=marked, provider=provider)
    assert reason == actions.STOCK_DISTRIBUTION
    assert proof["event"]["effective_date"] == "2026-09-09"
    assert proof["event"]["cash_per_share"] == 3.0
    assert proof["distribution_precision"]["provider_cash_per_share"] == dividend
    assert proof["yahoo_adjusted_dates"] == ["2026-09-08"]
    assert proof["companion_cash_issues"] == [{
        "effective_date": "2026-11-27", "previous_close": 60.10,
        "subscription_price": 52.0, "subscription_shares_per_thousand": 65.75641004,
        "source": official.rights_terms["2026-11-27"]["source"],
    }]
    row = {"evaluation_as_of_date": str(days[-1]), "skip_reason": reason,
           "outcome": {"return_basis": "next_open", "price_basis": "unadjusted_price",
                       "expected_target_date": str(days[-1]), actions.PROVENANCE_KEY: proof}}
    assert terminal_evidence_matches(cand, row, basis="next_open", sessions=days[1:], as_of_date=days[-1])


@pytest.mark.parametrize("official_cash", ["3 元／股", "3.0 元／股"])
@pytest.mark.parametrize("dividend", [0, 2.975050, 2.975053, 2.975054, 2.98])
def test_november_companion_scaled_dividend_rounding(dividend, official_cash):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions

    cand, days, yahoo, benchmark, marked, _, provider, _ = november_companion_window(
        dividend=dividend, official_cash=official_cash)

    def prove():
        return actions.prove_window(cand["symbol"], days[0], len(days) - 1, days[-1], yahoo_rows=yahoo,
                                    benchmark_rows=benchmark, marked_rows=marked, provider=provider)

    if dividend == 2.975053:
        reason, proof = prove()
        assert reason == actions.STOCK_DISTRIBUTION
        assert proof["distribution_precision"]["cash_per_share_tolerance"] == str(actions.MAX_CASH_ROUNDING)
        return
    with pytest.raises(ValueError, match="^official_corporate_action_provider_event_mismatch$"):
        prove()


@pytest.mark.parametrize("bad_quote", ["return_to_raw", "high_outside_tolerance"])
def test_november_companion_requires_all_four_prices_to_keep_the_factor(bad_quote):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions

    cand, days, yahoo, benchmark, marked, official, provider, _ = november_companion_window(
        issue_prices_from=date(2026, 9, 4), dividend=3.0)
    if bad_quote == "return_to_raw":
        raw = official.stock["2026-11-26"]
        yahoo[-2].update({field: raw[field] for field in ("open", "high", "low", "close")})
        marked[-2] = yahoo[-2].copy()
    else:
        yahoo[-2]["high"] += 0.00006
    with pytest.raises(ValueError, match="^official_corporate_action_unexplained_price$"):
        actions.prove_window(cand["symbol"], days[0], len(days) - 1, days[-1], yahoo_rows=yahoo,
                             benchmark_rows=benchmark, marked_rows=marked, provider=provider)


def test_two_companions_scale_cash_together_and_start_price_adjustments_independently():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    # Nov 26 contributes 0.95 and Nov 27 contributes 0.9916844556 to the September dividend.
    cand, days, yahoo, benchmark, marked, _, provider, _ = november_companion_window(
        issue_prices_from=date(2026, 9, 8), dividend=2.826301)
    capture = provider.capture_twse_report

    def capture_both_issues(path, params):
        if path == twse.RIGHTS_DETAIL and params["T1"] == "20261126":
            raw, source = capture(path, params | {"T1": "20261127"})
            raw["data"][0][raw["fields"].index("每股認購金額")] = "54.09 元／股"
            raw["data"][0][raw["fields"].index("按股東持股比例每千股認購")] = "1000 股"
            source["source_url"] = source["source_url"].replace("T1=20261127", "T1=20261126")
        else:
            raw, source = capture(path, params)
            if path != twse.EX_RIGHTS:
                return raw, source
            raw["data"].insert(-1, ["115年11月26日", "3706", "60.10", "權", "3706,20261126"])
        return raw, source | {"snapshot_sha256": fingerprint(raw)}

    provider.capture_twse_report = capture_both_issues
    # The Nov 27 factor starts first. Both apply on Nov 25, then only the Nov 27 factor remains.
    for field in ("open", "high", "low", "close"):
        yahoo[-3][field] *= 0.95
    marked[-3] = yahoo[-3] | {"ohlc_conflict_fields": ["close"]}
    reason, proof = actions.prove_window(cand["symbol"], days[0], len(days) - 1, days[-1], yahoo_rows=yahoo,
                                         benchmark_rows=benchmark, marked_rows=marked, provider=provider)
    assert reason == actions.STOCK_DISTRIBUTION
    assert [issue["effective_date"] for issue in proof["companion_cash_issues"]] == ["2026-11-26", "2026-11-27"]
    assert proof["distribution_precision"]["provider_cash_per_share"] == 2.826301


@pytest.mark.parametrize(("range_notice", "expected"), [
    ("權", "official_corporate_action_in_window"),
    ("權息", "stock_distribution_in_window"),
])
def test_next_open_compares_range_notice_with_cash_in_detail(range_notice, expected):
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, _, official, provider, cal = companion_window(range_distribution_notice=range_notice)
    row = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                     provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)
    assert row["skip_reason"] == expected


@pytest.mark.parametrize(("notice", "cash"), [("除權", "3"), ("除權息", "0")])
def test_tpex_distribution_rejects_inconsistent_cash(notice, cash, monkeypatch):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions

    row = {"權/息": notice, "現金股利": cash, "每仟股無償配股": "100", "除權息前收盤價": "90",
           "現金增資股數": "0", "現金增資認購價": "0", "按持股比例仟股認購": "0"}
    monkeypatch.setattr(actions, "_tpex_events", lambda capture, path, *args: (
        [(TARGET, row)] if path == actions.TPEX_DISTRIBUTIONS else [], {}))
    assert actions._tpex_action("6548.TWO", DAYS, None) == (None, [])


@pytest.mark.parametrize("dividend_day", ["2026-09-10", "2026-09-11"])
def test_next_open_refuses_additional_monthly_dividend(dividend_day):
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, _, official, provider, cal = companion_window()
    official.events.append({"family": "rights", "effective_date": dividend_day, "notice": "息", "cash_dividend": 2.0})
    row = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                     provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)
    assert row["skip_reason"] == "official_corporate_action_in_window"


@pytest.mark.parametrize(("companion", "expected"), [
    ("face_value", "official_corporate_action_in_window"),
    ("reduction", "official_corporate_action_in_window"),
    (None, "validation_price_source_unavailable"),
    ("stock_distribution", "validation_price_source_unavailable"),
])
def test_signal_waits_for_missing_terms_only_in_supported_window(companion, expected):
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    cand, days, yahoo, _, _, official, _, cal = companion_window()
    distribution, issue = official.events
    terms = dict(official.rights_terms)
    del terms[issue["effective_date"]]
    if companion == "stock_distribution":
        events = [distribution, issue]
    elif companion is None:
        events = [issue]
    else:
        events = [{"family": companion, "effective_date": distribution["effective_date"]}, issue]
    evidence = replace(official, events=events, rights_terms=terms,
                       unavailable_terms=frozenset({issue["effective_date"]}))
    row, = _collect_locked_signal_prices(
        [cand], None, calendar=cal, request=SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence, fetch_prices=lambda *args, **kwargs: {cand["symbol"]: yahoo},
    )
    assert row["skip_reason"] == expected


@pytest.mark.parametrize("difference", [
    "missing_from_range", "missing_from_month", "date", "symbol", "previous_close", "subscription_price",
    "subscription_shares_per_thousand", "source_url", "snapshot_sha256", "detail_changed_during_recollection",
])
def test_next_open_refuses_companion_disagreement(difference, monkeypatch):
    from ai_stock_sentinel.daily_radar import next_open_official_repair as repair
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, _, official, provider, cal = companion_window(
        issue_count=0 if difference == "missing_from_range" else 1)
    terms = official.rights_terms[str(days[-1])]
    if difference == "missing_from_month":
        official.events.pop()
    elif difference == "date":
        terms["date"] = str(days[-2])
    elif difference == "symbol":
        terms["symbol"] = "2330.TW"
    elif difference == "previous_close":
        official.events[-1]["previous_close"] += 1
    elif difference == "source_url":
        terms["source"]["source_url"] += "&extra=1"
    elif difference == "snapshot_sha256":
        terms["source"]["snapshot_sha256"] = "a" * 64
    elif difference == "detail_changed_during_recollection":
        from ai_stock_sentinel.calibration import twse_rights_recovery as twse
        from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

        collect, capture = repair.collect_window, provider.capture_twse_report

        def changed_detail(path, params):
            raw, src = capture(path, params)
            if path == twse.RIGHTS_DETAIL and params["T1"] == "20260911":
                raw = raw | {"title": "updated detail"}
                src = src | {"snapshot_sha256": fingerprint(raw)}
            return raw, src

        def recollect(*args, **kwargs):
            provider.capture_twse_report = changed_detail
            return collect(*args, **kwargs)

        monkeypatch.setattr(repair, "collect_window", recollect)
    elif difference != "missing_from_range":
        terms[difference] += 1
    result = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                        provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)
    assert result["skip_reason"] == "official_corporate_action_in_window"


@pytest.mark.parametrize("entry", ["prove_window", "evaluate_locked_next_open"])
def test_duplicate_companion_never_explains_double_adjustment(entry):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, marked, official, provider, cal = companion_window(issue_count=2)
    if entry == "prove_window":
        assert actions.prove_window(cand["symbol"], days[0], 4, days[-1], yahoo_rows=yahoo,
                                    benchmark_rows=benchmark, marked_rows=marked, provider=provider) is None
    else:
        row = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                         provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)
        assert row["skip_reason"] == "official_corporate_action_in_window"


def test_replay_rejects_duplicate_companion_even_with_double_adjusted_prices():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.daily_radar import next_open_official_repair as repair
    from ai_stock_sentinel.daily_radar.next_open_history_repair import _Tape

    cand, days, yahoo, benchmark, marked, _, provider, cal = companion_window()
    tape = _Tape(provider)
    tape.fetched = {cand["symbol"]: yahoo, "TAIEX": benchmark}
    tape.repaired = {cand["symbol"]: marked, "TAIEX": benchmark}
    after = repair.collect_window(cand, {"window_days": 4, "outcome": {}},
                                  {"outcome": {actions.PROVENANCE_KEY: {}}}, calendar=cal, provider=tape)
    repair.verify_evidence(cand, after, calendar=cal, prior={})
    _, _, double_yahoo, _, double_marked, _, duplicate_provider, _ = companion_window(issue_count=2)
    frozen = after["outcome"][repair.KEY]["event_replay"]
    frozen.update(yahoo=double_yahoo, marked=double_marked)
    proof = after["outcome"][actions.PROVENANCE_KEY]
    # Keep the duplicated terms, raw listing, calls, receipts and prices mutually consistent.
    issues = proof["companion_cash_issues"]
    issues.append(deepcopy(issues[0]))
    for i, call in enumerate(frozen["calls"]):
        request = call["request"]
        if request["method"] != "capture_twse_report":
            continue
        path, params = request["args"]
        if path == twse.EX_RIGHTS:
            raw, src = duplicate_provider.capture_twse_report(path, params)
            call["value"] = [raw, src]
            proof["sources"][0] = src
        elif path == twse.RIGHTS_DETAIL and params["T1"] == "20260911":
            frozen["calls"].insert(i + 1, deepcopy(call))
            src = call["value"][1]
            proof["sources"].insert(proof["sources"].index(src), src)
            break
    with pytest.raises(ValueError, match="^next_open_official_event_replay_mismatch$"):
        repair.verify_evidence(cand, after, calendar=cal, prior={})


def test_terminal_requires_complete_and_distinct_companion_receipts():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches

    cand, days, yahoo, benchmark, marked, _, provider, _ = companion_window()
    reason, proof = actions.prove_window(cand["symbol"], days[0], 4, days[-1], yahoo_rows=yahoo,
                                         benchmark_rows=benchmark, marked_rows=marked, provider=provider)
    issue, = proof["companion_cash_issues"]

    def matches(issues):
        row = {"evaluation_as_of_date": str(days[-1]), "skip_reason": reason,
               "outcome": {"return_basis": "next_open", "price_basis": "unadjusted_price",
                           "expected_target_date": str(days[-1]),
                           actions.PROVENANCE_KEY: proof | {"companion_cash_issues": issues}}}
        return terminal_evidence_matches(cand, row, basis="next_open", sessions=days[1:], as_of_date=days[-1])

    assert matches([issue])
    for invalid in ([], None, [issue, issue], [issue | {"effective_date": proof["event"]["effective_date"]}],
                    [issue | {"effective_date": str(days[0])}], [issue | {"previous_close": 0}],
                    [issue | {"subscription_price": -1}], [issue | {"subscription_shares_per_thousand": None}],
                    [issue | {"source": {}}], [issue | {"source": issue["source"] | {"snapshot_sha256": "a" * 64}}]):
        assert not matches(invalid), invalid


@pytest.mark.parametrize("difference", ["cash_issue", "notice", "previous_close", "symbol", "date",
                                        "missing_terms", "free_shares_per_thousand", "cash_per_share"])
def test_next_open_refuses_conflicting_main_distribution(difference):
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, _, official, provider, cal = companion_window()
    notice = official.events[0]
    terms = official.rights_terms[notice["effective_date"]]
    if difference == "cash_issue":
        notice["notice"] = "權"
        terms.update(kind="cash_rights_issue")
    elif difference == "notice":
        notice["notice"] = "息"
    elif difference == "previous_close":
        notice["previous_close"] += 1
    elif difference in {"symbol", "date"}:
        del terms[difference]
    elif difference == "missing_terms":
        # Keep the key so a missing monthly detail cannot be replaced by the range provider.
        terms.clear()
    else:
        terms[difference] += 1
    row = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                     provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)
    assert row["skip_reason"] == "official_corporate_action_in_window"


@pytest.mark.parametrize("outage", ["vendor_benchmark", "official_stock", "unavailable_rights_terms"])
def test_next_open_unsupported_action_does_not_wait_for_prices(outage):
    from dataclasses import replace
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    dates, evidence = reduction_window()
    days = list(map(date.fromisoformat, dates))
    face_value = {"family": "face_value", "effective_date": dates[1]}
    yahoo = list(evidence.stock.values())
    benchmark = list(evidence.benchmark.values())
    if outage == "vendor_benchmark":
        official = replace(evidence, events=[face_value])
        benchmark = []
    elif outage == "official_stock":
        official = replace(evidence, events=[*evidence.events, face_value], stock={}, unavailable_dates=frozenset(dates))
    else:
        rights = {"family": "rights", "notice": "權", "effective_date": dates[2]}
        official = replace(evidence, events=[rights, face_value], unavailable_terms=frozenset({dates[2]}))
    row = _evaluate_locked_next_open(CANDIDATE, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                     provider=SimpleNamespace(), as_of_date=days[-1], benchmark_symbol="TAIEX",
                                     calendar=SimpleNamespace(sessions=days), price_source_unavailable=not benchmark)
    assert row["skip_reason"] == "official_corporate_action_in_window"


def test_terminal_rejects_main_receipt_for_companion_issue():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.daily_radar.readiness import classify_window
    from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open

    cand, days, yahoo, benchmark, _, official, provider, cal = companion_window()
    row = _evaluate_locked_next_open(cand, days, yahoo=yahoo, benchmark=benchmark, official=official,
                                     provider=provider, as_of_date=days[-1], benchmark_symbol="TAIEX", calendar=cal)

    def classify():
        return classify_window(cand, row, basis="next_open", window=4, as_of_date=days[-1], calendar=cal)[:2]

    assert classify() == ("terminal", actions.STOCK_DISTRIBUTION)
    proof = row["outcome"][actions.PROVENANCE_KEY]
    proof["companion_cash_issues"][0]["source"] = next(s for s in proof["sources"] if "T1=20260909" in s["source_url"])
    assert classify() == ("retryable", "terminal_evidence_unverified")
