"""Reason-specific contracts for persisted terminal validation outcomes."""
from datetime import datetime
from math import isclose
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from ai_stock_sentinel.calibration.forward_validation import number, parse_date
from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
from ai_stock_sentinel.daily_radar.forward_validation import _proven_termination
from ai_stock_sentinel.daily_radar import trading_status
from ai_stock_sentinel.daily_radar.trading_status import NO_TRADE_KEY, NO_TRADE_REASON, matches_no_trade


def _source(proof):
    if (not isinstance(proof, dict) or not isinstance(proof.get('source_url'), str)
            or not isinstance(proof.get('captured_at'), str)):
        return False
    try:
        url = urlsplit(proof.get('source_url', ''))
        captured = datetime.fromisoformat(proof['captured_at'])
        return (url.scheme == 'https' and url.hostname in {'www.twse.com.tw', 'www.tpex.org.tw'}
                and captured.tzinfo is not None
                and re.fullmatch(r'[0-9a-f]{64}', str(proof.get('snapshot_sha256', ''))) is not None)
    except (ValueError, TypeError, KeyError):
        return False


def valid_companion_cash_issues(proof, reason, symbol, days, effective):
    if "companion_cash_issues" not in proof:
        return True
    return (reason == actions.STOCK_DISTRIBUTION and symbol.endswith(".TW")
            and _valid_companion_details(proof, proof["companion_cash_issues"], symbol, days, (effective,),
                                         ("previous_close", "subscription_price", "subscription_shares_per_thousand")))


def valid_companion_cash_dividends(proof, reason, symbol, days, effective, halt_dates):
    if "companion_cash_dividends" not in proof:
        return "companion_cash_dividend_reports" not in proof
    return (reason in actions.REDUCTION_TYPES and symbol.endswith(".TW")
            and isinstance(halt_dates, (list, tuple, set, frozenset))
            and _valid_companion_details(proof, proof["companion_cash_dividends"], symbol, days, (effective, *halt_dates),
                                         ("previous_close", "cash_per_share"), canonical_url=True))


def _valid_companion_details(proof, companions, symbol, days, excluded, amount_fields, *, canonical_url=False):
    sources = proof.get("sources")
    if not isinstance(companions, list) or not companions or not isinstance(sources, list):
        return False
    seen = set()
    for item in companions:
        if not isinstance(item, dict):
            return False
        day, source = item.get("effective_date"), item.get("source")
        if (not isinstance(day, str) or day not in days or day in seen or day in excluded
                or not _source(source) or source not in sources
                or any((number(item.get(k)) or 0) <= 0 for k in amount_fields)):
            return False
        url = urlsplit(source["source_url"])
        query = parse_qsl(url.query, keep_blank_values=True)
        expected = {"response": "json", "STK_NO": symbol.split(".")[0], "T1": day.replace("-", "")}
        if canonical_url:
            if source["source_url"] != f"{twse.TWSE}{twse.RIGHTS_DETAIL}?{urlencode(expected)}":
                return False
        elif (url.scheme != "https" or url.hostname != "www.twse.com.tw" or url.fragment
              or url.path != twse.RIGHTS_DETAIL or len(query) != len(expected) or dict(query) != expected):
            return False
        seen.add(day)
    return True


def _companion_dividend_reports_match(proof, code):
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _dividend_cash_cell
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    dividends = proof["companion_cash_dividends"]
    reports = proof.get("companion_cash_dividend_reports")
    if not isinstance(reports, dict) or reports.keys() != {d["source"]["source_url"] for d in dividends}:
        return False
    try:
        for dividend in dividends:
            source = dividend["source"]
            raw = reports[source["source_url"]]
            if not isinstance(raw, dict) or fingerprint(raw) != source["snapshot_sha256"]:
                return False
            cash = float(actions._decimal_text(_dividend_cash_cell(raw, code), "元／股"))
            if cash <= 0 or not isclose(cash, number(dividend["cash_per_share"]), rel_tol=0, abs_tol=1e-7):
                return False
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False
    return True


def _locked_dividends_match(row, symbol, proof):
    from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_EVIDENCE, verify_price_lock
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    code = symbol.split(".")[0]
    if not _companion_dividend_reports_match(proof, code):
        return False
    payload = row["outcome"]
    if "reviewed_official_window" not in payload:
        # The scheduler selects these dates from the archived window alongside its SQL projection.
        return row.get("window_session_dates") == proof["session_dates"]
    window = payload.get("reviewed_official_window")
    if not isinstance(window, dict):
        return False
    try:
        # Initial replay precedes locking. Once either lock field exists, require the complete lock.
        if PRICE_EVIDENCE in payload or "reviewed_official_window_sha256" in payload:
            if not isinstance(payload.get(PRICE_EVIDENCE), dict) or "reviewed_official_window_sha256" not in payload:
                return False
            verify_price_lock(row | {"symbol": symbol}, symbol=symbol, basis="next_open")
        calls = window["event_replay"]["calls"]
        closes = {bar["date"]: number(bar["close"]) for bar in window["stock"]}
        for dividend in proof["companion_cash_dividends"]:
            day, source = dividend["effective_date"], dividend["source"]
            params = {"response": "json", "STK_NO": code, "T1": day.replace("-", "")}
            request = {"method": "capture_twse_report", "args": [twse.RIGHTS_DETAIL, params], "kwargs": {}}
            for call in calls:
                if call["request"] != request or call.get("failed"):
                    continue
                raw, receipt = call["value"]
                if (receipt["source_url"] == source["source_url"]
                        and receipt["snapshot_sha256"] == source["snapshot_sha256"] == fingerprint(raw)):
                    break
            else:
                return False
            previous = max(d for d in closes if d < day)
            if not isclose(closes[previous], number(dividend["previous_close"]), rel_tol=0, abs_tol=0.005):
                return False
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False
    return True


def entry_matches_calendar(row, calendar, *, symbol, signal):
    cutoff, window = parse_date(row.get("evaluation_as_of_date")), int(row["window_days"])
    if calendar is None or signal not in calendar.sessions or cutoff is None or window < 1:
        return False
    sessions = [d for d in calendar.sessions if signal < d <= cutoff][:window]
    return len(sessions) == window and terminal_evidence_matches(
        {"record_date": signal, "symbol": symbol}, row, basis="next_open", sessions=sessions, as_of_date=cutoff)


def terminal_evidence_matches(candidate, row, *, basis, sessions, as_of_date):
    """Missing proof is unresolved; signal-level reasons need no future prices."""
    signal, target = parse_date(candidate.get('record_date')), sessions[-1]
    payload = row.get('outcome') or {}
    if not isinstance(payload, dict):
        return False
    evaluation = parse_date(row.get('evaluation_as_of_date'))
    if evaluation is None or evaluation > as_of_date or evaluation < signal:
        return False
    reason = row['skip_reason']
    observed = parse_date((candidate.get('data_dates') or {}).get('ohlcv'))
    if reason == 'stale_candidate_price':
        return observed is not None and observed < signal
    if reason == 'candidate_price_date_missing':
        return basis == 'next_open' and observed is None
    if reason == 'future_candidate_price':
        return basis == 'next_open' and observed is not None and observed > signal
    if row.get('target_date') is not None and parse_date(row['target_date']) != target:
        return False
    if payload.get('expected_target_date') is not None and parse_date(payload['expected_target_date']) != target:
        return False
    if reason == 'trading_terminated_in_window':
        from ai_stock_sentinel.daily_radar.trading_status import DELISTING_KEY
        if DELISTING_KEY in payload and payload.get("expected_target_date") != str(target):
            return False
        return row.get('status') == 'skipped' and parse_date(row.get('target_date')) == target and _proven_termination(
            symbol=candidate['symbol'], signal_date=signal, target_date=target,
            evaluation_date=evaluation, payload=payload)
    if reason in trading_status.ENTRY_REASONS:
        if (basis != "next_open" or row.get("status") != "skipped" or evaluation < target
                or row.get("window_days") != len(sessions) or parse_date(row.get("target_date")) != target
                or payload.get("return_basis") != "next_open" or payload.get("price_basis") != "unadjusted_price"
                or payload.get("entry_date") != str(sessions[0]) or payload.get("expected_target_date") != str(target)):
            return False
        if reason == trading_status.ENTRY_SUSPENDED_REASON:
            return trading_status.ENTRY_NO_TRADE_KEY not in payload and trading_status.matches(
                payload.get(trading_status.ENTRY_SUSPENDED_KEY), symbol=candidate["symbol"], target=sessions[0])
        return trading_status.ENTRY_SUSPENDED_KEY not in payload and matches_no_trade(
            payload.get(trading_status.ENTRY_NO_TRADE_KEY), symbol=candidate["symbol"], target=sessions[0])
    if reason == NO_TRADE_REASON:
        return (row.get("status") == "skipped" and evaluation >= target and parse_date(row.get("target_date")) == target
                and payload.get("expected_target_date") == str(target)
                and matches_no_trade(payload.get(NO_TRADE_KEY), symbol=candidate["symbol"], target=target))
    if reason == 'target_session_suspended':
        from ai_stock_sentinel.daily_radar.trading_status import KEY, matches
        return (evaluation >= target and parse_date(row.get('target_date')) == target
                and matches(payload.get(KEY), symbol=candidate['symbol'], target=target))
    if basis == 'signal_close' and reason in actions.TERMINAL_REASONS:
        from ai_stock_sentinel.daily_radar import signal_action_evidence
        return (row.get('status') == 'skipped' and evaluation >= target and parse_date(row.get('target_date')) == target
                and signal_action_evidence.matches(payload.get(signal_action_evidence.KEY), reason,
                                                   candidate['symbol'], list(map(str, [signal, *sessions])),
                                                   published_close=((candidate.get('input_snapshot') or {}).get('ohlcv') or {}).get('close')))
    if (basis != 'next_open' or payload.get('return_basis') != 'next_open'
            or payload.get('price_basis') != 'unadjusted_price' or evaluation < target
            or parse_date(payload.get('expected_target_date')) != target):
        return False
    days = [str(d) for d in sessions]
    if reason == 'stock_split_in_window':
        event = payload.get('split_event') or {}
        if not isinstance(event, dict):
            return False
        ratio = number(event.get('ratio'))
        return (payload.get('session_dates') == days and event.get('date') in days
                and isinstance(event.get('symbol'), str)
                and event['symbol'] in (candidate['symbol'], row.get('benchmark_symbol'))
                and ratio is not None and ratio > 0 and ratio != 1
                and isinstance(event.get('price_source'), str) and bool(event['price_source'])
                and event.get('corporate_actions_checked') is True)
    if reason not in actions.TERMINAL_REASONS:
        return False
    proof = payload.get(actions.PROVENANCE_KEY) or {}
    if not isinstance(proof, dict):
        return False
    event = proof.get('event') or {}
    if not isinstance(event, dict):
        return False
    effective = parse_date(event.get('effective_date'))
    ratio, previous, cash = (number(event.get(k)) for k in ('share_ratio', 'previous_close', 'cash_per_share'))
    sources = proof.get('sources')
    adjusted = proof.get('yahoo_adjusted_dates')
    if (not actions.valid_precision_version(proof, event, reason) or proof.get('session_dates') != days
            or event.get('symbol') != candidate['symbol'] or effective not in sessions
            or not valid_companion_cash_issues(proof, reason, candidate["symbol"], days, str(effective))
            or not valid_companion_cash_dividends(proof, reason, candidate["symbol"], days, str(effective),
                                                 proof.get("halt_dates"))
            or previous is None or previous <= 0 or ratio is None or cash is None or cash < 0
            or not isinstance(sources, list) or not sources or not all(_source(s) for s in sources)
            or not isinstance(adjusted, list) or any(d not in days or d >= str(effective) for d in adjusted)):
        return False
    if "companion_cash_dividends" in proof and not _locked_dividends_match(row, candidate["symbol"], proof):
        return False
    if reason == actions.STOCK_DISTRIBUTION:
        from ai_stock_sentinel.daily_radar.reviewed_action_sequence import has_first_session_reference
        return (event.get('type') == 'stock_distribution' and ratio > 1
                and (bool(adjusted) or has_first_session_reference(proof, signal, days))
                and event.get('halt_start') is None and proof.get('halt_dates') == [])
    halt = parse_date(event.get('halt_start'))
    if reason == actions.LOSS_REDUCTION_HALT and "reviewed_official_window" in payload:
        from ai_stock_sentinel.daily_radar.price_acceptance import verify_price_lock

        try:
            verify_price_lock(row, symbol=candidate["symbol"], basis=basis)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            return False
    return (actions.valid_reduction_event(event, reason)
            and halt in sessions and halt < effective
            and proof.get('halt_dates') == [str(d) for d in sessions if halt <= d < effective])
