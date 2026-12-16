"""Forward windows starting immediately before an exchange action."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
from ai_stock_sentinel.daily_radar import dividend_anchor, signal_action_evidence as signal
from ai_stock_sentinel.daily_radar.next_open_action_scope import _events
from ai_stock_sentinel.daily_radar.price_acceptance import (
    OfficialPriceCollector, OfficialPriceEvidence, PRICE_EVIDENCE, accept_next_open_prices, verify_price_lock,
)
from ai_stock_sentinel.daily_radar.research_validation import _evaluate_locked_next_open
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from test_radar_exchange_action_windows import november_companion_window
from test_radar_price_acceptance import bar
from test_signal_mixed_distribution import receipt, signal_companion_window


def test_entry_distribution_is_in_the_lock_but_outside_the_next_open_return():
    days = [date(2026, 9, d) for d in (8, 9, 10)]
    dates = list(map(str, days))
    stock = [bar(days[0], 135), bar(days[1], 126) | {"open": 134, "high": 135}, bar(days[2], 126)]
    event = {"family": "rights", "notice": "除權息", "effective_date": dates[1], "previous_close": 135,
             "action": {"type": "stock_distribution", "cash_per_share": .50001709, "share_ratio": 1.05000171092}}
    evidence = OfficialPriceEvidence(dict(zip(dates, stock)), dict(zip(dates, stock)), [event],
                                     event_coverage=frozenset(dates))
    yahoo = [bar(days[0], 128.5712128), stock[1] | {"stock_splits": 1.0500017, "dividends": .500017}, stock[2]]
    candidate = {"symbol": "1815.TWO", "record_date": dates[0], "data_dates": {"ohlcv": dates[0]},
                 "validation_projection": {"close": 135, "support_level": 130}}
    row = _evaluate_locked_next_open(candidate, days, yahoo=yahoo, benchmark=stock, official=evidence,
        provider=SimpleNamespace(), calendar=SimpleNamespace(sessions=days), as_of_date=days[-1], benchmark_symbol="TAIEX")
    assert row["status"] == "validated"
    assert row["outcome"]["entry_price"] == 134
    assert row["outcome"]["cash_dividends_excluded"] == 0
    assert row["outcome"]["total_return_pct"] == row["outcome"]["forward_return_pct"]
    assert row["outcome"]["stop_loss_simulation"] == {"status": "stop_basis_mismatch"}
    assert all("stop_non_cash_action" not in bar for bar in row["outcome"][PRICE_EVIDENCE]["stock"])
    assert row["outcome"][PRICE_EVIDENCE]["events"] == [event]
    verify_price_lock(row, symbol=candidate["symbol"], basis="next_open")
    assert accept_next_open_prices(candidate, days, yahoo, replace(evidence, event_coverage={dates[2]})).reason
    for family in ("face_value", "reduction"):
        halt = {"family": family, "start_date": dates[1], "effective_date": "2026-09-11"}
        assert accept_next_open_prices(candidate, days, yahoo, replace(evidence, events=[halt])).reason
    assert accept_next_open_prices(candidate, days, [yahoo[0] | {"high": 150}, *yahoo[1:]], evidence).reason


@pytest.mark.parametrize("raw_prices", [False, True])
def test_entry_distribution_and_november_issue_replay_as_one_held_issue(raw_prices):
    candidate, days, yahoo, benchmark, _, evidence, provider, _ = november_companion_window()
    days, yahoo, benchmark = days[1:], yahoo[1:], benchmark[1:]
    candidate.update(record_date=str(days[0]), data_dates={"ohlcv": str(days[0])})
    provider.official_research_history = lambda symbol, *, start_date, end_date: [
        r for d, r in (evidence.benchmark if symbol == "TAIEX" else evidence.stock).items()
        if str(start_date) <= d <= str(end_date)]
    if raw_prices:
        for r in yahoo[1:]:
            r.update({k: evidence.stock[r["date"]][k] for k in twse.OHLC})
    def evaluate():
        return _evaluate_locked_next_open(candidate, days, yahoo=yahoo, benchmark=benchmark, official=evidence,
            provider=provider, calendar=SimpleNamespace(sessions=days, through=days[-1]),
            as_of_date=days[-1], benchmark_symbol="TAIEX")
    row = evaluate()
    assert row["status"] == "validated"
    assert row["outcome"]["cash_dividends_excluded"] == 0
    assert row["outcome"][twse.PROVENANCE_KEY]["event"]["ex_date"] == "2026-11-27"
    assert len(row["outcome"][PRICE_EVIDENCE]["events"]) == 2
    assert row["outcome"]["stop_loss_simulation"] == {"status": "stop_basis_mismatch"}
    verify_price_lock(row, symbol=candidate["symbol"], basis="next_open")
    tampered = deepcopy(row)
    lock = tampered["outcome"][PRICE_EVIDENCE]
    lock["events"][0]["notice"] = "權"
    lock["sha256"] = fingerprint({k: v for k, v in lock.items() if k != "sha256"})
    with pytest.raises(ValueError, match="invalid_validation_price_lock"):
        verify_price_lock(tampered, symbol=candidate["symbol"], basis="next_open")
    yahoo[-2]["high"] += .02
    assert evaluate()["status"] != "validated"


def test_empty_october_stub_requires_an_exact_query_and_status():
    start, end = date(2026, 10, 30), date(2026, 10, 31)
    empty = {"stat": "很抱歉，沒有符合條件的資料!"}
    def capture(path, params):
        raw = empty if path == twse.EX_RIGHTS else {
            "stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
            "fields": ["股票代號", "恢復買賣日期"], "data": []}
        return raw, receipt(path, params, raw)
    assert _events("1808.TW", start, end, SimpleNamespace(capture_twse_report=capture)) == []
    params = {"response": "json", "startDate": "20261030", "endDate": "20261031"}
    src = receipt(twse.EX_RIGHTS, params | {"startDate": "20261001"}, empty)
    with pytest.raises(ValueError):
        twse.dated_market_rows(empty, params, "資料日期", [], path=twse.EX_RIGHTS,
                               source=src | {"requested_subrange": params}, allow_empty_status=True)
    empty["stat"] += " "
    with pytest.raises(ValueError):
        _events("1808.TW", start, end, SimpleNamespace(capture_twse_report=capture))


def test_reduction_refunds_both_cash_components_to_original_shares():
    row = {"股票代號：": "2323", "停止買賣日期：": "115/10/01", "每壹仟股換發新股票：": "900.00000000 股",
           "每股退還股款：": "1.000000 元/股", "原股每股配發現金股利：": "0.200000 元/股",
           "減資並(有償)現金增資：": "0 股", "每股認購金額：": "0 元/股", "按股東持股比例每千股認購：": "0 股"}
    def parse():
        raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        return actions._twse_reduction("2323", date(2026, 10, 12), {
            "減資原因": "退還股款", "詳細資料": "2323,20260930", "停止買賣前收盤價格": "11.00"},
            lambda path, params: (raw, receipt(path, params, raw)))[0]
    action = parse()
    assert (action.cash_per_share, action.share_ratio, action.previous_close) == (1.2, .9, 11)
    # Reparse the same detail during the signal-close terminal replay and
    # verify the independent Yahoo marker against the combined cash amount.
    days = [date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 12)]
    def capture(path, params):
        if path == actions.TWSE_REDUCTION_DETAIL:
            raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        else:
            fields = ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "減資原因", "詳細資料"]
            data = []
            if path == twse.EX_RIGHTS:
                raw = {"stat": "很抱歉，沒有符合條件的資料!"}
                return raw, receipt(path, params, raw)
            if path == twse.REDUCTION and params["endDate"] == "20261012":
                data.append(["115/10/12", "2323", "11.00", "退還股款", "2323,20260930"])
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": fields, "data": data}
        return raw, receipt(path, params, raw)

    def history(symbol, *, start_date, end_date, max_rows=None):
        index = symbol == "TAIEX"
        dataset = "twse_index_history" if index else "twse_stock_day"
        result = []
        for day in days:
            if not start_date <= day <= end_date or day == days[1] and not index:
                continue
            path = "/indicesReport/MI_5MINS_HIST" if index else "/exchangeReport/STOCK_DAY"
            params = {"response": "json", "date": day.strftime("%Y%m01")}
            if not index:
                params["stockNo"] = "2323"
            close = 1000 if index else 11 if day == days[0] else 10.88
            result.append(bar(day, close, dataset) | {"official_price_report": receipt(path, params, close)})
        return result[:max_rows]

    provider = SimpleNamespace(official_research_history=history, capture_twse_report=capture)
    candidate = {"symbol": "2323.TW", "record_date": str(days[0]), "input_snapshot": {"ohlcv": {"close": 11}}}
    source = OfficialPriceCollector(provider).collect("2323.TW", days[0], days[-1])
    reason, proof = signal.classify_action(candidate, days, source)
    assert reason == actions.CASH_REDUCTION_HALT
    assert proof["action"]["cash_per_share"] == 1.2
    assert signal.matches(proof, reason, "2323.TW", list(map(str, days)), published_close=11)
    changed = deepcopy(proof)
    changed["action"]["cash_per_share"] = 1
    changed["sha256"] = fingerprint({k: v for k, v in changed.items() if k != "sha256"})
    assert not signal.matches(changed, reason, "2323.TW", list(map(str, days)), published_close=11)
    yahoo = [bar(days[0], 11 / .9, "yfinance"), bar(days[-1], 10.88, "yfinance")]
    yahoo = [r | {"stock_splits": 0, "dividends": 0} for r in yahoo]
    yahoo[1].update(stock_splits=.9, dividends=1.2)
    benchmark = [r | {"stock_splits": 0, "dividends": 0} for r in source.benchmark.values()]
    def next_open():
        return actions.prove_window("2323.TW", days[0], 2, days[-1], yahoo_rows=yahoo,
                                    benchmark_rows=benchmark, marked_rows=[], provider=provider)
    assert next_open()[1]["event"]["cash_per_share"] == 1.2
    yahoo[1]["dividends"] = 1
    with pytest.raises(ValueError, match="provider_event_mismatch"):
        next_open()
    row["原股每股配發現金股利："] = "-0.20 元/股"
    with pytest.raises(ValueError):
        parse()
    row["原股每股配發現金股利："] = "0.2 元/股"
    row["減資並(有償)現金增資："] = "100 股"
    assert parse() is None


def anchored_signal(symbol, days, evidence, scale, *, valid=True):
    signal_day = days[0]
    raw = evidence.stock[str(signal_day)]
    previous_days = [signal_day - timedelta(days=n) for n in reversed(range(35))]
    dates = [str(d) for d in previous_days if d.weekday() < 5][-21:]
    stock = [raw | {"date": d} for d in dates]
    index = [evidence.benchmark[str(signal_day)] | {"date": d} for d in dates]
    ohlcv = {k: raw[k] * scale for k in twse.OHLC}
    levels = {"support_level": ohlcv["low"], "resistance_level": ohlcv["high"], "ma20": ohlcv["close"]}
    quality = {"ohlcv_aligned": True, "price_level_completed_bars_only": True, "price_level_basis": "ohlc_high_low",
               "data_date": dates[-1], "price_level_data_date": dates[-2]}
    record = {"symbol": symbol, "record_date": dates[-1], "ohlcv": ohlcv.copy(), "indicators": levels.copy(),
              "price_history": [{"date": d, "close": ohlcv["close"]} for d in dates],
              "technical_profile": {"data_quality": quality}}
    snapshot = {"replay_input": {"record": record}, "ohlcv": ohlcv, "indicators": levels}
    candidate = {"candidate_id": 1, "symbol": symbol, "record_date": dates[-1], "data_dates": {"ohlcv": dates[-1]},
                 "input_snapshot": snapshot}
    provider = SimpleNamespace(official_research_history=lambda ticker, **kw: index if ticker == "TAIEX" else stock)
    collector = OfficialPriceCollector(provider)
    def evaluate():
        row, = _collect_locked_signal_prices([candidate], None, calendar=SimpleNamespace(sessions=days, through=days[-1]),
            request=SimpleNamespace(windows=[len(days)-1], benchmark_symbol="TAIEX"),
            collect_official=lambda *args: evidence, fetch_prices=lambda *args, **kwargs: {},
            recover_basis=collector.recover_signal_basis)
        return row
    row = evaluate()
    if not valid:
        assert row["skip_reason"] == "signal_price_anchor_mismatch"
        return
    assert row["skip_reason"] == "stock_distribution_in_window"
    proof = row["outcome"][signal.KEY]
    assert proof["basis_evidence"]["kind"] == "verified_ex_distribution_anchor"
    assert proof["basis_evidence"]["scale"] == pytest.approx(scale)
    assert signal.matches(proof, row["skip_reason"], symbol, list(map(str, days)), published_close=ohlcv["close"])
    changed = deepcopy(proof)
    changed["basis_evidence"]["scale"] += .00001
    changed["sha256"] = fingerprint({k: v for k, v in changed.items() if k != "sha256"})
    assert not signal.matches(changed, row["skip_reason"], symbol, list(map(str, days)), published_close=ohlcv["close"])
    db = Mock()
    db.scalar.return_value = snapshot
    dividend_anchor.check_published_inputs(db, 1, row)
    record["price_history"][4]["close"] += .001
    with pytest.raises(ValueError, match="signal_price_anchor_inputs_changed"):
        dividend_anchor.check_published_inputs(db, 1, row)
    assert evaluate()["skip_reason"] == "signal_price_anchor_mismatch"
    return row


def test_tpex_distribution_anchor_reopens_and_replays_same_window():
    from ai_stock_sentinel.daily_radar.rights_price_replay import _review_rules_replay_due
    from test_signal_mixed_distribution import DAYS, rehash_action_report, tpex_mixed_distribution

    symbol = "1815.TWO"
    dates = list(map(str, DAYS))
    evidence = tpex_mixed_distribution()
    terms = evidence.rights_terms[dates[1]]
    scale = (1 - terms["cash_per_share"] / 135) / (1 + terms["free_shares_per_thousand"] / 1000)
    window = SimpleNamespace(lane="signal_close", reason="signal_price_anchor_mismatch")
    scope = {"symbol": symbol, "signal_date": dates[0], "expected_target_date": dates[-1]}
    result = {"after": [{"skip_reason": window.reason}]}
    assert _review_rules_replay_due(None, window, scope, result, reviewed_v2=True, reviewed_v3=False)

    row = anchored_signal(symbol, DAYS, evidence, scale)
    # This terminal skip carries action evidence instead of a validated return.
    assert PRICE_EVIDENCE not in row["outcome"]
    verify_price_lock(row, symbol=symbol, basis="signal_close")
    proof = row["outcome"][signal.KEY]
    assert (row["status"], row["skip_reason"]) == ("skipped", "stock_distribution_in_window")
    assert not signal.matches(proof, row["skip_reason"], symbol, dates, published_close=135)
    forged = deepcopy(proof)
    url = terms["source"]["source_url"]
    forged["action_reports"][url]["tables"][0]["data"][0][1] = "9999"
    rehash_action_report(forged, url)
    assert not signal.matches(forged, row["skip_reason"], symbol, dates, published_close=135 * scale)
    wrong_source = {d: r | {"price_source": "twse_stock_day"} for d, r in evidence.stock.items()}
    anchored_signal(symbol, DAYS, replace(evidence, stock=wrong_source), scale, valid=False)


@pytest.mark.parametrize("scale", [80 / 91.3, (91.3 - 3) / (91.3 * 1.1)])
def test_mixed_anchor_and_companion_issue(scale):
    days, evidence, _ = signal_companion_window(previous_close="60.10", later=date(2026, 11, 27))
    anchored_signal("3706.TW", days, evidence, scale)


def test_fractional_share_rounding_explains_the_9933_signal_anchor():
    from test_signal_mixed_distribution import capture_custom

    days = [date(2026, 9, 7), date(2026, 9, 8)]
    evidence = capture_custom("9933", 40.3, "0.763056 元／股", "19.1 股", "38.79", "1.503161", days=days)
    anchored_signal("9933.TW", days, evidence, (40.3 / 1.019076 - .763056) / 40.3)
    anchored_signal("9933.TW", days, evidence, (40.3 / 1.0189 - .763056) / 40.3, valid=False)
    anchored_signal("9933.TW", days, replace(evidence, events=evidence.events * 2),
                    (40.3 / 1.019076 - .763056) / 40.3, valid=False)
