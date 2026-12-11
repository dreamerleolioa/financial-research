from datetime import date
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from ai_stock_sentinel.daily_radar import price_acceptance as prices
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint


def window(symbol, days, closes, scales, events):
    stock = {}
    vendor = []
    for day, close, scale in zip(days, closes, scales, strict=True):
        row = {"date": str(day), "open": close - 1, "high": close + 2, "low": close - 3,
               "close": close, "price_source": "official"}
        stock[str(day)] = row
        vendor.append(row | {k: row[k] * scale for k in prices.OHLC_PRICE_FIELDS}
                      | {"price_source": "yfinance", "source_capture": {"snapshot_sha256": "a" * 64}})
    candidate = {"symbol": symbol, "record_date": str(days[0]), "input_snapshot": {"ohlcv": {"close": closes[0]}}}
    evidence = prices.OfficialPriceEvidence(stock, stock.copy(), events, event_coverage=frozenset(stock))
    return candidate, vendor, evidence


def check_lock(result, candidate, days):
    row = result.with_proof({"status": "validated", "signal_date": str(days[0]), "target_date": str(days[-1]),
                             "window_days": len(days) - 1, "outcome": {}})
    prices.verify_price_lock(row, symbol=candidate["symbol"], basis="signal_close")
    result.proof["basis_evidence"]["tampered"] = True
    with pytest.raises(ValueError, match="invalid_validation_price_lock"):
        prices.verify_price_lock(row, symbol=candidate["symbol"], basis="signal_close")


@pytest.mark.parametrize("case", ["rounded", "anchor", "no_previous", "wrong_amount", "non_event_jump",
                                  "wrong_previous", "mixed", "no_coverage", "calendar_gap", "wrong_direction"])
def test_3680_rounded_dividend_requires_official_pure_event_and_stable_segments(case):
    from dataclasses import replace

    days = [date(2026, 11, day) for day in (9, 11, 12, 13)]
    cash = 9.9147456
    declared = {"wrong_amount": 11, "wrong_direction": -10}.get(case, 10)
    scale = (435.5 - declared) / 435.5
    scales = [scale, scale, 1, 1.00003 if case == "non_event_jump" else 1]
    event = {"effective_date": str(days[2]), "family": "rights", "notice": "除息", "cash_dividend": cash}
    if case != "no_previous":
        event["previous_close"] = 435 if case == "wrong_previous" else 435.5
    if case == "mixed":
        event["notice"] = "除權息"
    candidate, vendor, official = window("3680.TWO", days, [440, 435.5, 427, 431], scales, [event])
    if case == "no_coverage":
        official = replace(official, event_coverage=None)
    if case == "calendar_gap":
        official.stock["2026-11-10"] = official.stock[str(days[0])] | {"date": "2026-11-10"}
    if case == "anchor":
        anchor = {"kind": "verified_ex_dividend_anchor", "scale": .9, "candidate_history_sha256": "b" * 64}
        candidate["input_snapshot"]["ohlcv"]["close"] *= .9
        result = prices._signal_close_prices(candidate, days, vendor, official, anchor_evidence=anchor)
    else:
        result = prices.accept_signal_close_prices(candidate, days, vendor, official)
    if case not in {"rounded", "anchor", "no_previous"}:
        assert result.reason == "adjustment_factor_unverified"
        return
    expected = 435.5 / (435.5 - cash)
    assert result.reason is None
    assert result.proof["factors"] == pytest.approx([1, 1, expected, expected], rel=1e-12)
    assert result.stock[-1]["close"] == pytest.approx(431 * expected * (.9 if case == "anchor" else 1))
    evidence = result.proof["basis_evidence"]
    if case == "anchor":
        assert evidence.items() >= anchor.items()
    difference, = evidence["dividend_rounding"]
    assert difference["date"] == "2026-11-12"
    assert difference["official_dividend"] == cash
    assert difference["implied_dividend"] == pytest.approx(10)
    check_lock(result, candidate, days)


@pytest.mark.parametrize("previous,cash,implied", [
    pytest.param(10, .10, .24, id="low-price-counterexample"),
    pytest.param(100, 10, 10.10, id="no-matching-declared-precision"),
    pytest.param(100, .145, .14, id="dividend-error-over-two-percent"),
    pytest.param(10, 7.05, 7.0, id="factor-error-over-point-two-percent"),
])
def test_unexplained_dividend_difference_is_rejected(previous, cash, implied):
    days = [date(2026, 11, day) for day in (11, 12)]
    event = {"family": "rights", "notice": "除息", "effective_date": str(days[1]),
             "cash_dividend": cash, "previous_close": previous}
    candidate, vendor, official = window("3680.TWO", days, [previous, previous],
                                         [(previous - implied) / previous, 1], [event])
    assert prices.accept_signal_close_prices(candidate, days, vendor, official).reason == "adjustment_factor_unverified"


def test_raw_quote_tolerance_cannot_hide_a_non_dividend_day_factor_change():
    days = [date(2026, 11, day) for day in (11, 12, 13)]
    event = {"family": "rights", "notice": "除息", "effective_date": str(days[1]),
             "cash_dividend": 1, "previous_close": 10}
    candidate, vendor, official = window("3680.TWO", days, [10, 9, 9], [1, 1, 1.0002], [event])
    assert all(prices.quotes_match(row, raw) for row, raw in zip(vendor, official.stock.values(), strict=True))
    assert prices.accept_signal_close_prices(candidate, days, vendor, official).reason == "adjustment_factor_unverified"


def exchange_provider(symbol, case):
    def capture(path, params):
        endpoint = path.rsplit("/", 1)[-1]
        if endpoint != "TWT49UDetail":
            assert params["startDate"].replace("/", "") == "20261201"
            assert params["endDate"].replace("/", "") == "20261214"
        if case == "unavailable":
            raise OSError("report unavailable")
        if endpoint == "TWT49UDetail":
            assert params["STK_NO"] == "2345" and params["T1"] == "20261204"
            fields = ["股票代號", "(每股配發現金股利)除息", "A. 按普通股股東持股比例每千股無償配股",
                      "B. 員工紅利轉增資", "C. (有償) 現金增資", "每股認購金額", "按股東持股比例每千股認購"]
            rows = [["2345", "0 元／股", "1 股" if case == "free_shares" else "0 股", "0 股",
                     "10,000,000 股", "1,217 元／股", "13.36617498 股"]]
        elif endpoint == "TWT49U":
            fields = ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"]
            rows = [["115/12/04", "2345", "1,720", "權", "2345,20261204"]]
        elif endpoint in {"TWTAUU", "TWTB8U"}:
            fields = ["恢復買賣日期", "股票代號"]
            rows = [["115/12/02", "2345"]] if case == "intervening" and endpoint == "TWTB8U" else []
        elif endpoint == "exDailyQ":
            fields = ["除權息日期", "代號", "除權息前收盤價", "權/息", "現金股利", "每仟股無償配股",
                      "現金增資股數", "現金增資認購價", "按持股比例仟股認購"]
            rows = [["115/12/04", "2345", "1,720", "除權", "0", "0", "10000000", "1217", "13.36617498"]]
        else:
            assert endpoint == "revivt"
            fields = ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資原因", "詳細資料"]
            rows = []
        if symbol.endswith(".TW"):
            payload = {"stat": "OK", "fields": fields, "data": rows,
                       "strDate": params.get("startDate"), "endDate": params.get("endDate")}
            host = "https://www.twse.com.tw"
        else:
            payload = {"stat": "ok", "date": "20261201~20261214",
                       "tables": [{"fields": fields, "data": rows, "totalCount": len(rows)}]}
            host = "https://www.tpex.org.tw"
        receipt = {"source_url": host + path + "?" + urlencode(params), "snapshot_sha256": fingerprint(payload),
                   "captured_at": "2026-12-11T01:00:00Z"}
        if case == "wrong_detail_date" and endpoint == "TWT49UDetail":
            receipt["source_url"] = receipt["source_url"].replace("20261204", "20261203")
        if case == "bad_checksum" and endpoint == "TWT49U":
            receipt["snapshot_sha256"] = "b" * 64
        return payload, receipt

    name = "capture_twse_report" if symbol.endswith(".TW") else "capture_tpex_report"
    return SimpleNamespace(**{name: capture})


@pytest.mark.parametrize("symbol,case", [
    ("2345.TW", case) for case in ("matched", "intervening", "wrong_factor", "broken_suffix", "free_shares",
                                   "empty_mops", "wrong_mops_factor", "mops_timeout", "mops_bad_report",
                                   "mops_timeout_exchange_mismatch", "unavailable", "wrong_detail_date",
                                   "bad_checksum", "wrong_low")
] + [("2345.TWO", "matched")])
def test_bounded_post_window_subscription_requires_first_event_and_exact_suffix(symbol, case):
    # The OTC variant exercises the same numeric contract with an exDailyQ report.
    days = [date(2026, 11, day) for day in (23, 24, 25, 26, 27, 30)]
    factor = .9968 if case == "wrong_factor" else .99614273
    scales = [1, 1, factor, factor, 1 if case == "broken_suffix" else factor, factor]
    candidate, vendor, official = window(symbol, days, [1605, 1610, 1620, 1625, 1630, 1620], scales, [])
    if case == "wrong_low":
        vendor[2]["low"] -= .1
    provider = exchange_provider(symbol, "free_shares" if case == "mops_timeout_exchange_mismatch" else case)
    if case in {"empty_mops", "wrong_mops_factor"}:
        notice = ["2345", "", "", "", "", "", "115/12/01", "", "", "", "", "",
                  "1000000", "1", "500", "", "115/11/26", "", ""]
        provider.capture_rights_disclosures = lambda *args: (
            {"rows": [notice] if case == "wrong_mops_factor" else []}, {"source_url": "mops", "snapshot_sha256": "c"*64})
    if case in {"mops_timeout", "mops_timeout_exchange_mismatch", "mops_bad_report"}:
        def failed_capture(*args):
            from ai_stock_sentinel.calibration.research_prices import ResearchSourceError
            if case == "mops_bad_report":
                raise ResearchSourceError("invalid MOPS report", retryable=False)
            raise OSError("MOPS unavailable")
        provider.capture_rights_disclosures = failed_capture
    collector = prices.OfficialPriceCollector(provider)
    if case in {"unavailable", "mops_timeout_exchange_mismatch"}:
        message = "report unavailable" if case == "unavailable" else "MOPS unavailable"
        with pytest.raises(OSError, match=message):
            collector.recover_signal_basis("adjustment_factor_unverified", candidate, days, vendor, official)
        return
    result = collector.recover_signal_basis("adjustment_factor_unverified", candidate, days, vendor, official)
    if case not in {"matched", "empty_mops", "wrong_mops_factor", "mops_timeout", "mops_bad_report"}:
        assert result is None
        return
    assert result is not None and result.stock == list(official.stock.values())
    assert result.proof["factors"] == [1] * 6
    evidence = result.proof["basis_evidence"]
    assert evidence["kind"] == "disclosed_post_window_rights"
    assert evidence["ex_date"] == "2026-12-04" and evidence["first_adjusted_date"] == "2026-11-25"
    assert evidence["previous_close"] == 1720 and evidence["subscription_price"] == 1217
    assert evidence["ratio"] == pytest.approx(.01336617498)
    assert evidence["vendor_factor"] == pytest.approx(.9961427278954416, rel=1e-12)
    assert ("TWT49UDetail" if symbol.endswith(".TW") else "exDailyQ") in evidence["source"]
    assert len(evidence["snapshot_sha256"]) == 64
    check_lock(result, candidate, days)


@pytest.mark.parametrize("failure", ["transport", "retryable_report"])
def test_post_window_source_outage_is_retryable_after_empty_mops(failure):
    from ai_stock_sentinel.calibration.research_prices import ResearchSourceError
    from ai_stock_sentinel.daily_radar.readiness import classify_window, recovery_action
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices

    days = [date(2026, 11, day) for day in (23, 24, 25, 26, 27, 30)]
    symbol = "2345.TW"
    candidate, vendor, official = window(symbol, days, [1605, 1610, 1620, 1625, 1630, 1620],
                                          [1, 1, *([.99614273] * 4)], [])
    candidate.update(candidate_id=1, data_dates={"ohlcv": str(days[0])})
    calls = []

    def empty_filing(*args):
        calls.append("mops")
        return {"rows": []}, {}

    def unavailable(*args):
        calls.append("exchange")
        if failure == "transport":
            raise OSError("exchange timeout")
        raise ResearchSourceError("exchange timeout", retryable=True)

    collector = prices.OfficialPriceCollector(SimpleNamespace(
        capture_rights_disclosures=empty_filing, capture_twse_report=unavailable))
    calendar = SimpleNamespace(sessions=days, through=days[-1])
    row, = _collect_locked_signal_prices([candidate], None, calendar=calendar,
        request=SimpleNamespace(windows=[5], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: official, fetch_prices=lambda *args, **kw: {symbol: vendor},
        recover_basis=collector.recover_signal_basis)
    assert calls == ["mops", "mops", "exchange"]
    state, reason, target = classify_window(candidate, row, basis="signal_close", window=5,
                                            as_of_date=days[-1], calendar=calendar)
    assert (state, reason, target) == ("retryable", "validation_price_source_unavailable", days[-1])
    assert recovery_action(reason) == "waiting_provider"
