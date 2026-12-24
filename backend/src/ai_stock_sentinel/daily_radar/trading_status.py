"""Positive official evidence for a fixed target session that cannot trade.

A bounded upcoming reduction search proves a halt only when its published
interval contains the target. No match never proves that trading was normal.
"""
from datetime import date, time, timedelta
import re
from urllib.parse import parse_qsl, urlsplit

from ai_stock_sentinel.calibration.research_prices import TPEX_CMODE_PATH
from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as rights
from ai_stock_sentinel.calibration.forward_validation import parse_date

TWSE_HALT = "/rwd/zh/afterTrading/TWTAWU"
TPEX_HALT = "/www/zh-tw/bulletin/sprcHis"

TPEX_DELISTED = "/www/zh-tw/company/deListed"
DELISTING_KEY = "official_tpex_delisting"

REASON = 'target_session_suspended'
KEY = 'official_target_suspension'
VERSION = 'official-target-suspension-v1'
NO_TRADE_REASON = "target_session_no_trade"
NO_TRADE_KEY = "official_target_no_trade"
NO_TRADE_VERSION = "official-target-no-trade-v1"
ENTRY_SUSPENDED_REASON, ENTRY_SUSPENDED_KEY = "entry_session_suspended", "official_entry_suspension"
ENTRY_NO_TRADE_REASON, ENTRY_NO_TRADE_KEY = "entry_session_no_trade", "official_entry_no_trade"
ENTRY_REASONS = frozenset({ENTRY_SUSPENDED_REASON, ENTRY_NO_TRADE_REASON})
HISTORICAL_CMODE_UNAVAILABLE = "tpex_cmode_historical_snapshot_unavailable"


class HistoricalCmodeUnavailable(ValueError):
    """A newer trading-status report cannot establish a past suspension."""


def _parse_suspension(provider, symbol, target):
    # Use the established reduction parsers, including stock identity and terms.
    # Broader or unrecognized suspensions stay unresolved, never inferred from a gap.
    end = target + timedelta(days=31)
    if symbol.endswith('.TW'):
        params = {'response':'json','startDate':target.strftime('%Y%m%d'),'endDate':end.strftime('%Y%m%d')}
        raw, source = provider.capture_twse_report(rights.REDUCTION, params)
        rows = rights.dated_market_rows(raw, params, '恢復買賣日期', [], path=rights.REDUCTION,
                                       source=source, allow_empty_status=True)
        matches = [(d,r) for d,r in rows if str(r['股票代號']).strip()==symbol.split('.')[0]]
        if len(matches)!=1: return None
        resume, notice=matches[0]
        action, detail=actions._twse_reduction(symbol.split('.')[0],resume,notice,provider.capture_twse_report)
        sources=[source,detail]
    elif symbol.endswith('.TWO'):
        matches, source=actions._tpex_events(provider.capture_tpex_report,actions.TPEX_REDUCTIONS,
            (target,end),symbol.split('.')[0],'恢復買賣日期','股票代號',
            ['最後交易日之收盤價格','減資原因','詳細資料'])
        if len(matches)!=1: return None
        resume, notice=matches[0]
        action=actions._tpex_reduction(symbol,resume,notice)
        sources=[source]
    else:
        return None
    if (action is None or action.reason not in actions.REDUCTION_TYPES
            or not action.halt_start <= target < action.effective_date):
        return None
    return {'version':VERSION,'symbol':symbol,'target_date':str(target),'halt_start':str(action.halt_start),
            'resume_date':str(action.effective_date),'event_type':actions.REDUCTION_TYPES[action.reason],'sources':sources}


def _report_rows(table, required):
    fields, data = table["fields"], table["data"]
    if (not isinstance(fields, list) or len(set(fields)) != len(fields)
            or not set(required).issubset(fields) or not isinstance(data, list)
            or any(not isinstance(row, list) or len(row) != len(fields) for row in data)):
        raise ValueError("official_halt_report_format_invalid")
    return [dict(zip(fields, row, strict=True)) for row in data]


def _delisting_from_report(raw, source, symbol, signal, target, year):
    if not isinstance(raw, dict) or raw.get("stat") != "ok" or raw.get("date") != str(year):
        raise ValueError("official_delisting_report_scope_invalid")
    rows = actions.tpex_report_rows(raw, ("股票代號", "終止上櫃日期", "終止上櫃原因"))
    own = [row for row in rows if row["股票代號"] == symbol.removesuffix(".TWO")]
    if len(own) != 1:
        return None
    row, = own
    day, reason = row["終止上櫃日期"], row["終止上櫃原因"]
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{3}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError("official_delisting_date_invalid")
    terminated = actions._roc_date(day.replace("-", "/"))
    if terminated.year != year or not isinstance(reason, str) or not reason.strip():
        raise ValueError("official_delisting_row_invalid")
    if signal < terminated <= target:
        return {"version": "official-tpex-delisted-v1", "symbol": symbol, "termination_date": str(terminated),
                "reason": reason.strip(), "sources": [source], "reports": [raw]}
    return None


def collect_otc_delisting(provider, symbol, *, signal_date, target_date):
    if not symbol.endswith(".TWO") or signal_date >= target_date:
        return None
    hits = []
    for year in range(signal_date.year, target_date.year + 1):
        params = {"date": str(year), "response": "json"}
        raw, source = provider.capture_tpex_report(TPEX_DELISTED, params)
        proof = _delisting_from_report(raw, source, symbol, signal_date, target_date, year)
        if proof:
            if not _report_matches(raw, source, "www.tpex.org.tw", TPEX_DELISTED, params):
                raise ValueError("official_delisting_snapshot_mismatch")
            hits.append(proof)
    return hits[0] if len(hits) == 1 else None


def matches_delisting(proof, *, symbol, signal_date, target_date):
    if not isinstance(proof, dict) or not symbol.endswith(".TWO") or signal_date is None or target_date is None:
        return False
    try:
        raw, = proof["reports"]
        source, = proof["sources"]
        terminated = date.fromisoformat(proof["termination_date"])
        params = {"date": str(terminated.year), "response": "json"}
        return (signal_date < terminated <= target_date
                and _report_matches(raw, source, "www.tpex.org.tw", TPEX_DELISTED, params)
                and _delisting_from_report(raw, source, symbol, signal_date, target_date, terminated.year) == proof)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return False


def _parse_tpex_cmode_halt(provider, symbol, target):
    if not symbol.endswith(".TWO"):
        return None
    expected_date = f"{target.year - 1911:03d}{target:%m%d}"
    code = symbol.removesuffix(".TWO")
    lookup = getattr(provider, "lookup_archived_tpex_cmode", None)
    archived = lookup(target) if lookup else None

    def suspension(report, source):
        if not isinstance(report, list) or any(not isinstance(row, dict) for row in report):
            raise ValueError("official_cmode_report_invalid")
        own = [row for row in report if row.get("SecuritiesCompanyCode") == code and row.get("Date") == expected_date]
        if len(own) == 1 and own[0].get("SuspensionOfTrading") == "Ｙ":
            return {"version": VERSION, "symbol": symbol, "target_date": str(target),
                    "event_type": "tpex_cmode_suspension", "sources": [source], "reports": [report]}
        return None

    if archived is not None and (proof := suspension(*archived)):
        return proof
    report, source = provider.capture_tpex_report(TPEX_CMODE_PATH, {})
    proof = suspension(report, source)
    if proof or archived is not None or any(row.get("Date") == expected_date for row in report):
        return proof
    own = [row for row in report if row.get("SecuritiesCompanyCode") == code]
    if len(own) == 1 and own[0].get("SuspensionOfTrading") == "Ｙ":
        day = own[0].get("Date")
        if isinstance(day, str) and re.fullmatch(r"[0-9]{7}", day) and actions._roc_date(day) > target:
            raise HistoricalCmodeUnavailable(HISTORICAL_CMODE_UNAVAILABLE)
    return None


def _parse_historical_halt(provider, symbol, target):
    code = symbol.split(".")[0]
    stop_day, stop_time, resume_day, resume_time = (
        "暫停交易日期", "暫停交易時間", "恢復交易日期", "恢復交易時間")
    times = (stop_day, stop_time, resume_day, resume_time)
    if symbol.endswith(".TW"):
        params = {"response": "json", "startDate": (target - timedelta(days=365)).strftime("%Y%m%d"),
                  "endDate": target.strftime("%Y%m%d"), "stockNo": code, "selectType": "ALL"}
        report, proof = provider.capture_twse_report(TWSE_HALT, params)
        if report.get("stat") != "OK" or any(report.get("params", {}).get(k) != v for k, v in params.items()):
            if report.get("stat") == "很抱歉，沒有符合條件的資料!" and report.get("data") in (None, []):
                return None
            raise ValueError("official_halt_report_scope_invalid")
        rows = _report_rows(report, ("證券代號", *times))
        transitions = [(r[stop_day], r[stop_time], r[resume_day], r[resume_time])
                       for r in rows if str(r["證券代號"]).strip() == code]
    elif symbol.endswith(".TWO"):
        params = {"date": str(target.year), "cate": "1"}
        report, proof = provider.capture_tpex_report(TPEX_HALT, params)
        tables = report.get("tables", [])
        if (report.get("stat") != "ok" or report.get("date") != params["date"]
                or len(tables) != 1 or tables[0].get("date") != params["date"]
                or tables[0].get("totalCount") != len(tables[0].get("data", []))):
            raise ValueError("official_halt_report_scope_invalid")
        rows = _report_rows(tables[0], ("有價證券代號", "有價證券類別", *times))
        own = [r for r in rows if r["有價證券類別"] == "上櫃股票" and str(r["有價證券代號"]).strip() == code]
        # OTC reports publish starts and resumptions as separate rows.
        changes = sorted((actions._roc_date(r[day]), time.fromisoformat(str(r[hh]).zfill(5)), day)
                         for r in own for day, hh in ((stop_day, stop_time), (resume_day, resume_time))
                         if r[day] not in ("-", "", None))
        pending = None
        transitions = []
        for day, hh, kind in changes:
            if kind == stop_day:
                pending = (day, hh) if pending is None else None
            elif pending is not None:
                transitions.append((*pending, day, hh))
                pending = None
    else:
        return None
    hits = []
    for start, start_at, resume, resume_at in transitions:
        if start in ("-", "", None) or resume in ("-", "", None):
            continue
        start = start if not isinstance(start, str) else actions._roc_date(start)
        resume = resume if not isinstance(resume, str) else actions._roc_date(resume)
        start_at = time.fromisoformat(str(start_at).zfill(5))
        resume_at = time.fromisoformat(str(resume_at).zfill(5))
        if ((start, start_at) <= (target, time(9)) and (resume, resume_at) > (target, time(13, 30))):
            hits.append((start, start_at, resume, resume_at))
    if len(hits) != 1:
        return None
    start, start_at, resume, resume_at = hits[0]
    return {"version": VERSION, "symbol": symbol, "target_date": str(target), "halt_start": str(start),
            "halt_time": str(start_at), "resume_date": str(resume), "resume_time": str(resume_at),
            "event_type": "exchange_halt", "sources": [proof]}


def collect_target_suspension(provider, symbol, target):
    from types import SimpleNamespace
    reports = []
    def capture(method, path, params):
        payload, source = getattr(provider, method)(path, params)
        reports.append(payload)
        return payload, source
    replay = SimpleNamespace(capture_twse_report=lambda p,q: capture("capture_twse_report",p,q),
                             capture_tpex_report=lambda p,q: capture("capture_tpex_report",p,q))
    from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
    from ai_stock_sentinel.daily_radar.work_queue import LostLease

    error = retryable_error = None
    for parser in (_parse_suspension, _parse_historical_halt):
        reports.clear()
        try:
            event = parser(replay, symbol, target)
        except LostLease:
            raise
        except (SourceDependencyBusy, ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            error = exc
            if isinstance(exc, OSError) or getattr(exc, "retryable", False):
                retryable_error = exc
            continue
        if event:
            return event | {"reports": reports}
    if symbol.endswith(".TWO"):
        # This parser can read either the archive or the live report. Keep only the one it proved.
        try:
            if event := _parse_tpex_cmode_halt(provider, symbol, target):
                return event
        except HistoricalCmodeUnavailable:
            # A dated report may still prove the halt after a transient transport failure.
            if retryable_error:
                raise retryable_error
            raise
    if error:
        raise error
    return None


def _report_matches(raw, source, host, path, params):
    from ai_stock_sentinel.daily_radar.terminal_integrity import _source
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    if not _source(source) or fingerprint(raw) != source["snapshot_sha256"]:
        return False
    url = urlsplit(source["source_url"])
    covering = path == rights.REDUCTION and host == "www.twse.com.tw" and source.get("requested_subrange") == params
    return (url.netloc == host and url.path == path and not url.fragment
            and (covering or sorted(parse_qsl(url.query, keep_blank_values=True)) == sorted(params.items())))


def matches(proof, *, symbol, target):
    from types import SimpleNamespace
    if not isinstance(proof, dict) or target is None:
        return False
    try:
        reports, sources = proof["reports"], proof["sources"]
        if not isinstance(reports, list) or not isinstance(sources, list) or len(reports) != len(sources):
            return False
        items = iter(zip(reports,sources))
        def read(host,path,params):
            raw, source = next(items)
            if not _report_matches(raw, source, host, path, params):
                raise ValueError("suspension_report_mismatch")
            return raw, source
        replay = SimpleNamespace(capture_twse_report=lambda p,q: read("www.twse.com.tw",p,q),
                                 capture_tpex_report=lambda p,q: read("www.tpex.org.tw",p,q))
        parser = {"exchange_halt": _parse_historical_halt, "tpex_cmode_suspension": _parse_tpex_cmode_halt}.get(
            proof.get("event_type"), _parse_suspension)
        expected = parser(replay, symbol, target)
        return expected is not None and next(items,None) is None and expected | {"reports":reports} == proof
    except (KeyError, ValueError, TypeError, StopIteration, AttributeError, IndexError, OverflowError):
        return False


def expected_target(calendar, signal, window, cutoff):
    if calendar is None or cutoff is None or window < 1 or signal not in calendar.sessions:
        return None
    days = [day for day in calendar.sessions if signal < day <= cutoff]
    return days[window-1] if len(days) >= window else None


def proven_suspension(official, symbol, target):
    from ai_stock_sentinel.daily_radar.price_acceptance import has_trade
    return not has_trade(official.stock, target) and matches(official.target_suspension, symbol=symbol, target=target)


def suspended_outcome(row, candidate, days, official):
    if (row.get('skip_reason') not in {'missing_future_price','missing_benchmark'}
            or not proven_suspension(official, candidate['symbol'], days[-1])):
        return None
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    return bind_validation_input(candidate,row|{'status':'skipped','skip_reason':REASON,'target_date':str(days[-1]),
        'outcome':{'expected_target_date':str(days[-1]),KEY:official.target_suspension}})


def historical_cmode_outcome(row, candidate, days, official, reason):
    from ai_stock_sentinel.daily_radar.price_acceptance import refused_prices
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input

    if (reason != "official_validation_price_missing" or not getattr(official, "cmode_historical_unavailable", False)
            or row.get("skip_reason") not in {"missing_future_price", "missing_benchmark"}):
        return None
    # The later receipt is a collection observation, never evidence for this window.
    refused = refused_prices(row | {"target_date": str(days[-1])}, HISTORICAL_CMODE_UNAVAILABLE)
    return bind_validation_input(candidate, refused)


def matches_no_trade(proof, *, symbol, target):
    from ai_stock_sentinel.calibration.research_prices import STOCK_URL, TPEX_STOCK_PATH, stock_session_exceptions

    if (not isinstance(proof, dict) or not isinstance(target, date) or proof.get("version") != NO_TRADE_VERSION
            or proof.get("symbol") != symbol or proof.get("target_date") != str(target)):
        return False
    try:
        report, source = proof["report"], proof["source"]
        first = target.replace(day=1)
        code = symbol.split(".")[0]
        if symbol.endswith(".TW"):
            host, path = "www.twse.com.tw", urlsplit(STOCK_URL).path
            params = {"response": "json", "date": first.strftime("%Y%m%d"), "stockNo": code}
        elif symbol.endswith(".TWO"):
            host, path = "www.tpex.org.tw", TPEX_STOCK_PATH
            params = {"response": "json", "date": first.strftime("%Y/%m/%d"), "code": code}
        else:
            return False
        if not _report_matches(report, source, host, path, params):
            return False
        _, no_trade = stock_session_exceptions(symbol, first, report)
        return target in no_trade
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return False


def _no_trade_proof(official, symbol, target):
    from ai_stock_sentinel.daily_radar.price_acceptance import has_trade

    source = getattr(official, "no_trade_dates", {}).get(str(target))
    if (not source or str(target) in official.partial_stock_dates or has_trade(official.stock, target)):
        return None
    proof = {"version": NO_TRADE_VERSION, "symbol": symbol, "target_date": str(target),
             "source": source, "report": official.no_trade_reports.get(source.get("source_url"))}
    return proof if matches_no_trade(proof, symbol=symbol, target=target) else None


def entry_event(official, symbol, entry):
    from ai_stock_sentinel.daily_radar.price_acceptance import has_trade
    if has_trade(official.stock, entry) or str(entry) in official.partial_stock_dates:
        return None
    proof = official.entry_suspensions.get(str(entry))
    if matches(proof, symbol=symbol, target=entry):
        return ENTRY_SUSPENDED_REASON, ENTRY_SUSPENDED_KEY, proof
    if str(entry) not in official.entry_suspension_errors and (proof := _no_trade_proof(official, symbol, entry)):
        return ENTRY_NO_TRADE_REASON, ENTRY_NO_TRADE_KEY, proof
    return None


def no_trade_outcome(row, candidate, days, official, *, check_entry=False):
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input

    if row.get("skip_reason") not in {"missing_future_price", "missing_benchmark"}:
        return None
    target = days[-1]
    if (check_entry and len(days) == row["window_days"] + 1 and target <= parse_date(row["evaluation_as_of_date"])
            and (event := entry_event(official, candidate["symbol"], days[1]))):
        reason, key, proof = event
        return bind_validation_input(candidate, row | {
            "status": "skipped", "skip_reason": reason, "target_date": str(target),
            "outcome": {"return_basis": "next_open", "price_basis": "unadjusted_price",
                        "expected_target_date": str(target), "entry_date": str(days[1]), key: proof}})
    proof = _no_trade_proof(official, candidate["symbol"], target)
    if proof is None:
        return None
    return bind_validation_input(candidate, row | {
        "status": "skipped", "skip_reason": NO_TRADE_REASON, "target_date": str(target),
        "outcome": {"expected_target_date": str(target), NO_TRADE_KEY: proof},
    })


def _proven_delisting(official, symbol, signal, target):
    from ai_stock_sentinel.daily_radar.price_acceptance import has_trade
    proof = getattr(official, "target_delisting", None)
    return (proof is not None and not has_trade(official.stock, target) and str(target) not in official.partial_stock_dates
            and matches_delisting(proof, symbol=symbol, signal_date=signal, target_date=target))


def vendor_price_targets(windows, by_target, symbol, accept_prices):
    # Several signals can share a target. Keep the fetch if any of them still
    # needs vendor inputs, including for a competing corporate-action review.
    open_targets = {day for day, evidence in by_target.items()
                    if not proven_suspension(evidence, symbol, day) and not _no_trade_proof(evidence, symbol, day)}
    needed = set()
    for candidate, days in windows:
        target = days[-1]
        if target not in open_targets or target in needed:
            continue
        evidence = by_target[target]
        if (_proven_delisting(evidence, symbol, days[0], target)
                and accept_prices(candidate, days, [], evidence).reason == "official_validation_price_missing"):
            continue
        needed.add(target)
    return needed


def delisted_outcome(row, candidate, days, official, reason):
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    target = days[-1]
    if (reason != "official_validation_price_missing" or row.get("skip_reason") not in {"missing_future_price", "missing_benchmark"}
            or not _proven_delisting(official, candidate["symbol"], days[0], target)):
        return None
    return bind_validation_input(candidate, row | {"status": "skipped", "skip_reason": "trading_terminated_in_window",
        "target_date": str(target), "outcome": {"expected_target_date": str(target), DELISTING_KEY: official.target_delisting}})


CONFLICT = "validated_return_conflicts_with_suspension"


def suspension_conflicts(existing, incoming, *, calendar, symbol):
    """A preserved result and new evidence disagree about the exact target."""
    from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_EVIDENCE, verify_price_lock
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION

    if (existing is None or (existing.skip_reason != REASON and incoming.get("skip_reason") != REASON)
            or existing.target_date != parse_date(incoming.get("target_date"))):
        return False
    signal = parse_date(incoming["signal_date"])
    cutoff = parse_date(incoming.get("evaluation_as_of_date"))
    target = expected_target(calendar, signal, incoming["window_days"], cutoff)
    if target is None or existing.target_date != target:
        return False
    if incoming.get("status") == "skipped" and incoming.get("skip_reason") == REASON:
        return existing.status == "validated" and matches(incoming["outcome"].get(KEY), symbol=symbol, target=target)
    if (existing.status != "skipped" or existing.skip_reason != REASON or incoming.get("status") != "validated"
            or not matches((existing.outcome or {}).get(KEY), symbol=symbol, target=target)):
        return False
    basis = "next_open" if incoming["validation_version"] == RESEARCH_VALIDATION_VERSION else "signal_close"
    if (incoming.get("outcome") or {}).get(PRICE_EVIDENCE):
        verify_price_lock(incoming, symbol=symbol, basis=basis)
        return True
    from ai_stock_sentinel.daily_radar.window_identity import window_error
    sessions = [day for day in calendar.sessions if signal < day <= target]
    return window_error(incoming, signal=signal, sessions=sessions, basis=basis) is None
