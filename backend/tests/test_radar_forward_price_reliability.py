"""Offline regressions for entry sessions, official index tails and daily changes."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_stock_sentinel.calibration import official_corporate_actions as actions
from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
from ai_stock_sentinel.daily_radar import reviewed_action_sequence, trading_status
from ai_stock_sentinel.daily_radar.forward_validation import (
    exclude_persisted_daily_radar_windows, persisted_forward_validation_outcomes, upsert_forward_validation_results,
)
from ai_stock_sentinel.daily_radar.next_open_official_repair import verify_evidence
from ai_stock_sentinel.daily_radar.price_acceptance import (
    OfficialPriceCollector, OfficialPriceEvidence, PRICE_EVIDENCE, accept_signal_close_prices, verify_price_lock,
)
from ai_stock_sentinel.daily_radar.readiness import classify_window, recovery_action
from ai_stock_sentinel.daily_radar.research_validation import (
    RESEARCH_TERMINAL_REASONS, _collect_locked_research_prices, candidate_key,
)
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from test_daily_radar_forward_validation import _add_candidate, _add_run
from test_radar_exchange_action_windows import november_companion_window, rights_window
from test_radar_jobs import db
from test_radar_price_acceptance import CANDIDATE, DAYS, bar, evaluate_no_trade_case, no_trade_case
from test_radar_target_suspension import proof


def collect(candidate, days, evidence, provider, *, cutoff=None):
    calendar = SimpleNamespace(sessions=days, through=cutoff or days[-1])
    collector = OfficialPriceCollector(provider, return_basis="next_open")
    collector._collect_range = lambda *args: evidence
    return _collect_locked_research_prices([candidate], {candidate_key(candidate): [len(days) - 1]},
        calendar=calendar, request=SimpleNamespace(benchmark_symbol="TAIEX"), as_of_date=calendar.through,
        provider=provider, collector=collector, durable_window=True)


@pytest.mark.parametrize("suspended", [False, True])
def test_entry_proof_round_trip_and_rejection(db, monkeypatch, suspended):
    if suspended:
        days = [*DAYS, date(2026, 6, 5)]
        candidate = CANDIDATE.copy()
        evidence = OfficialPriceEvidence({str(d): bar(d, 100) for d in days[::2]},
                                         {str(d): bar(d, 200) for d in days}, [])
        reason, key, halt = "entry_session_suspended", "official_entry_suspension", proof()
    else:
        candidate, days, evidence, *_ = no_trade_case("4174.TWO", defect="entry")
        reason, key, halt = "entry_session_no_trade", "official_entry_no_trade", None
    symbol, entry, target = candidate["symbol"], days[1], days[-1]
    calendar = SimpleNamespace(sessions=days, through=target)
    candidate["candidate_id"] = _add_candidate(db, _add_run(db, run_date=days[0]), symbol=symbol).id
    lookup = Mock(return_value=halt)
    monkeypatch.setattr(trading_status, "collect_target_suspension", lookup)
    provider = SimpleNamespace(fetch=Mock(return_value={}))
    assert not collect(candidate, days, evidence, provider, cutoff=days[-2])
    row, = collect(candidate, days, evidence, provider)
    lookup.assert_called_once_with(provider, symbol, entry)
    provider.fetch.assert_not_called()
    assert (row["status"], row["skip_reason"], row["target_date"]) == ("skipped", reason, str(target))
    assert row["outcome"][key]["target_date"] == str(entry)
    assert "forward_return_pct" not in row["outcome"]
    assert reason in RESEARCH_TERMINAL_REASONS and recovery_action(reason) is None

    def classify(value):
        return classify_window(candidate, value, basis="next_open", window=len(days) - 1,
                               as_of_date=target, calendar=calendar)[:2]

    def save(value):
        return upsert_forward_validation_results(db, [value], calendar=calendar,
            terminal_skip_reasons=RESEARCH_TERMINAL_REASONS)["records_written"]

    assert classify(row) == ("terminal", reason)
    assert not terminal_evidence_matches(candidate, row, basis="signal_close", sessions=days[1:], as_of_date=target)
    damaged = deepcopy(row)
    damaged["outcome"][key]["symbol"] = "0000.TW"
    for bad in (damaged, row | {"evaluation_as_of_date": str(days[-2])}, row | {"target_date": None},
                *(row | {"outcome": row["outcome"] | {k: None}} for k in
                  ("return_basis", "price_basis", "entry_date", "expected_target_date", key))):
        assert classify(bad) == ("retryable", "terminal_evidence_unverified")
        with pytest.raises(ValueError, match="invalid_entry"):
            save(bad)
    assert recovery_action("terminal_evidence_unverified") == "needs_review"
    assert save(row) == 1
    db.flush()
    stored, = persisted_forward_validation_outcomes(db, [candidate], windows=[len(days) - 1],
        validation_version=row["validation_version"], as_of_date=target)
    assert classify(stored) == ("terminal", reason)
    assert not exclude_persisted_daily_radar_windows(db, {candidate_key(candidate): [len(days) - 1]},
        validation_version=row["validation_version"], terminal_skip_reasons=RESEARCH_TERMINAL_REASONS,
        calendar=calendar, as_of_date=target)
    assert save(row | {"skip_reason": "official_validation_price_missing", "target_date": None, "outcome": {}}) == 0
    assert save(row | {"status": "validated", "skip_reason": None, "outcome": {}}) == 0


@pytest.mark.parametrize("report, expected", [
    ("halt", "entry_session_suspended"), ("empty", "entry_session_no_trade"),
    ("timeout", "official_suspension_report_unavailable"),
])
def test_entry_checks_the_halt_report_before_using_monthly_placeholders(report, expected):
    from urllib.parse import urlencode

    c, days, evidence, *_ = no_trade_case("1725.TW", defect="entry")
    entry = days[1]

    def capture(path, params):
        if path != trading_status.TWSE_HALT or report == "empty":
            return {"stat": "很抱歉，沒有符合條件的資料!"}, {}
        assert params["endDate"] == entry.strftime("%Y%m%d")
        if report == "timeout":
            raise TimeoutError
        raw = {"stat": "OK", "params": params,
               "fields": ["證券代號", "暫停交易日期", "暫停交易時間", "恢復交易日期", "恢復交易時間"],
               "data": [["1725", f"115/{entry:%m/%d}", "08:00", f"115/{days[2]:%m/%d}", "08:00"]]}
        return raw, {"source_url": "https://www.twse.com.tw" + path + "?" + urlencode(params),
                     "captured_at": "2026-12-10T10:00:00+00:00", "snapshot_sha256": fingerprint(raw)}

    provider = SimpleNamespace(capture_twse_report=capture, fetch=lambda *args, **kwargs: {})
    row, = collect(c, days, evidence, provider)
    assert row["skip_reason"] == expected


@pytest.mark.parametrize("fault", ["absent", "timeout", "partial", "wrong_date"])
def test_missing_entry_without_proof_stays_retryable(monkeypatch, fault):
    days = [*DAYS, date(2026, 6, 5)]
    evidence = OfficialPriceEvidence({str(d): bar(d, 100) for d in days[::2]},
        {str(d): bar(d, 200) for d in days}, [],
        partial_stock_dates={str(days[1])} if fault == "partial" else set())
    lookup = Mock(return_value=proof() | {"target_date": str(days[-1])} if fault == "wrong_date" else None,
                  side_effect=TimeoutError if fault == "timeout" else None)
    monkeypatch.setattr(trading_status, "collect_target_suspension", lookup)
    row, = collect(CANDIDATE, days, evidence, SimpleNamespace(fetch=lambda *a, **k: {}))
    expected = "official_suspension_report_unavailable" if fault == "timeout" else "official_validation_price_missing"
    assert row["skip_reason"] == expected and recovery_action(expected) == "waiting_provider"
    if fault == "partial":
        lookup.assert_not_called()


def action_window(entry_action):
    c, days, yahoo, index, _, evidence, provider, calendar = november_companion_window()
    if entry_action:
        days, yahoo, index = days[1:], yahoo[1:], index[1:]
        c.update(record_date=str(days[0]), data_dates={"ohlcv": str(days[0])})
        calendar.sessions = days
        provider.official_research_history = lambda symbol, *, start_date, end_date: [
            r for d, r in (evidence.benchmark if symbol == "TAIEX" else evidence.stock).items()
            if str(start_date) <= d <= str(end_date)]
    return c, days, yahoo, index, evidence, provider, calendar


@pytest.mark.parametrize("mode", ["empty", "suffix", "interior", "conflict", "flag", "dividend", "split",
                                  "signal_dividend", "signal_split", "report"])
@pytest.mark.parametrize("entry_action", [False, True])
def test_official_index_tail_and_offline_replay(mode, entry_action, monkeypatch):
    from ai_stock_sentinel.daily_radar import research_validation

    # verify_evidence consumes collect_window's result, before adding the
    # distinct price lock and stop-loss diagnostic to the persisted result.
    lock = Mock(wraps=research_validation.lock_reviewed_next_open)
    monkeypatch.setattr(research_validation, "lock_reviewed_next_open", lock)
    c, days, yahoo, index, evidence, provider, calendar = action_window(entry_action)
    supplied = index[:-2]
    if mode == "interior":
        supplied = [index[0], *index[2:-1]]
    elif mode == "report":
        evidence.benchmark[str(days[0])].pop("official_price_report")
    elif mode in {"signal_dividend", "signal_split"}:
        supplied[0].update({"dividends": 1} if mode == "signal_dividend" else {"stock_splits": 2})
    elif mode in {"conflict", "flag", "dividend", "split"}:
        supplied[1].update({"conflict": {"high": 23000}, "flag": {"ohlc_conflict_fields": ["open"]},
                            "dividend": {"dividends": 1}, "split": {"stock_splits": 2}}[mode])

    def fetch(symbols, **kwargs):
        if symbols == [c["symbol"]]:
            return {c["symbol"]: yahoo}
        if mode == "empty":
            raise TimeoutError
        return {"TAIEX": supplied}

    provider.fetch = fetch
    row, = collect(c, days, evidence, provider)
    if mode not in ("empty", "suffix"):
        assert row["skip_reason"] in {"validation_price_source_unavailable", "official_corporate_action_in_window"}
        assert PRICE_EVIDENCE not in row["outcome"]
        return
    assert row["skip_reason"] == (None if entry_action else actions.STOCK_DISTRIBUTION)
    verify_price_lock(row, symbol=c["symbol"], basis="next_open")
    lock.assert_called_once()
    reviewed = lock.call_args.args[0]
    verify_evidence(c, reviewed, calendar=calendar, prior={})
    assert row["outcome"]["reviewed_official_window"] == reviewed["outcome"]["reviewed_official_window"]
    replay = row["outcome"]["reviewed_official_window"]["event_replay"]["benchmark"]
    assert [r["date"] for r in replay] == list(map(str, days))
    if mode == "suffix":
        assert replay[:-2] == supplied
    assert replay[-1]["corporate_action_source"] == "index_not_applicable"
    assert replay[-1]["source_capture"] == evidence.benchmark[str(days[-1])]["official_price_report"]


def test_cash_issue_uses_official_tail_in_vendor_benchmark_hash():
    candidate, stock, evidence = rights_window()
    source = {"captured_at": "2026-06-04T10:00:00+00:00", "snapshot_sha256": "1" * 64,
        "source_url": "https://www.twse.com.tw/indicesReport/MI_5MINS_HIST?response=json&date=20260601"}
    for r in evidence.benchmark.values():
        r.update(price_source="twse_index_history", official_price_report=source)
    vendor = [r | {"price_source": "yfinance", "price_basis": "unadjusted_price",
                   "corporate_actions_checked": True, "stock_splits": 0, "dividends": 0} for r in stock]
    provider = SimpleNamespace(fetch=lambda symbols, **kw: {candidate["symbol"]: vendor})
    row, = collect(candidate, DAYS, evidence, provider)
    assert row["status"] == "validated"
    assert row["outcome"][PRICE_EVIDENCE]["rights_vendor_benchmark_sha256"] == fingerprint([
        [str(day), {k: 10000. for k in ("open", "high", "low", "close")}, {"source_url": source["source_url"]}]
        for day in DAYS])
    verify_price_lock(row, symbol=candidate["symbol"], basis="next_open")


def test_reviewed_sequence_replays_legacy_stock_day_and_rejects_changed_close():
    raw = {"stat": "OK", "date": "20260601", "title": "5880 各日成交資訊",
           "fields": ["日期", "開盤價", "最高價", "最低價", "收盤價", "漲跌價差", "成交股數", "成交金額"],
           "data": [["115/06/03", 100, 102, 99, 100, "0.00", 100, 10000],
                    ["115/06/04", 100, 102, 99, 101, "+1.00", 100, 10100]]}
    source = {"source_url": "https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date=20260601&stockNo=5880",
              "snapshot_sha256": fingerprint(raw), "captured_at": "2026-06-04T10:00:00+00:00"}
    # Archived independently of today's parser, with exactly the legacy price fields.
    archived = [{"date": str(day), "open": 100., "high": 102., "low": 99., "close": close,
                 "price_source": "twse_stock_day", "official_price_report": source}
                for day, close in zip(DAYS, (100., 101.), strict=True)]
    provider = SimpleNamespace(capture_twse_report=Mock(return_value=(raw, source)),
                               official_research_history=Mock(return_value=archived))
    parsed = reviewed_action_sequence._official_bars(provider, "5880.TW", DAYS)
    assert parsed == {row["date"]: row for row in archived}
    archived[-1]["close"] = 100.5
    with pytest.raises(ValueError, match="^reviewed_sequence_official_history_changed$"):
        reviewed_action_sequence._official_bars(provider, "5880.TW", DAYS)


@pytest.mark.parametrize("otc_field, listed_field", [("漲跌", "漲跌價差"), ("漲跌價差", "漲跌價差"), ("其他", "其他")])
def test_daily_change_is_parsed_by_column_and_never_defaults_to_zero(otc_field, listed_field):
    values = ["+3.90", "-1.70", " 0.00", "0.00", "X0.00", "--", "", "nan", "inf", "1_0"]
    expected = {f"2026-06-{i:02d}": v for i, v in enumerate([3.9, -1.7, 0, 0, *([None] * 6)], 1)}
    if otc_field == "其他":
        expected = {}
    data = [[f"115/06/{i:02d}", v, 11, 12, 10, 11, 120, 1300] for i, v in enumerate(values, 1)]
    provider = RecoveringResearchPriceProvider()
    month = date(2026, 6, 1)
    bounds = {"start_date": month, "end_date": date(2026, 6, 30)}
    table = {"fields": ["日 期", otc_field, "開盤", "最高", "最低", "收盤", "成交仟股", "成交仟元"],
             "data": data, "totalCount": len(data)}
    provider.capture_tpex_report = lambda *args: (
        {"stat": "ok", "date": "20260601", "code": "4174", "tables": [table]}, {})
    raw = {"stat": "OK", "date": "20260601", "title": "5880 各日成交資訊",
           "fields": ["日期", listed_field, "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額"],
           "data": [*reversed(data), ["115/06/11", "0", "--", "--", "--", "--", 0, 0]]}
    provider.capture_twse_report = lambda *args: (raw, {})
    otc = provider._tpex_stock_month("4174.TWO", month)[0]
    listed = provider._twse_month_rows("5880.TW", raw)
    assert len(otc) == len(listed) == len(data)
    assert all("official_daily_change" not in row for row in otc + listed)
    for symbol in ("4174.TWO", "5880.TW"):
        assert provider.official_daily_changes(symbol, **bounds) == {}
        rows = provider.official_research_history(symbol, **bounds)
        assert len(rows) == len(data) and all("official_daily_change" not in row for row in rows)
        assert provider.official_daily_changes(symbol, **bounds) == expected
        assert provider.official_daily_changes(symbol, start_date=DAYS[0], end_date=DAYS[1]) == (
            {str(d): 0 for d in DAYS} if expected else {})


@pytest.mark.parametrize("duplicate", ["日期", "漲跌價差"])
def test_ambiguous_twse_change_columns_keep_prices_without_change_evidence(duplicate):
    provider = RecoveringResearchPriceProvider()
    raw = {"stat": "OK", "date": "20260601", "title": "5880 各日成交資訊",
           "fields": ["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額", "漲跌價差", duplicate],
           "data": [["115/06/03", 100, 102, 99, 101, 100, 10100, "+1", "115/06/03" if duplicate == "日期" else "+2"]]}
    provider.capture_twse_report = lambda *args: (raw, {})
    bounds = {"start_date": DAYS[0], "end_date": DAYS[1]}
    row, = provider.official_research_history("5880.TW", **bounds)
    assert row["close"] == 101 and "official_daily_change" not in row
    assert provider.official_daily_changes("5880.TW", **bounds) == {}


def test_rejected_month_and_index_cannot_supply_daily_changes():
    provider = RecoveringResearchPriceProvider()
    raw = {"stat": "OK", "date": "20260601", "title": "5880 各日成交資訊",
           "fields": ["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額", "漲跌價差"],
           "data": [["115/06/03", 100, 102, 99, 100, 100, 10000, "0"],
                    ["115/07/04", 100, 102, 99, 101, 100, 10100, "+1"]]}
    provider.capture_twse_report = lambda *args: (raw, {})
    bounds = {"start_date": DAYS[0], "end_date": DAYS[1]}
    with pytest.raises(ValueError, match="official_research_row_dates_invalid"):
        provider.official_research_history("5880.TW", **bounds)
    assert provider.official_daily_changes("5880.TW", **bounds) == {}
    raw = {"stat": "OK", "date": "20260601", "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數", "漲跌價差"],
           "data": [["115/06/03", 10000, 10200, 9900, 10100, "+100"]]}
    row, = provider.official_research_history("TAIEX", **bounds)
    assert row["close"] == 10100 and provider.official_daily_changes("TAIEX", **bounds) == {}


def test_collector_accepts_legacy_provider_without_change_reader(monkeypatch):
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.next_open_action_scope._events", lambda *a, **kw: [])
    provider = SimpleNamespace(official_research_history=lambda *a, **kw: [bar(d, 100) for d in DAYS])
    evidence = OfficialPriceCollector(provider, return_basis="signal_close")._collect_range("5880.TW", *DAYS)
    assert len(evidence.stock) == len(DAYS) and evidence.daily_changes == {}


@pytest.mark.parametrize("cash", [False, True])
@pytest.mark.parametrize("fault", ["distortion", "missing", "change", "ordinary_none", "absent_field",
                                   "contradiction", "nonfinite", "reference", "events", "suffix", "outage", "tail_drift"])
def test_signal_continuity_requires_each_active_session_and_preserves_existing_lock(cash, fault):
    days = [DAYS[0] + timedelta(days=i) for i in range(9)]
    dates = list(map(str, days))
    c = CANDIDATE | {"symbol": "4174.TWO"}
    stock = {d: bar(d, 100 if not cash or i < 4 else 98) for i, d in enumerate(dates)}
    changes = dict.fromkeys(dates[1:], 0.)
    events = [{"effective_date": dates[4], "family": "rights", "notice": "除息",
               "cash_dividend": 2, "previous_close": 100}] if cash else []
    official = OfficialPriceEvidence(stock, {d: bar(d, 200) for d in dates}, events,
                                     event_coverage=set(dates), daily_changes=changes)
    clean = [bar(d, 100) for d in dates]
    legacy = replace(official, daily_changes={})
    old = accept_signal_close_prices(c, days, clean, legacy)
    assert old.reason is None and old.proof == accept_signal_close_prices(c, days, clean, official).proof
    vendor = [bar(d, 99 if 1 <= i <= 6 else 100) for i, d in enumerate(dates)]
    if fault == "missing":
        vendor.pop(2)
    elif fault == "change":
        changes[dates[4]] = None
    elif fault == "ordinary_none":
        changes[dates[3]] = None
    elif fault == "absent_field":
        del changes[dates[4]]
    elif fault == "contradiction":
        changes[dates[4]] = 1
    elif fault == "nonfinite":
        changes[dates[4]] = float("inf")
    elif fault == "tail_drift":
        vendor = [*clean[:-1], bar(dates[-1], 100 * 1.0002)]
    elif fault == "reference":
        if cash:
            events[0]["previous_close"] = 101
        else:
            changes[dates[-1]] = 1
    elif fault == "events":
        official = replace(official, event_coverage=None)
    elif fault == "suffix":
        vendor.pop()

    def fetch(*a, **kw):
        if fault == "outage":
            raise TimeoutError
        return {c["symbol"]: vendor}

    collector = OfficialPriceCollector(SimpleNamespace(), return_basis="signal_close")
    row, = _collect_locked_signal_prices([c], None, calendar=SimpleNamespace(sessions=days, through=days[-1]),
        request=SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: official, fetch_prices=fetch, recover_basis=collector.recover_signal_basis)
    if fault in {"suffix", "outage"}:
        assert row["skip_reason"] == "validation_price_source_unavailable"
    elif fault in {"distortion", "missing"} or (fault == "change" and cash):
        assert row["status"] == "validated"
        lock = row["outcome"][PRICE_EVIDENCE]
        assert lock["basis_evidence"]["official_continuous_change_verified"] is True
        assert lock["stock"] == old.stock and lock["factors"] == old.proof["factors"]
        verify_price_lock(row, symbol=c["symbol"], basis="signal_close")
    else:
        assert row["status"] == "skipped"
        assert row["skip_reason"] == "adjustment_factor_unverified"


@pytest.mark.parametrize("symbol", ["4174.TWO", "1725.TW"])
def test_signal_change_bridges_only_proven_no_trade_dates(symbol):
    case = no_trade_case(symbol)
    c, days, evidence, vendor, gaps = case
    assert evidence.daily_changes == {str(d): 0. for d in days if d not in gaps}
    evidence.daily_changes[str(days[-1])] = 2.
    vendor[3] = bar(days[3], 97)
    row = evaluate_no_trade_case(case, "signal_close")
    assert row["status"] == "validated"
    assert {r["date"] for r in row["outcome"][PRICE_EVIDENCE]["no_trade_sessions"]} == set(map(str, gaps))
    verify_price_lock(row, symbol=c["symbol"], basis="signal_close")


def test_entry_lookup_failure_does_not_block_another_signal_with_same_target(monkeypatch):
    days = [*DAYS, date(2026, 6, 5), date(2026, 6, 8), date(2026, 6, 9)]
    other = CANDIDATE | {"candidate_id": 2, "record_date": str(days[2]), "data_dates": {"ohlcv": str(days[2])}}
    evidence = OfficialPriceEvidence({str(d): bar(d, 100) for d in days if d != days[1]},
                                     {str(d): bar(d, 200) for d in days}, [])
    collector = OfficialPriceCollector(SimpleNamespace(), return_basis="next_open")
    collector._collect_range = lambda *args: evidence
    monkeypatch.setattr(trading_status, "collect_target_suspension", Mock(side_effect=TimeoutError))
    a, b = _collect_locked_research_prices([CANDIDATE, other], {candidate_key(CANDIDATE): [4], candidate_key(other): [2]},
        calendar=SimpleNamespace(sessions=days, through=days[-1]), request=SimpleNamespace(benchmark_symbol="TAIEX"),
        as_of_date=days[-1], provider=SimpleNamespace(fetch=lambda *a, **k: {}), collector=collector, durable_window=True)
    assert a["skip_reason"] == "official_suspension_report_unavailable"
    assert b["status"] == "validated" and b["outcome"]["entry_date"] == str(days[3])


def test_entry_event_cannot_replace_validated_return_or_cross_lanes(db):
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
    case = no_trade_case("4174.TWO", defect="entry")
    c, days, *_ = case
    c["candidate_id"] = _add_candidate(db, _add_run(db, run_date=days[0]), symbol=c["symbol"]).id
    calendar = SimpleNamespace(sessions=days, through=days[-1])
    row = evaluate_no_trade_case(case, "next_open")
    assert row["skip_reason"] == "entry_session_no_trade"
    with pytest.raises(ValueError, match="invalid_entry"):
        upsert_forward_validation_results(db, [row | {"validation_version": FORWARD_VALIDATION_VERSION}], calendar=calendar)
    validated = row | {"status": "validated", "skip_reason": None, "outcome": {}}
    assert upsert_forward_validation_results(db, [validated], calendar=calendar)["records_written"] == 1
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["records_written"] == 0


@pytest.mark.parametrize("case", ["matched", "unavailable", "wrong_factor", "free_shares", "intervening"])
def test_post_window_filing_has_priority_over_daily_change(case):
    from test_radar_signal_price_adjustments import exchange_provider, window

    days = [date(2026, 11, day) for day in (23, 24, 25, 26, 27, 30)]
    closes = [1605, 1610, 1620, 1625, 1630, 1620]
    factor = .9968 if case == "wrong_factor" else .99614273
    c, vendor, official = window("2345.TW", days, closes, [1, 1, factor, factor, factor, factor], [])
    official = replace(official, daily_changes={str(d): closes[i] - closes[i - 1] for i, d in enumerate(days[1:], 1)})
    collector = OfficialPriceCollector(exchange_provider(c["symbol"], case), return_basis="signal_close")
    row, = _collect_locked_signal_prices([c], None, calendar=SimpleNamespace(sessions=days, through=days[-1]),
        request=SimpleNamespace(windows=[5], benchmark_symbol="TAIEX"), collect_official=lambda *args: official,
        fetch_prices=lambda *a, **kw: {c["symbol"]: vendor}, recover_basis=collector.recover_signal_basis)
    if case == "matched":
        assert row["status"] == "validated"
        assert row["outcome"][PRICE_EVIDENCE]["basis_evidence"]["kind"] == "disclosed_post_window_rights"
        verify_price_lock(row, symbol=c["symbol"], basis="signal_close")
    elif case == "unavailable":
        assert row["skip_reason"] == "validation_price_source_unavailable"
    else:
        assert row["status"] == "skipped"
        assert row["skip_reason"] == "adjustment_factor_unverified"


@pytest.mark.parametrize("entry_action", [False, True])
def test_daily_change_preserves_reviewed_next_open_locks(entry_action):
    c, days, yahoo, index, evidence, provider, _ = action_window(entry_action)
    provider.fetch = lambda *a, **kw: {c["symbol"]: yahoo, "TAIEX": index}
    before, = collect(c, days, evidence, provider)
    before = deepcopy(before)
    evidence = replace(evidence, daily_changes=dict.fromkeys(evidence.stock, 0.))
    after, = collect(c, days, evidence, provider)
    for result in (before, after):
        verify_price_lock(result, symbol=c["symbol"], basis="next_open")
    assert before["outcome"][PRICE_EVIDENCE] == after["outcome"][PRICE_EVIDENCE]
