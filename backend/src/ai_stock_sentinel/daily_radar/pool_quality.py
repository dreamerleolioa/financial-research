"""Daily pool comparisons; repeated signals are observations, not independent trades."""
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from math import ceil
from statistics import mean, median
from typing import Any

from ai_stock_sentinel.calibration.forward_validation import candidate_key, number, parse_date
from ai_stock_sentinel.daily_radar.trading_calendar import MaturityCalendar, pending_window_is_immature
from ai_stock_sentinel.daily_radar.trading_status import ENTRY_REASONS

PARTIAL_COVERAGE_MIN_PERCENT = 85
EXCLUDED_MARKET_EVENT_REASONS = frozenset({
    *ENTRY_REASONS,
    "stock_split_in_window", "stock_distribution_in_window", "cash_reduction_in_window",
    "target_session_suspended", "trading_terminated_in_window",
    "cash_reduction_halt_in_window", "loss_reduction_halt_in_window", "target_session_no_trade",
})
POOL_GROUPS = ("selected", "top_3", "top_5", "comparable_shadow")
STRATEGY_FIELDS = ("scoring_version", "rule_version", "config_version", "selection_version")


def strategy_cohort(candidate: Mapping[str, Any]) -> tuple[str, ...]:
    snapshot = candidate.get("input_snapshot") or {}
    versions = snapshot.get("versions") or {}
    return tuple(str(versions.get(field) or "unknown") for field in STRATEGY_FIELDS[:3]) + (
        str(snapshot.get("selection_version") or "legacy"),
    )


def _meets_partial_coverage(evaluated, evaluable):
    return evaluable > 0 and evaluated * 100 >= evaluable * PARTIAL_COVERAGE_MIN_PERCENT


def coverage_fields(*, evaluated, evaluable, data_gaps, excluded_events, comparable):
    ratio = round(evaluated / evaluable, 4) if evaluable > 0 else None
    complete = comparable and data_gaps == 0
    status = "insufficient"
    if evaluated and complete:
        status = "complete"
    elif comparable and _meets_partial_coverage(evaluated, evaluable):
        status = "partial"
    return {"coverage_ratio": ratio, "coverage_complete": complete, "coverage_status": status,
            "evaluable_count": evaluable, "data_gap_count": data_gaps, "excluded_event_count": excluded_events}


def ranked_pool_groups(candidates):
    by_day = defaultdict(list)
    cohorts = defaultdict(lambda: defaultdict(list))
    for candidate in candidates:
        if candidate.get("selection_status") == "selected":
            by_day[candidate["record_date"]].append(candidate)
        elif candidate.get("shadow_cohort") == "comparable":
            cohorts[strategy_cohort(candidate)]["comparable_shadow"].append(candidate)
    for rows in by_day.values():
        rows.sort(key=lambda c: (-int(c.get("observation_score") or 0), str(c["symbol"])))
        expected = {c["daily_selected_pool_count"] for c in rows if "daily_selected_pool_count" in c}
        complete = not expected or expected == {len(rows)}
        for rank, c in enumerate(rows, 1):
            row = c | {"ranking_pool_complete": complete}
            groups = cohorts[strategy_cohort(c)]
            groups["selected"].append(row)
            if rank <= 3:
                groups["top_3"].append(row)
            if rank <= 5:
                groups["top_5"].append(row)
    return cohorts


@dataclass
class _WindowMeasurement:
    status: str
    reason: str | None = None
    benchmark: str | None = None
    excess: float | None = None
    gross: float | None = None
    adverse: float | None = None
    triggered: bool | None = None


def _measure(candidate, row, window, calendar, research):
    if pending_window_is_immature(row, signal=parse_date(candidate["record_date"]), window=window, sessions=calendar):
        return _WindowMeasurement("immature", "window_not_mature")
    if row is None:
        return _WindowMeasurement("missing", "missing_outcome")
    if row["status"] != "validated":
        return _WindowMeasurement("skipped", row.get("skip_reason") or "validation_skipped")
    data = row.get("outcome") or {}
    triggered = row.get("stop_triggered") if research else None
    gross = number(data.get("forward_return_pct")) if research else None
    excess = number(data.get("excess_return_vs_benchmark_pct"))
    if not row.get("benchmark_symbol") or excess is None or (research and gross is None):
        return _WindowMeasurement("missing_metric", "missing_return_metric")
    risk = number(data.get("max_adverse_excursion_pct")) if research else None
    return _WindowMeasurement("validated", benchmark=row["benchmark_symbol"], excess=excess, gross=gross,
                              adverse=risk if risk is not None and -100 <= risk <= 0 else None, triggered=triggered)


@dataclass
class PoolSample:
    stats: dict
    excess: list[float]
    median_excess: float | None
    median_return: float | None
    tail_mean_return: float | None
    daily_excess: dict

    def at_cost(self, cost, *, research):
        n = len(self.excess)
        positives = n - bisect_right(self.excess, cost)
        display = self.stats["coverage_status"] in ("complete", "partial")
        stats = self.stats | {
            "positive_excess_count": positives, "positive_excess_rate": positives / n if display else None,
            "median_excess_return_pct": round(self.median_excess - cost, 4) if display else None,
        }
        if research:
            stats.update(median_return_pct=round(self.median_return - cost, 4) if display else None,
                         worst_decile_mean_return_pct=round(self.tail_mean_return - cost, 4)
                         if display and self.tail_mean_return is not None else None)
        return stats


def _collect_group(members, measurements, *, research, track_dates):
    counts, reasons = Counter(), Counter()
    excess, returns, adverse = [], [], []
    dates, symbols, benchmarks = set(), set(), set()
    daily = defaultdict(lambda: defaultdict(list))
    excluded = 0
    for candidate in members:
        value = measurements[candidate_key(candidate)]
        counts[value.status] += 1
        if value.reason is not None:
            reasons[value.reason] += 1
            if value.status == "skipped" and value.reason in EXCLUDED_MARKET_EVENT_REASONS:
                excluded += 1
            continue
        day, symbol = candidate["record_date"], candidate["symbol"]
        excess.append(value.excess)
        dates.add(day)
        symbols.add(symbol)
        benchmarks.add(value.benchmark)
        if research:
            returns.append(value.gross)
            if value.triggered is not None:
                counts["stop_observations"] += 1
                counts["triggered"] += int(value.triggered)
            if value.adverse is None:
                reasons["missing_risk_metric"] += 1
            else:
                adverse.append(value.adverse)
            if track_dates:
                daily[parse_date(day)][symbol].append(value.excess)
    comparable = len(benchmarks) <= 1 and all(c.get("ranking_pool_complete", True) for c in members)
    evaluable = len(members) - counts["immature"] - excluded
    gaps = counts["missing"] + counts["missing_metric"] + counts["skipped"] - excluded
    stats = coverage_fields(evaluated=len(excess), evaluable=evaluable, data_gaps=gaps,
                            excluded_events=excluded, comparable=comparable)
    stats.update(sample_count=len(members), evaluated_count=len(excess), signal_date_count=len(dates),
                 distinct_symbol_count=len(symbols), missing_outcome_count=counts["missing"],
                 skipped_count=counts["skipped"], immature_count=counts["immature"],
                 missing_metric_count=counts["missing_metric"], benchmark_symbols=sorted(benchmarks))
    if research:
        missing_risk = reasons["missing_risk_metric"]
        disclose_risk = comparable and adverse and (
            (gaps == 0 and missing_risk == 0)
            or _meets_partial_coverage(len(adverse), evaluable))
        show_rate = stats["coverage_status"] != "insufficient" and counts["stop_observations"] == len(excess)
        stats.update(stop_triggered_count=counts["triggered"],
                     stop_triggered_rate=counts["triggered"] / len(excess) if show_rate else None,
                     risk_sample_count=len(adverse), missing_risk_count=missing_risk, missing_reasons=dict(reasons),
                     worst_adverse_excursion_pct=min(adverse) if disclose_risk else None,
                     median_adverse_excursion_pct=round(median(adverse), 4) if disclose_risk else None)
    returns.sort()
    excess.sort()
    tail_mean = mean(returns[:ceil(len(returns) / 10)]) if len(returns) >= 10 else None
    return PoolSample(stats, excess, median(excess) if excess else None,
                      median(returns) if returns else None, tail_mean, daily)


def pool_window_samples(candidates, outcomes, windows, calendar, *, research):
    calendar = MaturityCalendar.for_sessions(calendar)
    by_candidate = {(candidate_key(row | {"record_date": row.get("signal_date")}), row["window_days"]): row
                    for row in outcomes}
    for cohort, groups in ranked_pool_groups(candidates).items():
        for window in windows:
            measurements = {}
            last_evaluated = None
            for group in ("selected", "comparable_shadow"):
                for candidate in groups[group]:
                    key = candidate_key(candidate)
                    row = by_candidate.get((key, window))
                    measurements[key] = _measure(candidate, row, window, calendar, research)
                    if row and (day := row.get("evaluation_as_of_date")) and (last_evaluated is None or day > last_evaluated):
                        last_evaluated = day
            samples = {name: _collect_group(groups[name], measurements, research=research,
                                             track_dates=name in ("selected", "comparable_shadow"))
                       for name in POOL_GROUPS}
            yield cohort, window, samples, last_evaluated


def pool_report(samples, cost, *, research):
    report = {name: sample.at_cost(cost, research=research) for name, sample in samples.items()}
    selected, shadow = report["selected"], report["comparable_shadow"]
    total_positive = selected["positive_excess_count"] + shadow["positive_excess_count"]
    comparable = (all(group["coverage_status"] in ("complete", "partial") for group in (selected, shadow))
                  and selected["benchmark_symbols"] == shadow["benchmark_symbols"])
    report["observed_positive_capture_share"] = (
        selected["positive_excess_count"] / total_positive if comparable and total_positive else None)
    report["population_scope"] = "observed_daily_comparable_pool"
    return report


def pool_comparisons(candidates, outcomes, windows, *, calendar=None):
    reports = {}
    for cohort, window, samples, _ in pool_window_samples(candidates, outcomes, windows, calendar, research=False):
        reports.setdefault(cohort, {})[str(window)] = pool_report(samples, 0, research=False)
    return reports
