"""Public observation summaries from persisted data only; no evaluation or refresh."""
from __future__ import annotations

import json
from bisect import bisect_right
from datetime import date, timedelta

from sqlalchemy import ARRAY, String, any_, inspect, literal, select, tuple_
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.forward_validation import number, parse_date
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.db.models import TaiwanDailyBar
from ai_stock_sentinel.daily_radar.forward_validation import (
    persisted_forward_validation_outcomes, forward_validation_candidates_from_runs,
)
from ai_stock_sentinel.daily_radar.observation_validation import (
    OBSERVATION_DIAGNOSTIC_VERSION, STRATEGY_FIELDS,
    observation_report, strategy_cohort,
)
from ai_stock_sentinel.daily_radar.trading_calendar import (
    CalendarEvidenceIndex, MaturityCalendar, stored_calendars, check_outcome_calendars,
)
from ai_stock_sentinel.daily_radar.pool_quality import pool_comparisons
from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
from ai_stock_sentinel.daily_radar.research_quality import research_pool_comparisons
from ai_stock_sentinel.daily_radar.research_validation import (
    RESEARCH_PRICE_BASIS, RESEARCH_VALIDATION_VERSION, _is_pure_cash_dividend_event, simulate_support_stop,
)
from ai_stock_sentinel.daily_radar.schemas import (
    DailyRadarObservationStats, DailyRadarValidationCohort, DailyRadarValidationResponse,
)

MAX_EFFECTIVE_CALENDAR_LAG_DAYS = 14


def _reject_dividend_evidence(data, stop_status="missing_stop_dividend_dates"):
    # A stored stop cannot establish earned cash for a legacy total return.
    data["stop_loss_simulation"] = {"status": stop_status}
    if data.get("total_return_pct") is None:
        data["total_return_dividend_status"] = "missing_total_return_dividend_dates"


def _replay_support_stops(session, candidates, outcomes, evidence):
    """Enrich the checked read projection only. Never repair or persist a historical row."""
    by_id = {c["candidate_id"]: c for c in candidates}
    pending, keys = [], set()
    for row in outcomes:
        data = row["outcome"]
        if (row["status"] != "validated" or data.get("return_basis") != "next_open"
                or data.get("price_basis") != RESEARCH_PRICE_BASIS):
            continue
        replay = data.get("stop_loss_simulation") is None
        if not replay and data.get("total_return_pct") is not None:
            continue
        events = row.get("locked_price_events")
        if events is None:
            events = ()
        if (row.get("locked_price_factors") or row.get("locked_rights_terms")
                or not isinstance(events, (list, tuple)) or any(not _is_pure_cash_dividend_event(e) for e in events)):
            _reject_dividend_evidence(data, "stop_basis_mismatch")
            continue
        signal = parse_date(row["signal_date"])
        # check_outcome_calendars has verified these sessions against the stored
        # window identity (or the complete legacy session dates) for this signal.
        calendar = evidence.for_signal(signal)
        start = bisect_right(calendar.sessions, signal)
        days = calendar.sessions[start:start + row["window_days"]]
        cash_by_day = {}
        for event in events:
            day = parse_date(event.get("effective_date"))
            cash_by_day[day] = cash_by_day.get(day, 0.0) + number(event["cash_dividend"])
        excluded = number(data.get("cash_dividends_excluded"))
        if excluded is None or excluded < 0 or any(day not in days for day in cash_by_day):
            _reject_dividend_evidence(data)
            continue
        post_entry_sum = sum(cash for day, cash in cash_by_day.items() if day != days[0])
        all_cash_sum = sum(cash_by_day.values())
        official = data.get("corporate_action_sources") == ["official_reports"]
        if excluded == 0:
            reconciled = post_entry_sum == 0 and (official or all_cash_sum == 0)
        else:
            post_entry_match = round(abs(post_entry_sum - excluded), 6) == 0
            legacy_total_match = not official and round(abs(all_cash_sum - excluded), 6) == 0
            reconciled = bool(events) and (post_entry_match or legacy_total_match)
        if not reconciled:
            _reject_dividend_evidence(data)
            continue
        # Older non-official totals may include the entry dividend. Only a
        # reconciled event list can separate that amount from earned cash.
        if events and not official and data.get("cash_dividend_in_window") is None:
            data["cash_dividend_in_window"] = post_entry_sum
        if not replay:
            continue
        data["stop_loss_simulation"] = {"status": "missing_stop_simulation_bars"}
        candidate = by_id[row["candidate_id"]]
        keys.update((candidate["symbol"], day) for day in (signal, *days))
        pending.append((candidate, signal, days, data, cash_by_day))
    if not keys or not inspect(session.connection()).has_table(TaiwanDailyBar.__tablename__):
        return
    bar = TaiwanDailyBar
    query = select(bar.symbol, bar.trade_date, bar.open, bar.low, bar.close).where(
        bar.dataset == DEFAULT_MARKET_BAR_DATASET, bar.adjustment_mode == "unadjusted", bar.is_final.is_(True))
    # Keep long lookbacks below driver bind limits even when many windows overlap.
    large_pg_batch = len(keys) > 10_000 and session.get_bind().dialect.name == "postgresql"
    if len(keys) <= 10_000:
        query = query.where(tuple_(bar.symbol, bar.trade_date).in_(keys))
    else:
        symbols = {s for s, _ in keys}
        dates = {d for _, d in keys}
        if large_pg_batch:
            query = query.where(bar.symbol == any_(literal(list(symbols), type_=ARRAY(String))),
                                bar.trade_date.between(min(dates), max(dates)))
        else:
            query = query.where(bar.symbol.in_(symbols), bar.trade_date.in_(dates))
    if not large_pg_batch:
        query = query.execution_options(yield_per=2000)
    prices = {}
    for symbol, day, opening, low, close in session.execute(query):
        if (symbol, day) in keys and 0 < low <= min(opening, close):
            prices.setdefault(symbol, {})[day] = {"open": float(opening), "low": float(low), "close": float(close),
                "price_basis": RESEARCH_PRICE_BASIS, "dividends": 0.0}
    for candidate, signal, days, data, cash_by_day in pending:
        series = prices.get(candidate["symbol"], {})
        if signal not in series or any(d not in series for d in days):
            continue
        entry, target, benchmark = (number(data.get(key)) for key in
            ("entry_price", "target_price", "benchmark_return_pct"))
        if entry is None or target is None or benchmark is None or min(entry, target) <= 0:
            continue
        if (round(abs(series[days[0]]["open"] - entry), 10) > .005
                or round(abs(series[days[-1]]["close"] - target), 10) > .005):
            data["stop_loss_simulation"] = {"status": "stop_basis_mismatch"}
            continue
        if cash_by_day:
            series = {day: series[day] for day in (signal, *days)}
            for day, cash in cash_by_day.items():
                series[day] = series[day] | {"dividends": cash}
        data["stop_loss_simulation"] = simulate_support_stop(
            candidate, signal, days, series, entry, target, benchmark)


def read_observation_validation(session: Session, *, market: str, as_of_date: date,
                                lookback_days: int) -> DailyRadarValidationResponse:
    start = as_of_date - timedelta(days=lookback_days - 1)
    # Project only ranking/identity/version columns. Full snapshots contain large
    # price histories and private context that this read surface does not need.
    # Use the same bounded SQL projection as evaluation and work identities;
    # report-only projections cannot establish which inputs produced a result.
    windows = DAILY_RADAR_VALIDATION_WINDOWS
    with session.no_autoflush:
        candidates = forward_validation_candidates_from_runs(
            session, market=market, start_date=start, end_date=as_of_date, comparable_pool_only=True)
        revisions = {}
        read_options = dict(windows=windows, as_of_date=as_of_date, evaluated_by_cutoff=True,
                            summary_fields_only=True, candidate_revisions=revisions)
        outcomes = persisted_forward_validation_outcomes(session, candidates, **read_options)
        research_outcomes = persisted_forward_validation_outcomes(
            session, candidates, validation_version=RESEARCH_VALIDATION_VERSION, **read_options)
        evidence = CalendarEvidenceIndex(stored_calendars(session, as_of_date=as_of_date))
    official = evidence.latest()
    calendar_usable = (
        official is not None
        and not evidence.has_conflicting_newer_than(official.through)
        and (as_of_date - official.through).days <= MAX_EFFECTIVE_CALENDAR_LAG_DAYS
    )
    effective_as_of_date = min(as_of_date, official.through) if calendar_usable else None
    calendar = (MaturityCalendar((day for day in official.sessions if day <= effective_as_of_date),
                                 effective_as_of_date=effective_as_of_date, as_of_date=as_of_date)
                if calendar_usable else None)
    outcomes, close_invalid = check_outcome_calendars(outcomes, evidence)
    research_outcomes, research_invalid = check_outcome_calendars(research_outcomes, evidence)
    with session.no_autoflush:
        _replay_support_stops(session, candidates, research_outcomes, evidence)
    calendar_invalid = close_invalid + research_invalid
    report = observation_report(candidates, outcomes, windows, as_of_date=as_of_date,
                                calendar=calendar, research_outcomes=research_outcomes)
    from ai_stock_sentinel.daily_radar.reviewed_publication_close import performance_rows
    comparisons = pool_comparisons(candidates, performance_rows(candidates, outcomes), windows, calendar=calendar)
    research_comparisons = research_pool_comparisons(candidates, research_outcomes, windows, calendar=calendar)
    dates_by_strategy = {}
    for candidate in candidates:
        if candidate["selection_status"] == "selected":
            dates_by_strategy.setdefault(strategy_cohort(candidate), []).append(date.fromisoformat(candidate["record_date"]))
    cohorts = []
    for cohort in report["cohorts"]:
        key = tuple(cohort["strategy"][field] for field in STRATEGY_FIELDS)
        dates = dates_by_strategy[key]
        cohorts.append(DailyRadarValidationCohort(
            id=json.dumps(key, ensure_ascii=True, separators=(",", ":")), strategy=cohort["strategy"],
            signal_start_date=min(dates), signal_end_date=max(dates),
            windows={window: {group: DailyRadarObservationStats.model_validate(stats)
                              for group, stats in groups.items()} for window, groups in cohort["windows"].items()},
            pool_comparison=comparisons.get(key, {}),
            research_pool_comparison=research_comparisons.get(key, {}),
            recent_examples=cohort["recent_examples"],
        ))
    # Date/id ordering reflects the latest published selected signal, not a
    # lexicographic version sort or the cohort with the best-looking results.
    latest_selected = next((c for c in reversed(candidates) if c["selection_status"] == "selected"), None)
    latest_key = strategy_cohort(latest_selected) if latest_selected else None
    default_id = json.dumps(latest_key, ensure_ascii=True, separators=(",", ":")) if latest_key else None
    evaluated_dates = [day for row in outcomes + research_outcomes if (day := parse_date(row.get("evaluation_as_of_date"))) is not None]
    return DailyRadarValidationResponse(
        diagnostic_version=OBSERVATION_DIAGNOSTIC_VERSION, as_of_date=as_of_date,
        sample_start_date=start, sample_end_date=as_of_date, lookback_days=lookback_days,
        calendar_through_date=official.sessions[-1] if official and official.sessions else None,
        effective_as_of_date=effective_as_of_date,
        last_evaluated_date=max(evaluated_dates, default=None), default_cohort_id=default_id, cohorts=cohorts,
        calendar_invalid_windows=calendar_invalid,
    )
