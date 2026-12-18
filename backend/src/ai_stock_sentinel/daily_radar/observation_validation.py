"""Versioned, diagnostic-only observation events; original return outcomes stay intact."""
from ai_stock_sentinel.daily_radar.repository import public_run_predicate

from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any, NamedTuple

from sqlalchemy import func, select

from ai_stock_sentinel.calibration.forward_validation import (
    OHLC_PRICE_FIELDS, candidate_key, number, parse_date, price_conflict_fields,
)
from ai_stock_sentinel.daily_radar.pool_quality import (
    EXCLUDED_MARKET_EVENT_REASONS, STRATEGY_FIELDS, coverage_fields, strategy_cohort,
)
from ai_stock_sentinel.daily_radar.repository import PUBLIC_RUN_STATUSES
from ai_stock_sentinel.daily_radar.trading_calendar import MaturityCalendar, pending_window_is_immature
from ai_stock_sentinel.db.models import DailyRadarCandidate, DailyRadarRun

OBSERVATION_DIAGNOSTIC_VERSION = "daily-radar-observation-v1"
EVENT_DATE_FIELDS = {"confirmed": "confirmation_date", "invalidated": "invalidation_date",
                     "unconfirmed": "waiting_end_date"}
EVENT_STATUSES = frozenset(EVENT_DATE_FIELDS)


def canonical_radar_run_ids(*, market: str, start_date: date | None = None,
                            end_date: date | None = None, statuses: tuple[str, ...] = PUBLIC_RUN_STATUSES):
    query = select(
        DailyRadarRun.id.label("run_id"),
        func.row_number().over(partition_by=DailyRadarRun.run_date,
                               order_by=(DailyRadarRun.created_at.desc(), DailyRadarRun.id.desc())).label("revision"),
    ).where(DailyRadarRun.market == market, public_run_predicate(statuses))
    if start_date is not None:
        query = query.where(DailyRadarRun.run_date >= start_date)
    if end_date is not None:
        query = query.where(DailyRadarRun.run_date <= end_date)
    runs = query.subquery()
    return select(runs.c.run_id).where(runs.c.revision == 1)


def load_observation_origins(session: Any, candidates: Sequence[Mapping[str, Any]], *,
                             market: str, through_date: date, excluded_dates=()) -> dict[tuple[str, tuple[str, ...]], dict[str, Any]]:
    """Find first selected signals outside the requested evaluation range, without full snapshots.

    Select the canonical public run BEFORE filtering symbols or selected rows, so
    a removed symbol cannot resurrect an older revision of the same trading day.
    """
    symbols = {str(c.get("symbol")) for c in candidates if c.get("selection_status") == "selected"}
    if not symbols:
        return {}
    inputs = (DailyRadarCandidate.validation_projection if session.get_bind().dialect.name == 'postgresql'
              else DailyRadarCandidate.input_snapshot)
    rows = session.execute(select(
        DailyRadarCandidate.id, DailyRadarCandidate.symbol, DailyRadarRun.run_date,
        inputs["versions"].as_json(),
        inputs["selection_version"].as_string(),
    ).join(DailyRadarRun, DailyRadarCandidate.run_id == DailyRadarRun.id)
      .where(DailyRadarRun.id.in_(canonical_radar_run_ids(market=market, end_date=through_date)),
             ~DailyRadarRun.run_date.in_(excluded_dates),
             DailyRadarCandidate.selection_status == "selected",
             DailyRadarCandidate.symbol.in_(symbols))
      .order_by(DailyRadarRun.run_date, DailyRadarCandidate.id))
    origins = {}
    for candidate_id, symbol, day, versions, selection_version in rows:
        cohort = strategy_cohort({"input_snapshot": {"versions": versions,
                                                     "selection_version": selection_version}})
        origins.setdefault((symbol, cohort), {"first_seen_date": day.isoformat(),
                                             "candidate_id": candidate_id,
                                             "scope": "available_public_history"})
    return origins


def evaluate_observation(candidate: Mapping[str, Any], *, price_series: Sequence[Mapping[str, Any]],
                         benchmark_prices: Sequence[Mapping[str, Any]], window_days: int,
                         as_of_date: date | None, allowed_no_trade_dates: Collection[date] = ()) -> dict[str, Any]:
    origin = candidate.get("observation_origin") or {}
    signal = parse_date(candidate.get("record_date"))
    result = {
        "version": OBSERVATION_DIAGNOSTIC_VERSION, "status": "insufficient_data", "missing_reason": None,
        "first_seen_date": origin.get("first_seen_date"), "origin_scope": origin.get("scope"),
        "support_reference": None, "resistance_reference": None, "confirmation_date": None,
        "invalidation_date": None, "lead_trading_days": None,
        "waiting_max_adverse_excursion_pct": None, "waiting_end_date": None,
        "definition": "two_consecutive_closes_above_fixed_resistance_close_below_fixed_support",
    }
    if not origin or origin.get("scope") != "available_public_history":
        return result | {"missing_reason": "origin_unknown"}
    first = parse_date(origin.get("first_seen_date"))
    if signal is None or first is None or first > signal or (as_of_date and signal > as_of_date):
        return result | {"missing_reason": "origin_date_invalid"}
    if first != signal or origin.get("candidate_id") != candidate.get("candidate_id"):
        return result | {"status": "not_first_observation"}
    snapshot = candidate.get("input_snapshot") or {}
    indicators = snapshot.get("indicators") or {}
    support, resistance = number(indicators.get("support_level")), number(indicators.get("resistance_level"))
    entry = number((snapshot.get("ohlcv") or {}).get("close"))
    if (support is None or resistance is None or entry is None or
            not 0 < support < resistance or entry <= 0):
        return result | {"missing_reason": "reference_missing_or_invalid"}
    result.update(support_reference=support, resistance_reference=resistance)
    dates = candidate.get("data_dates") or {}
    if (parse_date(dates.get("ohlcv")) != signal or
            ("technical_indicators" in dates and parse_date(dates["technical_indicators"]) != signal)):
        return result | {"missing_reason": "reference_date_unknown_or_stale"}
    if entry > resistance:
        return result | {"status": "already_broken_out"}
    if entry < support:
        return result | {"status": "already_invalidated"}

    days = sorted({day for row in benchmark_prices
                   if (day := parse_date(row.get("date"))) is not None and signal < day
                   and (as_of_date is None or day <= as_of_date)
                   and (close := number(row.get("close"))) is not None and close > 0})[:window_days]
    if len(days) != window_days:
        return result | {"missing_reason": "window_not_mature"}
    if signal in allowed_no_trade_dates or days[-1] in allowed_no_trade_dates:
        return result | {"missing_reason": "candidate_history_gap_or_invalid_ohlc"}
    active = set(days).difference(allowed_no_trade_dates)
    rows, conflicting = {}, set()
    for row in price_series:
        day = parse_date(row.get("date"))
        if day not in active:
            continue
        prices = {field: number(row.get(field)) for field in OHLC_PRICE_FIELDS}
        close, high, low = (prices[key] for key in ("close", "high", "low"))
        if close is None or high is None or low is None or not 0 < low <= close <= high:
            conflicting.add(day)
            continue
        if price_conflict_fields(rows.get(day, {}), row):
            conflicting.add(day)
        rows[day] = dict(rows.get(day, {})) | {
            field: value for field, value in prices.items() if value is not None and value > 0
        }
    if conflicting or not active.issubset(rows):
        return result | {"missing_reason": "candidate_history_gap_or_invalid_ohlc"}
    minimum, above_count = entry, 0
    result["status"] = "unconfirmed"
    for elapsed, day in enumerate(days, 1):
        if day not in active:
            continue
        close, low = rows[day]["close"], rows[day]["low"]
        minimum = min(minimum, low)
        result.update(waiting_end_date=day.isoformat(),
                      waiting_max_adverse_excursion_pct=round((minimum / entry - 1) * 100, 4))
        if close < support:
            return result | {"status": "invalidated", "invalidation_date": day.isoformat()}
        above_count = above_count + 1 if close > resistance else 0
        if above_count == 2:
            return result | {"status": "confirmed", "confirmation_date": day.isoformat(),
                             "lead_trading_days": elapsed}
    return result


def complete_window_diagnostic(candidate, diagnostic, sessions):
    """Check the event day and waiting-risk fields consumed by the observation report."""
    status = diagnostic.get('status')
    if status in {'already_broken_out', 'already_invalidated'}:
        immediate = evaluate_observation(candidate, price_series=(), benchmark_prices=(),
            window_days=len(sessions), as_of_date=sessions[-1])
        return immediate['status'] == status and all(diagnostic.get(key) is None for key in (
            'confirmation_date', 'invalidation_date', 'waiting_end_date', 'lead_trading_days',
            'waiting_max_adverse_excursion_pct'))
    waiting = parse_date(diagnostic.get('waiting_end_date'))
    adverse = diagnostic.get('waiting_max_adverse_excursion_pct')
    if waiting not in sessions or type(adverse) not in (int, float) or number(adverse) is None or adverse > 0:
        return False
    confirmed = parse_date(diagnostic.get('confirmation_date'))
    invalidated = parse_date(diagnostic.get('invalidation_date'))
    if status == 'confirmed':
        lead = diagnostic.get('lead_trading_days')
        return (confirmed == waiting and invalidated is None and type(lead) is int
                and lead >= 2 and lead == sessions.index(waiting) + 1)
    if status == 'invalidated':
        return invalidated == waiting and confirmed is None
    return status == 'unconfirmed' and waiting == sessions[-1] and confirmed is None and invalidated is None


class _EvaluatedObservation(NamedTuple):
    candidate: Mapping[str, Any]
    signal_date: date | None
    daily_rank: int
    pool_complete: bool
    diagnostic: Mapping[str, Any]


def _outcomes_by_candidate(outcomes):
    return {(candidate_key(dict(row) | {"record_date": row.get("signal_date")}),
             int(row["window_days"])): row for row in outcomes}


def observation_report(candidates: Sequence[Mapping[str, Any]], outcomes: Sequence[Mapping[str, Any]],
                       windows: Sequence[int], *, as_of_date: date | None,
                       benchmark_prices: Sequence[Mapping[str, Any]] | None = None,
                       calendar: MaturityCalendar | None = None,
                       research_outcomes: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Fix daily ranks before joining outcomes; never backfill an absent top-ranked result."""
    by_day = defaultdict(list)
    for candidate in candidates:
        if candidate.get("selection_status", "selected") == "selected":
            by_day[str(candidate.get("record_date"))].append(candidate)
    cohorts = defaultdict(list)
    for _day, rows in sorted(by_day.items()):
        rows.sort(key=lambda c: (-int(c.get("observation_score") or 0), str(c.get("symbol"))))
        expected_counts = {c["daily_selected_pool_count"] for c in rows if "daily_selected_pool_count" in c}
        pool_complete = not expected_counts or expected_counts == {len(rows)}
        for rank, candidate in enumerate(rows, 1):
            cohorts[strategy_cohort(candidate)].append((candidate, rank, pool_complete))
    if calendar is None and benchmark_prices is not None:
        calendar = MaturityCalendar(day for row in benchmark_prices
            if (day := parse_date(row.get("date"))) is not None
            and (as_of_date is None or day <= as_of_date)
            and (close := number(row.get("close"))) is not None and close > 0)
    by_candidate = _outcomes_by_candidate(outcomes)
    research = _outcomes_by_candidate(research_outcomes) if research_outcomes is not None else None
    result = []
    for cohort, ranked in sorted(cohorts.items()):
        groups = {"all_selected": ranked, "top_3": [row for row in ranked if row[1] <= 3],
                  "remaining_after_3": [row for row in ranked if row[1] > 3],
                  "top_5": [row for row in ranked if row[1] <= 5],
                  "remaining_after_5": [row for row in ranked if row[1] > 5]}
        cohort_report = {"strategy": dict(zip(STRATEGY_FIELDS, cohort)), "windows": {}}
        if research is not None:
            cohort_report["recent_examples"] = {}
        for window in windows:
            window_stats = {}
            for name, rows in groups.items():
                summary, evaluated = _summarize(rows, by_candidate, window, calendar)
                window_stats[name] = summary
                if name == "all_selected" and research is not None:
                    cohort_report["recent_examples"][str(window)] = _recent_examples(evaluated, research, window)
            cohort_report["windows"][str(window)] = window_stats
        result.append(cohort_report)
    return {"version": OBSERVATION_DIAGNOSTIC_VERSION,
            "population_scope": "first_available_selected_signal_per_symbol_and_strategy",
            "ranking_scope": "complete_supplied_daily_selected_pool_before_outcomes",
            "waiting_risk_basis": "signal_close_to_lowest_future_low_through_event_day_inclusive",
            "diagnostic_only": True, "cohorts": result}


def _summarize(ranked, outcomes, window, calendar):
    statuses, missing = Counter(), Counter()
    evaluated = []
    benchmarks = set()
    missing_outcomes = missing_diagnostics = skipped = immature = repeats = 0
    excluded_events = excluded_skipped = 0
    for c, rank, pool_complete in ranked:
        origin = c.get("observation_origin") or {}
        signal = parse_date(c.get("record_date"))
        first = parse_date(origin.get("first_seen_date"))
        if (origin.get("scope") == "available_public_history" and signal is not None and first is not None
                and first <= signal and (first != signal or origin.get("candidate_id") != c.get("candidate_id"))):
            repeats += 1
            continue
        row = outcomes.get((candidate_key(c), window))
        if pending_window_is_immature(row, signal=signal, window=window, sessions=calendar):
            immature += 1
            continue
        if row is None:
            missing_outcomes += 1
            continue
        diagnostic = (row.get("outcome") or {}).get("observation_diagnostic") or {}
        if (diagnostic.get("status") == "target_session_suspended" and (row.get("status") == "validated"
                or row.get("status") == "skipped" and row.get("skip_reason") == "target_session_suspended")):
            from ai_stock_sentinel.daily_radar.reviewed_publication_close import has_suspended_target
            if has_suspended_target(c,row,row.get("target_date")):
                statuses["target_session_suspended"] += 1
                excluded_events += 1
                if row["status"] == "skipped":
                    skipped += 1
                    excluded_skipped += 1
                continue
        if row.get("status") != "validated":
            skipped += 1
            missing[str(row.get("skip_reason") or "validation_not_available")] += 1
            if row.get("skip_reason") in EXCLUDED_MARKET_EVENT_REASONS:
                excluded_events += 1
                excluded_skipped += 1
            continue
        # The current first signal cannot reuse a diagnostic that was computed
        # as a repeat of an older, now invalidated/superseded public origin.
        if (diagnostic.get("version") != OBSERVATION_DIAGNOSTIC_VERSION
                or diagnostic.get("status") in ("not_first_observation", "target_session_suspended")
                or (diagnostic.get("first_seen_date") is not None
                    and parse_date(diagnostic["first_seen_date"]) != first)):
            missing_diagnostics += 1
            continue
        statuses[str(diagnostic.get("status"))] += 1
        if diagnostic.get("missing_reason"):
            missing[str(diagnostic["missing_reason"])] += 1
        if diagnostic.get("status") in EVENT_STATUSES:
            benchmarks.add(row.get("benchmark_symbol"))
            evaluated.append(_EvaluatedObservation(c, signal, rank, pool_complete, diagnostic))
    n = len(evaluated)
    pool_complete = all(complete for _c, _rank, complete in ranked)
    gaps = missing_outcomes + missing_diagnostics + skipped - excluded_skipped + statuses["insufficient_data"]
    benchmark_ok = len(benchmarks) <= 1
    coverage = coverage_fields(evaluated=n, evaluable=n + gaps, data_gaps=gaps,
                               excluded_events=excluded_events, comparable=pool_complete and benchmark_ok)
    display = coverage["coverage_status"] in ("complete", "partial")
    summary = {
        "candidate_ids": [c.get("candidate_id") for c, _rank, _complete in ranked],
        "signal_date_count": len({c.get("record_date") for c, _rank, _complete in ranked}),
        "selected_count": len(ranked), "evaluated_observation_count": n,
        "evaluated_signal_date_count": len({e.candidate.get("record_date") for e in evaluated}),
        "evaluated_distinct_symbol_count": len({e.candidate.get("symbol") for e in evaluated}),
        "missing_outcome_count": missing_outcomes, "missing_diagnostic_count": missing_diagnostics,
        "immature_observation_count": immature, "excluded_repeat_count": repeats,
        "ranking_pool_complete": pool_complete,
        "skipped_validation_count": skipped, "status_counts": dict(sorted(statuses.items())),
        "missing_reasons": dict(sorted(missing.items())), **coverage,
        "confirmation_rate": statuses["confirmed"] / n if display else None,
        "invalidation_rate": statuses["invalidated"] / n if display else None,
        "mean_lead_trading_days": _mean([_lead_trading_days(e.diagnostic) for e in evaluated
                                        if e.diagnostic["status"] == "confirmed"]),
        "mean_waiting_max_adverse_excursion_pct": _mean([
            number(e.diagnostic.get("waiting_max_adverse_excursion_pct")) for e in evaluated]),
        "means_scope": "evaluated_first_observations_only",
    }
    return summary, evaluated


def _recent_examples(evaluated, research, window):
    ordered = sorted(
        (e for e in evaluated if e.pool_complete and e.signal_date is not None),
        key=lambda e: (-e.signal_date.toordinal(), e.daily_rank, e.candidate["symbol"]),
    )
    slots = [10, 5, 5]  # Ranks 1–3, 4–5 and 6 onward, respectively.
    examples = []
    for observation in ordered:
        tier = bisect_left((3, 5), observation.daily_rank)
        if not slots[tier]:
            continue
        slots[tier] -= 1
        candidate, diagnostic = observation.candidate, observation.diagnostic
        row = research.get((candidate_key(candidate), window), {})
        metrics = row.get("outcome") or {}
        if (row.get("status") != "validated" or metrics.get("return_basis") != "next_open"
                or metrics.get("price_basis") != "unadjusted_price"):
            metrics = {}
        status = diagnostic["status"]
        examples.append({
            "symbol": candidate["symbol"], "name": candidate["name"], "primary_bucket": candidate["primary_bucket"],
            "signal_date": observation.signal_date, "daily_rank": observation.daily_rank, "status": status,
            "event_date": parse_date(diagnostic.get(EVENT_DATE_FIELDS[status])),
            "support_reference": number(diagnostic.get("support_reference")),
            "resistance_reference": number(diagnostic.get("resistance_reference")),
            "lead_trading_days": _lead_trading_days(diagnostic),
            "waiting_max_adverse_excursion_pct": number(diagnostic.get("waiting_max_adverse_excursion_pct")),
            "next_open_return_pct": number(metrics.get("forward_return_pct")),
            "next_open_excess_return_pct": number(metrics.get("excess_return_vs_benchmark_pct")),
        })
        if not any(slots):
            break
    return examples


def _lead_trading_days(diagnostic):
    days = diagnostic.get("lead_trading_days")
    return days if diagnostic["status"] == "confirmed" and type(days) is int and days > 0 else None


def _mean(values):
    return round(sum(values) / len(values), 4) if values and None not in values else None
