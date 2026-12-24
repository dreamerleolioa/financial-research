"""Versioned next-open price research, isolated from legacy close-based results."""
from dataclasses import replace
from collections import Counter
from collections.abc import Collection
from datetime import date
from decimal import Decimal
from math import isclose
from collections import defaultdict
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased
from ai_stock_sentinel.calibration.research_prices import ResearchSourceError
from ai_stock_sentinel.calibration import twse_rights_recovery as rights
from ai_stock_sentinel.calibration import official_corporate_actions as corporate_actions
from ai_stock_sentinel.calibration.repository import load_benchmark_calendar_from_prepared_market_context
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult, DailyRadarCandidate, DailyRadarRun
from ai_stock_sentinel.taiwan_symbols import taiwan_stock_symbol_predicate
from ai_stock_sentinel.daily_radar.observation_validation import canonical_radar_run_ids

from ai_stock_sentinel.calibration.forward_validation import (
    candidate_key, merge_price_series, number, ordered_positive_values, parse_date,
    pct_return, TERMINAL_FORWARD_VALIDATION_SKIP_REASONS,
)
from ai_stock_sentinel.calibration.forward_validation_planning import FORWARD_PRICE_FETCH_BATCH_SIZE
from ai_stock_sentinel.daily_radar.forward_validation import (
    _mapping, default_due_start_date, exclude_persisted_daily_radar_windows,
    forward_validation_candidates_from_runs, persisted_forward_validation_outcomes,
    load_benchmark_prices_from_prepared_market_context,
    validate_forward_validation_benchmark,
)
from ai_stock_sentinel.daily_radar.price_acceptance import (
    AcceptedPrices, accept_next_open_prices, lock_reviewed_next_open, refused_prices,
    _quote, quotes_match, vendor_missing_suffix_length,
)
from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
from ai_stock_sentinel.daily_radar.trading_status import ENTRY_REASONS, NO_TRADE_REASON
from ai_stock_sentinel.daily_radar.work_queue import LostLease


RESEARCH_VALIDATION_VERSION = rights.RESEARCH_VERSION
RESEARCH_PRICE_BASIS = "unadjusted_price"
RESEARCH_COSTS = (0.0, 0.5, 1.0)
RESEARCH_TERMINAL_REASONS = TERMINAL_FORWARD_VALIDATION_SKIP_REASONS | {
    "stock_split_in_window", "candidate_price_date_missing", "future_candidate_price", NO_TRADE_REASON,
} | corporate_actions.TERMINAL_REASONS | ENTRY_REASONS
RESEARCH_RESUME_BATCH_SIZE = 512
RESEARCH_RESUME_VERSIONS = ("daily-radar-next-open-price-v1", RESEARCH_VALIDATION_VERSION)


def _candidate_price_date_reason(candidate, signal):
    observed = parse_date((candidate.get("data_dates") or {}).get("ohlcv"))
    if observed is None:
        return "candidate_price_date_missing"
    if observed < signal:
        return "stale_candidate_price"
    if observed > signal:
        return "future_candidate_price"
    return None


def _retry_calendar(session, request, as_of_date):
    if request.market != "TW" or request.benchmark_symbol != "TAIEX":
        return None
    from ai_stock_sentinel.daily_radar.trading_calendar import CalendarEvidenceIndex, stored_calendars
    return CalendarEvidenceIndex(stored_calendars(session, as_of_date=as_of_date)).latest()


def _retryable_windows_query(request, as_of_date, *, calendar=None):
    """Retire a legacy hint once v2 owns the same candidate/window identity."""
    end_date = min(request.end_date or as_of_date, as_of_date)
    current = aliased(DailyRadarForwardValidationResult)
    current_exists = select(current.id).where(
        current.candidate_id == DailyRadarForwardValidationResult.candidate_id,
        current.window_days == DailyRadarForwardValidationResult.window_days,
        current.validation_version == RESEARCH_VALIDATION_VERSION,
        current.signal_date == DailyRadarForwardValidationResult.signal_date,
        current.benchmark_symbol == DailyRadarForwardValidationResult.benchmark_symbol,
        or_(and_(current.status == "validated", current.target_date <= as_of_date),
            and_(current.status == "skipped", or_(current.evaluation_as_of_date.is_(None),
                                                 current.evaluation_as_of_date <= as_of_date))),
    ).correlate(DailyRadarForwardValidationResult).exists()
    query = select(DailyRadarForwardValidationResult.candidate_id,
                   DailyRadarForwardValidationResult.window_days).join(
        DailyRadarCandidate, DailyRadarCandidate.id == DailyRadarForwardValidationResult.candidate_id
    ).join(DailyRadarRun, DailyRadarRun.id == DailyRadarCandidate.run_id).where(
        DailyRadarForwardValidationResult.validation_version.in_(RESEARCH_RESUME_VERSIONS),
        or_(DailyRadarForwardValidationResult.validation_version == RESEARCH_VALIDATION_VERSION,
            ~current_exists),
        DailyRadarForwardValidationResult.status == "skipped",
        DailyRadarForwardValidationResult.skip_reason.not_in(RESEARCH_TERMINAL_REASONS),
        DailyRadarForwardValidationResult.window_days.in_(ordered_positive_values(request.windows)),
        DailyRadarForwardValidationResult.signal_date <= end_date,
        DailyRadarRun.market == request.market,
        DailyRadarRun.id.in_(canonical_radar_run_ids(market=request.market, end_date=end_date)),
        DailyRadarForwardValidationResult.benchmark_symbol == request.benchmark_symbol,
        DailyRadarForwardValidationResult.signal_date == DailyRadarRun.run_date,
        or_(DailyRadarCandidate.selection_status == "selected",
            (DailyRadarCandidate.selection_status == "shadow") & (DailyRadarCandidate.shadow_cohort == "comparable")),
        taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol) if request.market == "TW" else True,
    )
    if request.start_date is not None:
        query = query.where(DailyRadarForwardValidationResult.signal_date >= request.start_date)
    if request.conflict_recovery_symbols is not None:
        # A later retry of the same conflict does not change the historical price window.
        return query.where(
            DailyRadarCandidate.symbol.in_(request.conflict_recovery_symbols),
            DailyRadarForwardValidationResult.signal_date == request.start_date,
            DailyRadarForwardValidationResult.validation_version == RESEARCH_VALIDATION_VERSION,
            DailyRadarForwardValidationResult.skip_reason == rights.CONFLICT_REASON,
            DailyRadarForwardValidationResult.evaluation_as_of_date >= as_of_date,
            DailyRadarForwardValidationResult.outcome["expected_target_date"].as_string()
            == as_of_date.isoformat(),
        )
    query = query.where(or_(DailyRadarForwardValidationResult.evaluation_as_of_date.is_(None),
                           DailyRadarForwardValidationResult.evaluation_as_of_date <= as_of_date))
    if (calendar is not None and calendar.through >= as_of_date
            and request.market == "TW" and request.benchmark_symbol == "TAIEX"):
        sessions = [day for day in calendar.sessions if day <= as_of_date]
        # A signal on one of the last N sessions has fewer than N future
        # sessions. Keep the signal in the proof and filter before LIMIT so
        # pending observations cannot occupy the bounded recovery queue.
        immature = [and_(DailyRadarForwardValidationResult.window_days == window,
            DailyRadarForwardValidationResult.signal_date.in_(sessions[-window:]))
            for window in ordered_positive_values(request.windows)]
        if immature:
            query = query.where(~and_(DailyRadarForwardValidationResult.skip_reason == "window_not_mature",
                                      or_(*immature)))
    return query


def _index(rows):
    # Use the existing conflict-preserving merger, without its open-price fallback.
    merged = merge_price_series({"rows": rows}, {})["rows"]
    return {parse_date(row["date"]): row for row in merged}


def total_return_metrics(entry, target, cash, benchmark_return):
    total = round((target + cash - entry) / entry * 100, 4)
    return {"cash_dividend_in_window": round(float(cash), 6), "total_return_pct": total,
            "total_excess_return_vs_benchmark_pct": round(total - benchmark_return, 4)}


def _retain_replay_signal_closes(tape, candidates, calendar):
    """The repair archive freezes calculation_stock from entry, omitting the signal bar.

    Carry its close on the corresponding entry candle in the detached calculation
    copy only. Leave captured provider calls and original vendor prices intact.
    """
    following = {str(day): str(next_day) for day, next_day in zip(calendar.sessions, calendar.sessions[1:])}
    signals = defaultdict(set)
    for candidate in candidates:
        signals[candidate["symbol"]].add(candidate["record_date"])
    for symbol, dates in signals.items():
        rows = tape.repaired.get(symbol, tape.fetched.get(symbol, []))
        anchors = {following[r["date"]]: {"date": r["date"], "close": r.get("close"),
                    "price_basis": r.get("price_basis"), "ohlc_conflict_fields": r.get("ohlc_conflict_fields")}
                   for r in rows if r.get("date") in dates and r["date"] in following}
        if anchors:
            tape.repaired[symbol] = [
                r | {"stop_signal_anchor": anchors[r["date"]]} if r.get("date") in anchors else r for r in rows]


def _is_pure_cash_dividend_event(event):
    event = _mapping(event)
    return (event.get("family") == "rights" and event.get("notice") in ("息", "除息")
            and (cash := number(event.get("cash_dividend"))) is not None and cash >= 0
            and number(event.get("stock_dividend")) in (None, 0)
            and _mapping(event.get("action")).get("type") not in ("stock_distribution", "cash_rights_issue"))


def simulate_support_stop(candidate, signal, days, prices, entry, target, benchmark_return):
    """Compare to the same horizon benchmark. The stop only changes the stock leg."""
    if any(prices[d].get("stop_non_cash_action")
           or prices[d].get("corporate_action_source") == "twse_official_rights_window" for d in days):
        return {"status": "stop_basis_mismatch"}
    snapshot = _mapping(candidate.get("input_snapshot"))
    projection = _mapping(candidate.get("validation_projection"))
    close = number(_mapping(snapshot.get("ohlcv")).get("close", projection.get("close")))
    support = number(_mapping(snapshot.get("indicators")).get("support_level", projection.get("support_level")))
    if close is None or support is None or not 0 < support < close:
        return {"status": "reference_missing"}
    anchor = _mapping(snapshot.get("official_signal_anchor"))
    raw_closes = []
    first = prices[days[0]]
    bar = prices.get(signal)
    if bar is None and "stop_signal_anchor" in first:
        bar = _mapping(first["stop_signal_anchor"])
        if bar.get("date") != str(signal):
            return {"status": "stop_basis_mismatch"}
    if bar is not None:
        if bar.get("ohlc_conflict_fields") or bar.get("price_basis") not in (None, RESEARCH_PRICE_BASIS):
            return {"status": "stop_basis_mismatch"}
        raw_closes.append(number(bar.get("close")))
    if "raw_ohlcv" in anchor:
        raw_closes.append(number(_mapping(anchor.get("raw_ohlcv")).get("close")))
    if (not raw_closes or any(raw is None or round(abs(close - raw), 10) > .005 for raw in raw_closes)
            or any(prices[d].get("price_basis") != RESEARCH_PRICE_BASIS for d in days)):
        return {"status": "stop_basis_mismatch"}

    # Keep exact quote units when translating a stop. Binary subtraction can
    # otherwise miss an opening print exactly at the adjusted reference.
    active_stop = Decimal(str(support))
    if (entry_div := number(first.get("dividends"))) is not None and entry_div > 0:
        active_stop -= Decimal(str(entry_div))
    if active_stop <= 0:
        return {"status": "reference_missing"}
    earned_cash = 0.0
    minimum = entry
    exit_day, exit_price, reason = days[-1], target, "held_to_target"
    for index, day in enumerate(days):
        bar = prices[day]
        if index and (cash := number(bar.get("dividends"))):
            active_stop -= Decimal(str(cash))
            earned_cash += cash
        stop_price = float(active_stop)
        opening, low = number(bar.get("open")), number(bar.get("low"))
        if opening is not None and opening <= stop_price:
            exit_day, exit_price, reason = day, opening, "gap_below_stop"
            minimum = min(minimum, opening + earned_cash)
            break
        if low is None or low <= 0:
            return {"status": "missing_stop_simulation_bars"}
        if low <= stop_price:
            if opening is None:
                return {"status": "missing_stop_simulation_bars"}
            exit_day, exit_price, reason = day, round(stop_price, 4), "intraday_stop_hit"
            minimum = min(minimum, stop_price + earned_cash)
            break
        minimum = min(minimum, low + earned_cash)
    total = round((exit_price + earned_cash - entry) / entry * 100, 4)
    return {
        "status": "evaluated", "support_reference": support, "triggered": reason != "held_to_target",
        "exit_date": exit_day.isoformat(), "exit_price": exit_price, "exit_reason": reason,
        "earned_cash_dividend": round(earned_cash, 6), "return_pct": total,
        "price_return_pct": round((exit_price - entry) / entry * 100, 4),
        "excess_return_vs_benchmark_pct": round(total - benchmark_return, 4),
        "max_adverse_excursion_pct": min(0.0, round((minimum - entry) / entry * 100, 4)),
    }


def evaluate_research_window(candidate, *, price_series, benchmark_prices,
                             window_days, as_of_date, benchmark_symbol, trading_calendar=None, validate_signal_session=False,
                             allowed_no_trade_dates: Collection[date] = ()):
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    signal = parse_date(candidate.get("record_date"))
    base = {"candidate_id": candidate.get("candidate_id"), "symbol": candidate.get("symbol"),
            "signal_date": signal.isoformat() if signal else None, "window_days": window_days,
            "validation_version": RESEARCH_VALIDATION_VERSION, "benchmark_symbol": benchmark_symbol,
            "evaluation_as_of_date": as_of_date.isoformat()}

    def skip(reason, *, pending=False, missing_dates=(), target_date=None):
        return bind_validation_input(candidate, base | {"status": "pending" if pending else "skipped", "target_date": None,
                       "skip_reason": reason, "outcome": {"return_basis": "next_open", "price_basis": RESEARCH_PRICE_BASIS,
                       "missing_dates": [str(d) for d in missing_dates],
                       "expected_target_date": str(target_date) if target_date else None}})

    if signal is None:
        return skip("signal_date_missing")
    if signal > as_of_date:
        return skip("future_signal_date")
    if reason := _candidate_price_date_reason(candidate, signal):
        return skip(reason)
    benchmark = _index(benchmark_prices)
    calendar = sorted(day for day, row in benchmark.items()
                      if signal < day <= as_of_date and (number(row.get("close")) or 0) > 0)
    if trading_calendar is not None:
        if validate_signal_session and signal not in trading_calendar:
            return skip("non_trading_signal_date")
        calendar = sorted({day for day in trading_calendar if signal < day <= as_of_date})
    if len(calendar) < window_days:
        if signal not in benchmark:
            return skip("missing_benchmark", missing_dates=[signal])
        # Beyond a conservative calendar bound, an incomplete index history is
        # missing evidence, not proof that the observation is still immature.
        if (as_of_date - signal).days >= window_days * 2:
            return skip("missing_benchmark")
        return skip("window_not_mature", pending=True)
    sessions = calendar[:window_days]
    if any(day in allowed_no_trade_dates for day in (signal, sessions[0], sessions[-1])):
        return skip("missing_future_price", target_date=sessions[-1])
    days = [d for d in sessions if d not in allowed_no_trade_dates]
    prices = _index(price_series)
    missing_dates = [day for day in days if day not in prices]
    missing_benchmark_dates = [day for day in sessions if day not in benchmark]
    series_days = ((prices, days), (benchmark, sessions))
    if any(series.get(day, {}).get("ohlc_conflict_fields") for series, required in series_days for day in required):
        unavailable = set(missing_dates + missing_benchmark_dates)
        if signal not in benchmark:
            unavailable.add(signal)
        return skip("conflicting_price_records", missing_dates=sorted(unavailable), target_date=days[-1])
    if signal not in benchmark:
        return skip("missing_benchmark", missing_dates=[signal])
    if missing_benchmark_dates:
        return skip("missing_benchmark", missing_dates=missing_benchmark_dates, target_date=days[-1])
    if missing_dates:
        return skip("missing_future_price", missing_dates=missing_dates, target_date=days[-1])
    entry = number(prices[days[0]].get("open"))
    benchmark_entry = number(benchmark[days[0]].get("open"))
    if entry is None or entry <= 0:
        return skip("missing_entry_open")
    if benchmark_entry is None or benchmark_entry <= 0:
        return skip("missing_benchmark_entry_open")
    split_event = None
    for series, required in series_days:
        for day in required:
            row = series[day]
            if row.get("price_basis") != RESEARCH_PRICE_BASIS:
                return skip("price_basis_mismatch")
            if not row.get("price_source"):
                return skip("price_provenance_missing")
            if row.get("corporate_actions_checked") is not True:
                return skip("corporate_action_provenance_missing")
            split = number(row.get("stock_splits"))
            if split is None or number(row.get("dividends")) is None:
                return skip("corporate_action_provenance_missing")
            if split not in (0, 1):
                split_event = {"date": str(day), "ratio": split,
                    "symbol": candidate["symbol"] if series is prices else benchmark_symbol,
                    "price_source": row["price_source"], "corporate_actions_checked": True,
                    "corporate_action_source": row.get("corporate_action_source"),
                    "corporate_action_coverage": row.get("corporate_action_coverage")}
            high, low, close = (number(row.get(key)) for key in ("high", "low", "close"))
            open_ = number(row.get("open"))
            if (high is None or low is None or close is None or min(high, low, close) <= 0
                    or low > close or high < close or low > high
                    or (open_ is not None and (open_ <= 0 or not low <= open_ <= high))):
                return skip("invalid_research_ohlc")
    if split_event is not None:
        row = skip("stock_split_in_window", target_date=days[-1])
        row["outcome"].update(session_dates=[str(d) for d in sessions], split_event=split_event)
        return row
    target = prices[days[-1]]["close"]
    gross = pct_return(entry, target)
    benchmark_return = pct_return(benchmark_entry, benchmark[days[-1]]["close"])
    cash = sum(number(prices[d]["dividends"]) for d in days
               if d != days[0] or prices[d].get("corporate_action_source") != "official_reports")
    earned_cash = sum(number(prices[d]["dividends"]) for d in days[1:])
    payload = {
        "return_basis": "next_open", "price_basis": RESEARCH_PRICE_BASIS,
        "entry_date": days[0].isoformat(), "entry_price": entry,
        "target_date": days[-1].isoformat(), "target_price": target,
        "forward_return_pct": gross, "benchmark_return_pct": benchmark_return,
        "excess_return_vs_benchmark_pct": round(gross - benchmark_return, 4),
        "max_adverse_excursion_pct": min(0.0, pct_return(entry, min(prices[d]["low"] for d in days))),
        "max_favorable_excursion_pct": max(0.0, pct_return(entry, max(prices[d]["high"] for d in days))),
        "dividends_included": False,
        "cash_dividends_excluded": cash,
        **total_return_metrics(entry, target, earned_cash, benchmark_return),
        "stop_loss_simulation": simulate_support_stop(candidate, signal, days, prices, entry, target, benchmark_return),
        "price_sources": sorted({prices[d]["price_source"] for d in days}),
        "benchmark_price_sources": sorted({benchmark[d]["price_source"] for d in sessions}),
        "corporate_action_sources": sorted({prices[d].get("corporate_action_source", prices[d]["price_source"]) for d in days}),
        "recovery_provenance": [{"date": str(d), "price_source": prices[d]["price_source"],
            "corporate_action_source": prices[d]["corporate_action_source"],
            "corporate_action_coverage": {k: v for k, v in (prices[d].get("corporate_action_coverage") or {}).items()
                                          if k not in {"events", "covered_dates"}}}
            for d in days if prices[d].get("corporate_action_source")],
        "cost_model": "assumed_total_cost_percentage_points",
        "cost_scenarios": {format(cost, "g"): {
            "assumed_cost_pct": cost, "net_return_pct": round(gross - cost, 4),
            "net_excess_return_pct": round(gross - cost - benchmark_return, 4),
        } for cost in RESEARCH_COSTS},
    }
    from ai_stock_sentinel.daily_radar.window_identity import bind_window
    return bind_window(bind_validation_input(candidate, base | {"status": "validated", "target_date": days[-1].isoformat(),
                   "skip_reason": None, "outcome": payload}), sessions, 'next_open')


def _recover_rights_window(candidate, row, yahoo, marked, benchmark, calendar, *, as_of_date, scoped, provider,
                           reviewed=False, later_sessions=()):
    symbol = candidate["symbol"]
    signal = parse_date(candidate["record_date"])
    window = row["window_days"]
    sessions = [day for day in calendar if signal < day <= as_of_date][:window]
    target = as_of_date if scoped else parse_date(row["outcome"].get("expected_target_date"))
    capture = getattr(provider, "capture_twse_report", None)
    load_history = getattr(provider, "official_research_history", None)
    if len(sessions) != window or sessions[-1] != target or not callable(capture) or not callable(load_history):
        return None
    dates = {day.isoformat() for day in sessions}
    flags = {r["date"] for r in marked if r["date"] in dates and r.get("ohlc_conflict_fields")}
    if not scoped and not flags:
        return None
    try:
        verifier = rights.verify_reviewed_window if reviewed else rights.recover_window
        options = {"later_sessions": later_sessions} if reviewed and later_sessions else {}
        prices, index, evidence = verifier(
            symbol, signal, sessions, yahoo_rows=yahoo, benchmark_rows=benchmark,
            flagged_dates=flags, capture=capture, load_history=load_history, **options,
        )
        result = evaluate_research_window(
            candidate, price_series=prices, benchmark_prices=index, window_days=window,
            as_of_date=as_of_date, benchmark_symbol="TAIEX", trading_calendar=sessions,
        )
        if result["status"] != "validated":
            raise ValueError("twse_rights_window_evaluation_failed")
    except (SourceDependencyBusy, LostLease):
        raise
    except Exception as exc:
        reason = str(exc)
        provider.diagnostics.append({
            "symbol": symbol, "stage": rights.PROVENANCE_KEY, "target_date": target.isoformat(),
            "error_type": type(exc).__name__,
            "reason": reason if reason.startswith(("twse_rights_", "research_", "official_research_"))
            else type(exc).__name__,
        })
        return None
    result["outcome"][rights.PROVENANCE_KEY] = evidence
    return result


def _classify_corporate_action(row, yahoo, marked, benchmark, *, as_of_date, provider):
    target = parse_date(row["outcome"].get("expected_target_date"))
    signal = parse_date(row["signal_date"])
    if target is None or not yahoo:
        return None
    symbol = row["symbol"]
    try:
        proof = corporate_actions.prove_window(
            symbol, signal, row["window_days"], as_of_date, yahoo_rows=yahoo, benchmark_rows=benchmark,
            marked_rows=marked, provider=provider,
        )
    except (SourceDependencyBusy, LostLease):
        raise
    except Exception as exc:
        # An unavailable, incomplete or contradictory report preserves the original gap.
        reason = str(exc)
        getattr(provider, "diagnostics", []).append({
            "symbol": symbol, "stage": corporate_actions.PROVENANCE_KEY, "target_date": str(target),
            "error_type": type(exc).__name__,
            "reason": reason if reason.startswith(("official_", "twse_rights_", "research_"))
            else type(exc).__name__,
        })
        return None
    if proof is None:
        return None
    reason, evidence = proof
    verified_target = evidence["session_dates"][-1]
    if verified_target != str(target):
        evidence["prior_expected_target_date"] = str(target)
    if row["outcome"].get("missing_dates"):
        evidence["prior_missing_dates"] = row["outcome"]["missing_dates"]
    return row | {"skip_reason": reason, "target_date": verified_target, "outcome": row["outcome"] | {
        "expected_target_date": verified_target,
        "missing_dates": [],
        corporate_actions.PROVENANCE_KEY: evidence,
    }}


def _distribution_matches_monthly(event, notice, terms, *, has_companions):
    if notice["family"] != "rights" or notice.get("notice") not in {"權", "權息", "除權", "除權息"}:
        return False
    if "previous_close" in notice:
        previous, recovered = number(notice["previous_close"]), number(event.get("previous_close"))
        if previous is None or recovered is None or not isclose(previous, recovered, rel_tol=0, abs_tol=0.005):
            return False
    effective = event["effective_date"]
    if not has_companions and effective not in terms:
        return True
    main = terms.get(effective) or {}
    free, cash = number(main.get("free_shares_per_thousand")), number(main.get("cash_per_share", 0))
    ratio, recovered_cash = number(event.get("share_ratio")), number(event.get("cash_per_share"))
    return (main.get("kind") == "stock_distribution"
            and (not (has_companions or "symbol" in main) or main.get("symbol") == event["symbol"])
            and (not (has_companions or "date" in main) or main.get("date") == effective)
            and None not in (free, cash, ratio, recovered_cash)
            and isclose(1 + free / 1000, ratio, rel_tol=1e-7, abs_tol=1e-7)
            and isclose(cash, recovered_cash, rel_tol=1e-7, abs_tol=1e-7))


def _reduction_matches_monthly(event, notice):
    # Only legacy cash reductions can have a date-only monthly inventory.
    return (notice.get("family") == "reduction" and notice["effective_date"] == event["effective_date"]
            and notice.get("start_date", event["halt_start"]) == event["halt_start"]
            and (notice.get("action") == event or ("action" not in notice and event["type"] == "cash_reduction")))


def _recovery_matches_official_events(outcome, events, days, *, rights_terms=None):
    from ai_stock_sentinel.daily_radar.terminal_integrity import (
        _source, valid_companion_cash_dividends, valid_companion_cash_issues,
    )

    scope = {str(day) for day in days[1:]}
    notices = [e for e in events or () if e["effective_date"] in scope]
    payload = outcome["outcome"]
    if rights.PROVENANCE_KEY in payload:
        event = payload[rights.PROVENANCE_KEY]["event"]
        if "entry_rights_notice" in event:
            from ai_stock_sentinel.daily_radar.next_open_action_scope import entry_and_issue_match
            from ai_stock_sentinel.daily_radar.signal_action_evidence import window_events

            notices = window_events(events, list(map(str, days)))
            issue_terms = (rights_terms or {}).get(event["ex_date"]) or {}
            return (entry_and_issue_match(notices, event, str(days[1]))
                    and issue_terms.get("kind") == "cash_rights_issue"
                    and issue_terms.get("date") == event["ex_date"] and issue_terms.get("symbol") == event["symbol"]
                    and all(issue_terms.get(k) == event[k] for k in ("subscription_price", "subscription_shares_per_thousand"))
                    and all((issue_terms.get("source") or {}).get(k) == event[k] for k in ("snapshot_sha256", "source_url")))
        material = [(e["family"], e["effective_date"]) for e in notices
                    if not (e["family"] == "rights" and e.get("cash_dividend"))]
        return material == [("rights", event["ex_date"])]
    proof = payload.get(corporate_actions.PROVENANCE_KEY)
    if not proof:
        return False
    event = proof["event"]
    effective = event["effective_date"]
    reason, symbol = outcome.get("skip_reason"), outcome["symbol"]
    reduction = reason in corporate_actions.REDUCTION_TYPES
    if reduction and (not corporate_actions.valid_reduction_event(event, reason)
                      or event.get("symbol") != symbol or event.get("halt_start") not in scope
                      or effective not in scope or event["halt_start"] >= effective):
        return False
    if (not valid_companion_cash_issues(proof, reason, symbol, scope, effective)
            or not valid_companion_cash_dividends(proof, reason, symbol, scope, effective, proof.get("halt_dates"))):
        return False
    companions = proof.get("companion_cash_issues", [])
    if dividends := proof.get("companion_cash_dividends"):
        signal, target = str(days[0]), str(days[-1])
        notices = [e for e in events or () if signal < e["effective_date"]
                   and e.get("start_date", e["effective_date"]) <= target]
        monthly = {e["effective_date"]: e for e in notices}
        if (not reduction or len(monthly) != len(notices)
                or monthly.keys() != {effective, *(d["effective_date"] for d in dividends)}):
            return False
        if not _reduction_matches_monthly(event, monthly[effective]):
            return False
        for dividend in dividends:
            notice = monthly[dividend["effective_date"]]
            previous, cash = number(notice.get("previous_close")), number(notice.get("cash_dividend"))
            if (notice.get("family") != "rights" or notice.get("notice") != "息"
                    or previous is None or previous <= 0 or cash is None or cash <= 0
                    or not isclose(previous, number(dividend["previous_close"]), rel_tol=0, abs_tol=0.005)
                    or not isclose(cash, number(dividend["cash_per_share"]), rel_tol=0, abs_tol=1e-7)):
                return False
        return True
    if event["type"] != "stock_distribution":
        return reduction and not companions and len(notices) == 1 and _reduction_matches_monthly(event, notices[0])
    monthly = {e["effective_date"]: e for e in notices}
    if len(monthly) != len(notices) or monthly.keys() != {effective, *(c["effective_date"] for c in companions)}:
        return False
    rights_terms = rights_terms or {}
    if not _distribution_matches_monthly(event, monthly[effective], rights_terms, has_companions=bool(companions)):
        return False
    for issue in companions:
        day = issue["effective_date"]
        notice, terms = monthly[day], rights_terms.get(day) or {}
        previous = number(notice.get("previous_close"))
        source, collected = terms.get("source"), issue["source"]
        if (notice["family"] != "rights" or notice.get("notice") != "權" or terms.get("kind") != "cash_rights_issue"
                or terms.get("date") != day or terms.get("symbol") != event["symbol"]
                or previous is None or previous <= 0
                or not isclose(previous, number(issue["previous_close"]), rel_tol=0, abs_tol=0.005)
                or any(number(terms.get(k)) != number(issue[k]) for k in
                       ("subscription_price", "subscription_shares_per_thousand"))
                or not _source(source) or source["source_url"] != collected["source_url"]
                or source["snapshot_sha256"] != collected["snapshot_sha256"]):
            return False
    return True


def _next_open_window_events(official, dates):
    from ai_stock_sentinel.daily_radar.signal_action_evidence import window_events

    events = window_events(official.events, dates)
    if official.event_coverage is None and len(events) == 1:
        event, = events
        day = event["effective_date"]
        # Older snapshots can identify a rights date without identifying the action.
        if (event["family"] == "rights" and day in dates[1:] and not event.get("notice") and not event.get("action")
                and day not in official.rights_terms and day not in official.unavailable_terms):
            return []
    return events


def _next_open_action_settleable(official, dates, symbol):
    from ai_stock_sentinel.daily_radar.rights_terms import supported_cash_issue_window
    from ai_stock_sentinel.daily_radar.signal_action_evidence import reduction_with_cash_dividends

    if supported_cash_issue_window(official.events, dates[0], dates[-1],
                                   lambda event: official.rights_terms.get(event["effective_date"])):
        return True
    events = _next_open_window_events(official, dates)
    if not events:
        return True
    effective_dates = {event["effective_date"] for event in events}
    if not effective_dates.issubset(dates[1:]) or len(effective_dates) != len(events):
        return False
    if len(events) == 1:
        event, = events
        day = event["effective_date"]
        terms = official.rights_terms.get(day) or {}
        return event["family"] == "reduction" or (event["family"] == "rights" and (
            (event.get("action") or {}).get("type") == "stock_distribution"
            or terms.get("kind") == "stock_distribution" or day in official.unavailable_terms
        ))
    if not symbol.endswith(".TW"):
        return False
    if reduction_with_cash_dividends(events, symbol):
        return True
    distributions = 0
    pending = False
    for event in events:
        day, notice = event["effective_date"], event.get("notice")
        if event["family"] != "rights" or notice not in {"權", "權息"}:
            return False
        kind = (official.rights_terms.get(day) or {}).get("kind")
        if kind == "stock_distribution":
            distributions += 1
        elif kind is None and day in official.unavailable_terms:
            pending = True
        elif kind != "cash_rights_issue" or notice != "權":
            return False
    return distributions == 1 or (pending and distributions == 0)


def _action_waits_for_vendor_prices(official, days, yahoo, benchmark, *, symbol, source_unavailable):
    from ai_stock_sentinel.daily_radar.price_acceptance import vendor_missing_suffix_length, vendor_suffix_missing

    dates = list(map(str, days))
    if not _next_open_action_settleable(official, dates, symbol):
        return False
    events = _next_open_window_events(official, dates)
    if not events:
        return source_unavailable and (not yahoo or not benchmark)
    event = next((e for e in events if e["family"] == "reduction"), None)
    if event is not None:
        if halt_start := (event.get("action") or {}).get("halt_start"):
            stock_dates = [d for d in dates if not halt_start <= d < event["effective_date"]]
            stock_gap = vendor_missing_suffix_length(yahoo, stock_dates)
            index_gap = vendor_missing_suffix_length(benchmark, dates)
            return stock_gap is not None and index_gap is not None and (stock_gap > 0 or index_gap > 0)
    return vendor_suffix_missing(yahoo, dates) or vendor_suffix_missing(benchmark, dates)


def _evaluate_locked_next_open(candidate, days, *, yahoo, benchmark, official, provider,
                               as_of_date, benchmark_symbol, calendar, price_source_unavailable=False):
    from ai_stock_sentinel.calibration.research_prices import _mark_conflicts
    from ai_stock_sentinel.daily_radar.next_open_history_repair import _Tape, _verify_after
    from ai_stock_sentinel.daily_radar.next_open_official_repair import collect_window
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input

    diagnostics = getattr(provider, 'diagnostics', [])
    event_diagnostics_start = len(diagnostics)
    from ai_stock_sentinel.daily_radar.price_acceptance import VENDOR_UNAVAILABLE
    accepted = accept_next_open_prices(candidate, days, yahoo, official)
    entry_date = str(days[1])
    entering = [e for e in official.events or () if e["effective_date"] == entry_date and e["family"] == "rights"]
    held = [e for e in _next_open_window_events(official, list(map(str, days))) if e not in entering]
    entry_then_issue = (candidate["symbol"].endswith(".TW") and len(entering) == len(held) == 1
                        and held[0]["family"] == "rights" and held[0].get("notice") == "權"
                        and held[0]["effective_date"] > entry_date)
    non_cash_entry = [e for e in entering if not e.get("cash_dividend")]
    if non_cash_entry and accepted.reason in (None, "official_validation_price_missing"):
        # Retain paid-issue price/receipt checks and the existing retry contract
        # for incomplete or ambiguous source data.
        entry_kind = (official.rights_terms.get(entry_date) or {}).get("kind")
        incomplete = (accepted.reason or not set(map(str, days)).issubset(r["date"] for r in benchmark)
                      or not {r["date"] for r in accepted.stock}.issubset(r["date"] for r in yahoo))
        unknown_otc = candidate["symbol"].endswith(".TWO") and not (entry_kind or entering[0].get("action"))
        if len(entering) != 1 or incomplete or unknown_otc or entry_kind == "cash_rights_issue":
            accepted = AcceptedPrices(reason="official_corporate_action_in_window")
    if accepted.reason == 'official_corporate_action_in_window':
        from ai_stock_sentinel.daily_radar.rights_prices import accept_rights_prices
        from ai_stock_sentinel.daily_radar.rights_terms import read_terms
        capture = getattr(provider, "capture_twse_report", None)
        for event in official.events or ():
            if not capture or event.get("notice") != "權息":
                continue
            day = date.fromisoformat(event["effective_date"])
            if (not days[0] < day <= days[-1] or entry_then_issue and str(day) == entry_date
                    or not candidate["symbol"].endswith(".TW") or str(day) in official.rights_terms):
                continue
            try:
                term = read_terms(candidate["symbol"], day, {"權/息": "權息"}, None, capture,
                                  disclosures=getattr(provider, "capture_rights_disclosures", None))
            except (LostLease, SourceDependencyBusy):
                raise
            except (OSError, ResearchSourceError) as exc:
                if isinstance(exc, OSError) or exc.retryable:
                    official = replace(official, unavailable_terms=official.unavailable_terms | {str(day)})
                continue
            except (ArithmeticError, ValueError):
                continue
            if term and term["kind"] in {"cash_rights_issue", "stock_distribution"}:
                official = replace(official, rights_terms=official.rights_terms | {str(day): term})
        accepted = (accept_rights_prices(candidate, days, yahoo, official, basis='next_open',
                                         vendor_benchmark=benchmark) or accepted)
    # Only the calculation copy may carry a stop marker or the entry dividend.
    # The accepted stock bars are also part of the immutable price lock.
    window_events = [e for e in official.events or () if str(days[0]) < e["effective_date"] <= str(days[-1])]
    non_cash_window = any(not _is_pure_cash_dividend_event(e) for e in window_events)
    stock = accepted.stock
    if not accepted.reason and (non_cash_window or accepted.proof.get("factors") or accepted.proof.get("rights_terms")):
        stock = [bar | {"stop_non_cash_action": True} if bar["date"] == entry_date else bar for bar in stock]
    elif not accepted.reason and len(entering) == 1 and _is_pure_cash_dividend_event(entering[0]):
        entry_cash = number(entering[0].get("cash_dividend"))
        if entry_cash is not None and entry_cash > 0:
            stock = [bar | {"dividends": entry_cash} if bar["date"] == entry_date else bar for bar in stock]
    base = evaluate_research_window(
        candidate, price_series=stock, benchmark_prices=accepted.benchmark,
        window_days=len(days) - 1, as_of_date=as_of_date, benchmark_symbol=benchmark_symbol,
        trading_calendar=calendar.sessions, validate_signal_session=True,
        allowed_no_trade_dates=accepted.allowed_no_trade_dates,
    )
    if not accepted.reason:
        if base["status"] != "validated":
            return base
        result = accepted.with_proof(base)
        vendor_dates = {row["date"] for row in yahoo}
        if not {r["date"] for r in accepted.stock}.issubset(vendor_dates):
            result["outcome"][VENDOR_UNAVAILABLE] = True
        return result
    from ai_stock_sentinel.daily_radar.trading_status import (
        delisted_outcome, historical_cmode_outcome, no_trade_outcome, suspended_outcome,
    )
    if delisted := delisted_outcome(base, candidate, days, official, accepted.reason):
        return delisted
    if suspended := suspended_outcome(base, candidate, days, official):
        return suspended
    if no_trade := no_trade_outcome(base, candidate, days, official, check_entry=True):
        return no_trade
    if error := official.entry_suspension_errors.get(entry_date):
        return bind_validation_input(candidate, refused_prices(base | {"target_date": str(days[-1])},
            "official_suspension_report_unavailable", replace(official, suspension_error=error)))
    if missing := historical_cmode_outcome(base, candidate, days, official, accepted.reason):
        return missing
    if (accepted.reason == "official_corporate_action_in_window"
            and _action_waits_for_vendor_prices(official, days, yahoo, benchmark, symbol=candidate["symbol"],
                                               source_unavailable=price_source_unavailable)):
        return bind_validation_input(candidate, refused_prices(base | {"target_date": str(days[-1])},
            "validation_price_source_unavailable", official, sessions=days))
    if accepted.reason in {"official_corporate_action_in_window", "official_validation_price_missing"}:
        # Keep the established rights/distribution/reduction rules. A recovered
        # window must still independently prove its official inputs before use.
        signal, target = str(days[0]), str(days[-1])
        yahoo = [r for r in yahoo if signal <= r["date"] <= target]
        benchmark = [r for r in benchmark if signal <= r["date"] <= target]
        marked = {r["date"]: dict(r) for r in yahoo}
        _mark_conflicts(marked, official.stock)
        marked = list(marked.values())
        row = evaluate_research_window(
            candidate, price_series=marked, benchmark_prices=benchmark, window_days=len(days) - 1,
            as_of_date=as_of_date, benchmark_symbol=benchmark_symbol,
            trading_calendar=calendar.sessions, validate_signal_session=True,
        )
        recovered = None
        if entry_then_issue or row["skip_reason"] == rights.CONFLICT_REASON:
            recovered = _recover_rights_window(
                candidate, row, yahoo, marked, benchmark, calendar.sessions,
                as_of_date=days[-1] if entry_then_issue else as_of_date, scoped=entry_then_issue,
                provider=provider, reviewed=entry_then_issue)
        if recovered is None and not entry_then_issue and row["skip_reason"] in {rights.CONFLICT_REASON, "missing_future_price"}:
            recovered = _classify_corporate_action(row, yahoo, marked, benchmark, as_of_date=as_of_date,
                                                   provider=provider)
        if recovered and _recovery_matches_official_events(recovered, official.events, days,
                                                           rights_terms=official.rights_terms):
            tape = _Tape(provider)
            symbol = candidate["symbol"]
            tape.fetched = {symbol: yahoo, "TAIEX": benchmark}
            tape.repaired = {symbol: marked, "TAIEX": benchmark}
            try:
                proof = collect_window(candidate, {"window_days": len(days) - 1, "outcome": {}},
                                       recovered, calendar=calendar, provider=tape)
                _verify_after(candidate, proof, calendar)
                if _recovery_matches_official_events(proof, official.events, days, rights_terms=official.rights_terms):
                    result = lock_reviewed_next_open(proof, official)
                    if non_cash_window:
                        result["outcome"]["stop_loss_simulation"] = {"status": "stop_basis_mismatch"}
                    return result
            except (SourceDependencyBusy, LostLease):
                raise
            except (ValueError, RuntimeError, OSError):
                pass
    settleable = (accepted.reason == "official_corporate_action_in_window"
                  and _next_open_action_settleable(official, list(map(str, days)), candidate["symbol"]))
    result = refused_prices(base | {"target_date": str(days[-1])}, accepted.reason, official, sessions=days,
                            event_requires_prices=settleable, event_requires_terms=settleable)
    if result["skip_reason"] == 'official_corporate_action_in_window':
        result['outcome']['event_validation_diagnostics'] = [
            {key: item[key] for key in ('stage', 'reason', 'target_date') if key in item}
            for item in diagnostics[event_diagnostics_start:] if item.get('symbol') == candidate['symbol']
            and item.get('target_date') == str(days[-1])
            and item.get('stage') in {rights.PROVENANCE_KEY, corporate_actions.PROVENANCE_KEY}]
    return bind_validation_input(candidate, result)


def _fill_missing_vendor_prices(current, cached):
    dates = {row["date"] for row in current}
    return [*current, *(row for row in cached if row["date"] not in dates)]


def _complete_index_tail(rows, days, official):
    from ai_stock_sentinel.daily_radar.next_open_official_repair import _prices
    missing = vendor_missing_suffix_length(rows, days)
    if not missing:
        return rows
    dates = list(map(str, days))
    if any((official.benchmark.get(d) or {}).get("date") != d for d in dates):
        return rows
    try:
        index = _prices([official.benchmark[d] for d in dates], days, "TAIEX")
    except (KeyError, ValueError):
        return rows
    for row in rows:
        day = row["date"]
        if day in index and (not _quote(row) or not quotes_match(row, index[day])
                or row.get("dividends") != 0 or row.get("stock_splits") not in (0, 1)):
            return rows
    tail = [{"date": day, **_quote(index[day]), "price_source": index[day]["price_source"],
             "source_capture": index[day]["official_price_report"]} for day in dates[-missing:]]
    return [*rows, *rights._unadjusted_rows(tail, "index_not_applicable")]


def _collect_locked_research_prices(candidates, pending, *, calendar, request, as_of_date,
                                    collector, provider, durable_window):
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceEvidence
    from ai_stock_sentinel.daily_radar.trading_status import entry_event, vendor_price_targets

    by_symbol = defaultdict(list)
    for candidate in candidates:
        signal = parse_date(candidate["record_date"])
        future = [day for day in calendar.sessions if signal < day <= as_of_date]
        for window in pending[candidate_key(candidate)]:
            if len(future) >= window:
                by_symbol[candidate["symbol"]].append((candidate, [signal, *future[:window]]))

    outcomes = []
    for symbol, windows in by_symbol.items():
        start = min(days[0] for _, days in windows)
        targets = sorted({days[-1] for _, days in windows})
        try:
            entry_days = {days[1] for _, days in windows if len(days) > 2}
            next_open = getattr(collector, "return_basis", None) == "next_open"
            options = {"entry_days": entry_days} if next_open and entry_days else {}
            official = collector.collect_targets(symbol, start, targets, **options)
        except SourceDependencyBusy:
            if durable_window:
                raise
            official = dict.fromkeys(targets, OfficialPriceEvidence({}, {}, None,
                suspension_error="research_source_dependency_waiting"))
        open_windows = [(c, days) for c, days in windows
                        if not entry_event(official[days[-1]], symbol, days[1])]
        tradable = vendor_price_targets(open_windows, official, symbol, accept_next_open_prices)
        diagnostics = getattr(provider, 'diagnostics', [])
        before_fetch = len(diagnostics)
        yahoo, benchmark = [], []
        unavailable = False
        benchmark_targets = {target for target in tradable if not official[target].stock.get(str(target))
            or any(e["effective_date"] <= str(target) and (e["family"] != "rights" or not e.get("cash_dividend"))
                   for e in official[target].events or ())}
        if tradable:
            try:
                yahoo = provider.fetch([symbol], start_date=start, end_date=as_of_date).get(symbol, [])
                # Ordinary next-open calculations use official benchmark bars.
                # Vendor benchmark history is needed by the corporate-action recovery rules.
                if benchmark_targets:
                    benchmark = provider.fetch([request.benchmark_symbol], start_date=start,
                                               end_date=as_of_date).get(request.benchmark_symbol, [])
            except (SourceDependencyBusy, OSError):
                unavailable = True
            unavailable |= any(row.get('stage') == 'yfinance' and row.get('error_type')
                               for row in diagnostics[before_fetch:])
        for candidate, days in windows:
            window_yahoo, window_benchmark = yahoo, benchmark
            if unavailable and days[-1] in tradable and (days[0], days[-1]) != (start, as_of_date):
                cached = getattr(provider, "fetch_cached", None)
                if cached:
                    dates = {str(day) for day in days}
                    if not dates.issubset({r["date"] for r in yahoo}):
                        saved = cached([symbol], start_date=days[0], end_date=days[-1]).get(symbol, [])
                        window_yahoo = _fill_missing_vendor_prices(yahoo, saved)
                    if not dates.issubset({r["date"] for r in benchmark}):
                        saved = cached([request.benchmark_symbol], start_date=days[0],
                                       end_date=days[-1]).get(request.benchmark_symbol, [])
                        window_benchmark = _fill_missing_vendor_prices(benchmark, saved)
            if request.benchmark_symbol == "TAIEX" and days[-1] in benchmark_targets:
                window_benchmark = _complete_index_tail(window_benchmark, days, official[days[-1]])
            try:
                outcomes.append(_evaluate_locked_next_open(candidate, days, yahoo=window_yahoo, benchmark=window_benchmark,
                    official=official[days[-1]], provider=provider, as_of_date=as_of_date,
                    benchmark_symbol=request.benchmark_symbol, calendar=calendar, price_source_unavailable=unavailable))
            except SourceDependencyBusy:
                if durable_window:
                    raise
                unavailable_evidence = OfficialPriceEvidence({}, {}, None, suspension_error="research_source_dependency_waiting")
                outcomes.append(_evaluate_locked_next_open(candidate, days, yahoo=[], benchmark=[], official=unavailable_evidence,
                    provider=provider, as_of_date=as_of_date, benchmark_symbol=request.benchmark_symbol, calendar=calendar))
    return outcomes


def run_research_validation(session, request, *, as_of_date: date, price_provider, calendar_provider=None,
                            candidate_ids=None, prepare_only=False, official_price_collector=None):
    """Bounded, resumable research. The router owns the single transaction."""
    windows = ordered_positive_values(request.windows)
    scoped = request.conflict_recovery_symbols is not None
    start = request.start_date
    resume = defaultdict(set)
    retryable_query = _retryable_windows_query(request, as_of_date,
        calendar=_retry_calendar(session, request, as_of_date))
    if request.mode == "due":
        if start is None:
            start = default_due_start_date(as_of_date, max(windows))
        # Do not lose unresolved observations as the default date window moves.
        # Explicit caller date bounds remain authoritative.
        query = retryable_query.order_by(DailyRadarForwardValidationResult.updated_at,
                   DailyRadarForwardValidationResult.signal_date,
                   DailyRadarForwardValidationResult.candidate_id,
                   DailyRadarForwardValidationResult.window_days).limit(RESEARCH_RESUME_BATCH_SIZE)
        for cid, window in session.execute(query):
            resume[cid].add(window)
    candidates = forward_validation_candidates_from_runs(
        session, market=request.market, start_date=start, end_date=request.end_date or as_of_date,
        include_candidate_ids=list(resume), symbols=request.conflict_recovery_symbols,
        candidate_ids=candidate_ids)
    candidates = [c for c in candidates if c["selection_status"] == "selected"
                  or (c["selection_status"] == "shadow" and c["shadow_cohort"] == "comparable")]
    if candidate_ids is not None:
        candidates = [c for c in candidates if c["candidate_id"] in candidate_ids]
        if {c["candidate_id"] for c in candidates} != set(candidate_ids):
            raise ValueError("validation_candidate_scope_unavailable")
    validate_forward_validation_benchmark(candidates, benchmark_symbol=request.benchmark_symbol)
    from ai_stock_sentinel.daily_radar.validation_preparation import capture_validation_acceptance
    acceptance = None if prepare_only else capture_validation_acceptance(session, candidates,
        market=request.market, windows=windows, validation_version=RESEARCH_VALIDATION_VERSION)
    official_calendar = None
    if candidates and request.market == 'TW' and request.benchmark_symbol == 'TAIEX':
        from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar, require_calendar
        first_signal = min(parse_date(c['record_date']) for c in candidates)
        official_calendar = load_calendar(session, start_date=first_signal, as_of_date=as_of_date)
        missing_coverage = official_calendar is None or official_calendar.through < as_of_date
        if calendar_provider is not None and (missing_coverage or request.mode != 'due' or scoped):
            session.rollback()  # The router-owned collection transaction ends before source I/O.
            official_calendar = require_calendar(calendar_provider, start_date=first_signal, end_date=as_of_date)
        elif missing_coverage:
            official_calendar = None
    pending = {candidate_key(c): (sorted(resume[c["candidate_id"]])
               if scoped or (start and parse_date(c["record_date"]) < start) else windows) for c in candidates}
    if request.mode == "due":
        pending = exclude_persisted_daily_radar_windows(
            session, pending, validation_version=RESEARCH_VALIDATION_VERSION,
            benchmark_symbol=request.benchmark_symbol, terminal_skip_reasons=RESEARCH_TERMINAL_REASONS,
            calendar=official_calendar)
    active = [c for c in candidates if pending.get(candidate_key(c))]
    outcomes = []
    recovery_checks = []
    can_prove_actions = all(callable(getattr(price_provider, name, None)) for name in
                            ("official_research_history", "capture_twse_report", "capture_tpex_report"))
    fresh = []
    for candidate in active:
        signal = parse_date(candidate["record_date"])
        non_trading_signal = official_calendar is not None and signal not in official_calendar.sessions
        if _candidate_price_date_reason(candidate, signal) or non_trading_signal:
            if not scoped:
                outcomes.extend(evaluate_research_window(candidate, price_series=[], benchmark_prices=[],
                    window_days=w, as_of_date=as_of_date, benchmark_symbol=request.benchmark_symbol,
                    trading_calendar=official_calendar.sessions if official_calendar else None,
                    validate_signal_session=official_calendar is not None)
                    for w in pending[candidate_key(candidate)])
        else:
            fresh.append(candidate)
    if official_calendar is not None:
        due_candidates = []
        for candidate in fresh:
            signal = parse_date(candidate["record_date"])
            future_count = sum(signal < day <= as_of_date for day in official_calendar.sessions)
            if future_count >= min(pending[candidate_key(candidate)]):
                due_candidates.append(candidate)
        fresh = due_candidates
    if fresh and official_price_collector is not None and official_calendar is not None:
        session.rollback()
        outcomes.extend(_collect_locked_research_prices(fresh, pending, calendar=official_calendar, request=request,
            as_of_date=as_of_date, collector=official_price_collector, provider=price_provider, durable_window=prepare_only))
        fresh = []
    if fresh:
        price_start = min(parse_date(c["record_date"]) for c in fresh)
        reference = load_benchmark_prices_from_prepared_market_context(
            session, market=request.market, benchmark_symbol=request.benchmark_symbol,
            as_of_date=as_of_date, required_dates=[parse_date(c["record_date"]) for c in fresh])
        reference_days = sorted(set(load_benchmark_calendar_from_prepared_market_context(
            session, market=request.market, benchmark_symbol=request.benchmark_symbol,
            start_date=price_start, as_of_date=as_of_date)) |
            {day for day in _index(reference) if price_start <= day <= as_of_date})
        if official_calendar is not None:
            reference_days = [day for day in official_calendar.sessions if price_start <= day <= as_of_date]
        session.rollback()  # Pending-window/reference reads may have opened a new collection transaction.
        benchmark = list(price_provider.fetch(
            [request.benchmark_symbol], start_date=price_start, end_date=as_of_date
        ).get(request.benchmark_symbol, []))
        repair = getattr(price_provider, "repair", None)
        if callable(repair) and official_price_collector is None:
            required = sorted(set(reference_days) | {price_start, as_of_date})
            benchmark = repair({request.benchmark_symbol: benchmark},
                required_dates_by_symbol={request.benchmark_symbol: required},
                as_of_date=as_of_date).get(request.benchmark_symbol, [])
        calendar = sorted(day for day in _index(benchmark) if day <= as_of_date)
        # Both sources can prove a session. Never drop a real provider session
        # merely because an older prepared snapshot has an internal hole.
        complete_calendar = (list(official_calendar.sessions) if official_calendar is not None
                             else sorted(set(reference_days) | set(calendar)))
        by_symbol = defaultdict(list)
        for candidate in fresh:
            signal = parse_date(candidate["record_date"])
            candidate_calendar = complete_calendar
            due = [w for w in pending[candidate_key(candidate)]
                   if sum(day > signal for day in candidate_calendar) >= w
                   or (official_calendar is None and (as_of_date - signal).days >= w * 2)]
            if due:
                by_symbol[candidate["symbol"]].append((candidate, due, candidate_calendar))
        symbols = sorted(by_symbol)
        for offset in range(0, len(symbols), FORWARD_PRICE_FETCH_BATCH_SIZE):
            batch = symbols[offset:offset + FORWARD_PRICE_FETCH_BATCH_SIZE]
            batch_start = min(parse_date(c["record_date"]) for s in batch for c, _, _ in by_symbol[s])
            yahoo = price_provider.fetch(batch, start_date=batch_start, end_date=as_of_date)
            prices = yahoo
            required_by_symbol = {}
            for symbol in batch:
                required = set()
                for candidate, due, candidate_calendar in by_symbol[symbol]:
                    future = [d for d in candidate_calendar if d > parse_date(candidate["record_date"])]
                    required.update(future[:max(due)])
                required_by_symbol[symbol] = sorted(required)
            if callable(repair) and official_price_collector is None:
                prices = repair(prices, required_dates_by_symbol=required_by_symbol, as_of_date=as_of_date)
            for symbol in batch:
                for candidate, due, candidate_calendar in by_symbol[symbol]:
                    for window in due:
                        row = evaluate_research_window(
                            candidate, price_series=prices.get(symbol, []), benchmark_prices=benchmark,
                            window_days=window, as_of_date=as_of_date, benchmark_symbol=request.benchmark_symbol,
                            trading_calendar=candidate_calendar, validate_signal_session=official_calendar is not None)
                        if scoped or (request.market == "TW" and request.benchmark_symbol == "TAIEX" and (
                                (symbol.endswith(".TW") and row["skip_reason"] == rights.CONFLICT_REASON)
                                or (can_prove_actions and row["skip_reason"] in
                                    {rights.CONFLICT_REASON, "missing_future_price"}))):
                            recovery_checks.append((candidate, row, yahoo.get(symbol, []), prices.get(symbol, []),
                                                    benchmark, candidate_calendar))
                        elif row["status"] != "pending":
                            outcomes.append(row)
    # Ordinary price recovery and the existing cash-rights path keep priority in the shared budget.
    unclassified = []
    for check in recovery_checks:
        _, row, yahoo, marked, benchmark, _ = check
        result = None
        if scoped or (row["symbol"].endswith(".TW") and row["skip_reason"] == rights.CONFLICT_REASON):
            result = _recover_rights_window(*check, as_of_date=as_of_date, scoped=scoped, provider=price_provider)
        if result is not None:
            outcomes.append(result)
        elif not scoped:
            unclassified.append((row, yahoo, marked, benchmark))
    for row, yahoo, marked, benchmark in unclassified:
        resolved = _classify_corporate_action(row, yahoo, marked, benchmark, as_of_date=as_of_date,
                                              provider=price_provider) if can_prove_actions else None
        outcomes.append(resolved if resolved is not None else row)
    from ai_stock_sentinel.daily_radar.validation_preparation import ValidationPreparation, accept_validation_results
    if prepare_only:
        from ai_stock_sentinel.daily_radar.next_open_history_repair import _Tape
        if isinstance(price_provider, _Tape) and official_calendar is not None:
            _retain_replay_signal_closes(price_provider, active, official_calendar)
        return ValidationPreparation(candidates=candidates, outcomes=outcomes,
            calendar=official_calendar,
            as_of_date=as_of_date, return_basis="next_open", diagnostics=list(getattr(price_provider, "diagnostics", [])))
    summary = accept_validation_results(session, outcomes, calendar=official_calendar, acceptance=acceptance,
        terminal_skip_reasons=RESEARCH_TERMINAL_REASONS, require_existing_conflict=scoped)
    # Acceptance may have persisted the first current calendar for this cutoff.
    # Re-read proof eligibility and use the same query as bounded discovery.
    remaining_query = _retryable_windows_query(request, as_of_date,
        calendar=_retry_calendar(session, request, as_of_date))
    remaining_retryable = session.scalar(select(func.count()).select_from(remaining_query.subquery())) or 0
    persisted = persisted_forward_validation_outcomes(
        session, candidates, windows=windows, as_of_date=as_of_date,
        validation_version=RESEARCH_VALIDATION_VERSION)
    recovery = list(getattr(price_provider, "diagnostics", []))
    recovery_errors = [row for row in recovery if row.get("error_type")]
    recovery_successes = [row for row in recovery if not row.get("error_type")]
    reported_recovery = (recovery_errors + recovery_successes)[:64]
    report = {"validation_version": RESEARCH_VALIDATION_VERSION, "return_basis": "next_open",
              "price_basis": RESEARCH_PRICE_BASIS, "dividends_included": False,
              "windows": windows, "as_of_date": as_of_date.isoformat(),
              "aggregation_scope": "persisted_fixed_date_cohort", "instrument_scope": "individual_stocks",
              "persisted_count": len(persisted),
              "remaining_retryable_window_count": remaining_retryable,
              "resumed_candidate_count": sum(parse_date(c["record_date"]) < start for c in candidates) if start else 0,
              "current_run_skip_reasons": dict(Counter(r["skip_reason"] for r in outcomes if r["status"] == "skipped")),
              "current_run_gaps": [{"symbol": r["symbol"], "signal_date": r["signal_date"],
                  "window_days": r["window_days"], "reason": r["skip_reason"], **r["outcome"]}
                  for r in outcomes if r["status"] == "skipped" and r["skip_reason"] not in RESEARCH_TERMINAL_REASONS][:50],
              "source_recovery": reported_recovery,
              "source_recovery_summary": {
                  "total_count": len(recovery), "reported_count": len(reported_recovery),
                  "truncated": len(recovery) > len(reported_recovery),
                  "error_count": len(recovery_errors),
                  "error_reasons": dict(Counter(row.get("reason") or row["error_type"] for row in recovery_errors)),
                  "request_count": getattr(price_provider, "request_count", None),
                  "max_requests": getattr(price_provider, "max_requests", None),
                  "total_timeout_seconds": getattr(price_provider, "total_timeout", None)},
              "skip_reasons": dict(Counter(r["skip_reason"] for r in persisted if r["status"] == "skipped"))}
    if summary.get("preserved_conflicts"):
        report["preserved_conflicts"] = summary["preserved_conflicts"]
    if scoped:
        report["aggregation_scope"] = "explicit_conflict_windows"
        verified = [
            {"symbol": row["symbol"], "target_date": row["target_date"],
             "evidence": row["outcome"][rights.PROVENANCE_KEY]}
            for row in persisted if row["status"] == "validated"
            and row["target_date"] == as_of_date.isoformat()
            and rights.PROVENANCE_KEY in row["outcome"]
        ]
        unverified = sorted(set(request.conflict_recovery_symbols) - {row["symbol"] for row in verified})
        report["conflict_recovery"] = {
            "ready": not unverified, "verified_windows": verified, "unverified_symbols": unverified,
        }
    return {"status": "completed", "mode": request.mode, "market": request.market,
            "as_of_date": as_of_date, "candidate_count": len(candidates), **summary, "report": report}
