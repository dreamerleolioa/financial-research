"""Descriptive downside metrics and paired daily, horizon-block uncertainty."""
from bisect import bisect_left, bisect_right
from math import ceil
from random import Random
from statistics import mean

from ai_stock_sentinel.daily_radar.pool_quality import pool_report, pool_window_samples
from ai_stock_sentinel.daily_radar.research_validation import (
    RESEARCH_COSTS, RESEARCH_PRICE_BASIS, RESEARCH_VALIDATION_VERSION,
)
from ai_stock_sentinel.daily_radar.trading_calendar import MaturityCalendar


MIN_CONFIDENCE_BLOCKS = 10
BOOTSTRAP_ITERATIONS = 500


def _research_outcomes(outcomes):
    for row in outcomes:
        if row.get("validation_version") != RESEARCH_VALIDATION_VERSION:
            continue
        data = row.get("outcome") or {}
        if row["status"] == "validated" and (
            data.get("return_basis") != "next_open" or data.get("price_basis") != RESEARCH_PRICE_BASIS
        ):
            row = row | {"status": "skipped", "skip_reason": "research_basis_mismatch"}
        yield row


def research_pool_comparisons(candidates, outcomes, windows, *, calendar=None):
    calendar = MaturityCalendar.for_sessions(calendar)
    through = str(calendar.days[-1]) if calendar is not None and calendar.days else None
    comparisons = {}
    for cohort, window, samples, last_evaluated in pool_window_samples(
            candidates, _research_outcomes(outcomes), windows, calendar, research=True):
        confidence = _confidence(samples, window, calendar, strategy=cohort)
        scenarios = {format(cost, "g"): pool_report(samples, cost, research=True) | {"confidence": confidence}
                     for cost in RESEARCH_COSTS}
        comparisons.setdefault(cohort, {})[str(window)] = {
            "validation_version": RESEARCH_VALIDATION_VERSION, "return_basis": "next_open",
            "price_basis": RESEARCH_PRICE_BASIS, "dividends_included": False,
            "cost_model": "assumed_total_cost_percentage_points", "cost_scenarios": scenarios,
            "calendar_through_date": through, "last_evaluated_date": last_evaluated,
        }
    return comparisons


def _confidence(samples, window, calendar, *, strategy):
    result = {"status": "insufficient_blocks", "method": "paired_daily_moving_block_bootstrap",
              "level": .95, "block_trading_days": window, "minimum_blocks": MIN_CONFIDENCE_BLOCKS,
              "paired_date_count": 0, "effective_block_count": 0, "coverage_basis": "insufficient",
              "mean_difference_pct": None, "lower_pct": None, "upper_pct": None}
    selected, shadow = samples["selected"], samples["comparable_shadow"]
    coverage = {selected.stats["coverage_status"], shadow.stats["coverage_status"]}
    if "insufficient" in coverage or selected.stats["benchmark_symbols"] != shadow.stats["benchmark_symbols"]:
        return result | {"status": "incomplete_coverage"}
    result["coverage_basis"] = "partial" if "partial" in coverage else "complete"
    strategy_known = all(value not in ("unknown", "legacy") for value in strategy)
    if not strategy_known:
        result["status"] = "strategy_unknown"
    # A symbol repeated on the same day contributes only one daily observation.
    paired = sorted(selected.daily_excess.keys() & shadow.daily_excess.keys())
    result["paired_date_count"] = len(paired)
    def daily_mean(by_symbol):
        return mean(mean(values) for values in by_symbol.values())
    deltas = {day: daily_mean(selected.daily_excess[day]) - daily_mean(shadow.daily_excess[day]) for day in paired}
    if deltas:
        result["mean_difference_pct"] = round(mean(deltas.values()), 4)
    if calendar is None:
        return result | {"status": "calendar_missing" if strategy_known else "strategy_unknown",
                         "effective_block_count": None}
    if not paired:
        return result
    if not calendar.session_set.issuperset(paired):
        return result | {"status": "calendar_missing"}
    dates = calendar.days[bisect_left(calendar.days, paired[0]):bisect_right(calendar.days, paired[-1])]
    run = 0
    for day in dates:
        run = run + 1 if day in deltas else 0
        if run == window:
            result["effective_block_count"] += 1
            run = 0
    if not strategy_known or result["effective_block_count"] < MIN_CONFIDENCE_BLOCKS:
        return result
    if len(paired) / len(dates) < .8:
        return result | {"status": "sparse_comparable_dates"}
    # Resample contiguous trading-date blocks together across stocks/groups.
    # Adjacent overlapping return windows are not individual bootstrap draws.
    timeline = [deltas.get(day) for day in dates]
    rng = Random(1729)
    estimates = []
    for _ in range(BOOTSTRAP_ITERATIONS):
        sampled = []
        for _ in range(ceil(len(timeline) / window)):
            start = rng.randrange(len(timeline) - window + 1)
            sampled.extend(timeline[start:start + window])
        values = [value for value in sampled[:len(timeline)] if value is not None]
        if values:
            estimates.append(mean(values))
    estimates.sort()
    return result | {"status": "estimated", "lower_pct": round(_percentile(estimates, .025), 4),
                     "upper_pct": round(_percentile(estimates, .975), 4)}


def _percentile(values, probability):
    position = (len(values) - 1) * probability
    index = int(position)
    return values[index] + (values[min(index + 1, len(values) - 1)] - values[index]) * (position - index)
