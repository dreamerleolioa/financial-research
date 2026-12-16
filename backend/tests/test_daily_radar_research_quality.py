from datetime import date, timedelta
import pytest

from ai_stock_sentinel.daily_radar.research_quality import research_pool_comparisons
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from test_daily_radar_pool_quality import candidate as base_candidate, outcome


def candidate(*args, **kwargs):
    return base_candidate(*args, **kwargs) | {"input_snapshot": {
        "versions": {"scoring_version": "s1", "rule_version": "r1", "config_version": "c1"},
        "selection_version": "policy1"}}


def saved(c, excess, gross=None, adverse=-5, window=5):
    row = outcome(c, excess)
    return row | {"window_days": window, "validation_version": RESEARCH_VALIDATION_VERSION,
        "outcome": row["outcome"] | {"return_basis": "next_open", "price_basis": "unadjusted_price",
            "forward_return_pct": excess if gross is None else gross,
            "max_adverse_excursion_pct": adverse}}


def comparison(candidates, outcomes, calendar=None, window=5):
    return next(iter(research_pool_comparisons(candidates, outcomes, [window], calendar=calendar).values()))[str(window)]


def test_risk_tail_and_costs_use_fixed_ranks_and_saved_new_basis():
    rows = [candidate(i, score=100-i) for i in range(1, 11)]
    result = comparison(rows, [saved(c, i - 5, adverse=-i) for i, c in enumerate(rows, 1)])
    gross = result["cost_scenarios"]["0"]["selected"]
    cost = result["cost_scenarios"]["0.5"]["selected"]
    assert gross["median_return_pct"] == .5
    assert gross["worst_decile_mean_return_pct"] == -4
    assert gross["worst_adverse_excursion_pct"] == -10
    assert gross["median_adverse_excursion_pct"] == -5.5
    assert cost["median_return_pct"] == 0
    assert cost["worst_decile_mean_return_pct"] == -4.5
    assert cost["positive_excess_rate"] == .5
    assert result["cost_scenarios"]["0"]["top_3"]["median_return_pct"] == -3
    assert result["cost_scenarios"]["0"]["confidence"]["status"] == "incomplete_coverage"
    assert result["cost_scenarios"]["0"]["confidence"]["coverage_basis"] == "insufficient"


def test_partial_risk_and_wrong_validation_versions_do_not_become_zero_or_complete():
    first, second = candidate(1), candidate(2)
    row = saved(first, 2, adverse=None)
    wrong = saved(second, 100) | {"validation_version": "daily-radar-forward-validation-v2"}
    result = comparison([first, second], [row, wrong])["cost_scenarios"]["0"]
    stats = result["selected"]
    assert stats["missing_outcome_count"] == 1
    assert stats["missing_risk_count"] == 1
    assert stats["worst_adverse_excursion_pct"] is None
    assert stats["median_return_pct"] is None
    assert result["confidence"]["status"] == "incomplete_coverage"


def test_missing_and_skip_reasons_remain_visible():
    c = candidate(1)
    row = saved(c, 2) | {"status": "skipped", "skip_reason": "missing_entry_open"}
    stats = comparison([c], [row])["cost_scenarios"]["0"]["selected"]
    assert stats["missing_reasons"] == {"missing_entry_open": 1}
    assert stats["median_return_pct"] is None


def test_confidence_clusters_same_day_rows_and_requires_ten_full_horizon_blocks():
    day = date(2026, 1, 1)
    calendar = [day + timedelta(days=i) for i in range(70)]
    candidates, outcomes = [], []
    for i in range(49):
        for selected in (True, False):
            for j in range(3):
                c = candidate(len(candidates) + 1, selected=selected, day=calendar[i].isoformat())
                c["symbol"] = f"{2330+j}.TW"  # deliberately repeated, not independent trades
                candidates.append(c)
                outcomes.append(saved(c, 2 if selected else 1))
    result = comparison(candidates, outcomes, calendar=calendar)["cost_scenarios"]["0"]["confidence"]
    assert result["paired_date_count"] == 49
    assert result["effective_block_count"] == 9
    assert result["status"] == "insufficient_blocks"
    assert result["lower_pct"] is None
    for selected in (True, False):
        c = candidate(len(candidates) + 1, selected=selected, day=calendar[49].isoformat())
        candidates.append(c)
        outcomes.append(saved(c, 2 if selected else 1))
    report = comparison(candidates, outcomes, calendar=calendar)
    ci = report["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == "estimated"
    assert ci["paired_date_count"] == 50
    assert ci["lower_pct"] == ci["upper_pct"] == 1
    assert ci == comparison(candidates, outcomes, calendar=calendar)["cost_scenarios"]["0"]["confidence"]
    assert ci == report["cost_scenarios"]["1"]["confidence"]  # equal assumed costs cancel in group difference


def test_confidence_uses_only_dates_with_both_groups_and_never_mixes_benchmarks():
    c, shadow = candidate(1), candidate(2, selected=False, day="2026-06-02")
    result = comparison([c, shadow], [saved(c, 3), saved(shadow, 2)],
                        calendar=[date(2026, 6, 1), date(2026, 6, 2)])
    assert result["cost_scenarios"]["0"]["confidence"]["paired_date_count"] == 0
    shadow["record_date"] = c["record_date"]
    wrong = saved(shadow, 2) | {"benchmark_symbol": "SPX"}
    ci = comparison([c, shadow], [saved(c, 3), wrong], calendar=[date(2026, 6, 1)])["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == "incomplete_coverage"


def test_overlapping_horizons_produce_block_uncertainty_and_duplicate_rows_do_not_inflate_confidence():
    calendar = [date(2025, 1, 1) + timedelta(days=i) for i in range(240)]
    candidates, outcomes = [], []
    for i in range(200):
        for selected in (True, False):
            c = candidate(len(candidates) + 1, selected=selected, day=calendar[i].isoformat())
            c["symbol"] = "2330.TW" if selected else "2317.TW"
            candidates.append(c)
            outcomes.append(saved(c, (10 if i < 100 else -10) if selected else 0, window=20))
    ci = comparison(candidates, outcomes, calendar, window=20)["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == "estimated"
    assert ci["mean_difference_pct"] == 0
    assert ci["lower_pct"] < 0 < ci["upper_pct"]
    assert ci["upper_pct"] - ci["lower_pct"] > 8
    duplicate = candidate(999, day=calendar[0].isoformat()) | {"symbol": "2330.TW"}
    repeated = comparison(candidates + [duplicate], outcomes + [saved(duplicate, 10, window=20)], calendar, window=20)
    assert repeated["cost_scenarios"]["0"]["confidence"] == ci


def test_confidence_counts_contiguous_date_blocks_instead_of_dividing_sparse_dates():
    calendar = [date(2025, 1, 1) + timedelta(days=i) for i in range(150)]
    candidates, outcomes = [], []
    for day in calendar[:120:2]:
        for selected in (True, False):
            c = candidate(len(candidates) + 1, selected=selected, day=day.isoformat())
            candidates.append(c)
            outcomes.append(saved(c, 2 if selected else 1))
    ci = comparison(candidates, outcomes, calendar)["cost_scenarios"]["0"]["confidence"]
    assert ci["paired_date_count"] == 60
    assert ci["effective_block_count"] == 0
    assert ci["status"] == "insufficient_blocks"


def test_missing_calendar_keeps_known_paired_dates_but_block_count_unknown():
    c, shadow = candidate(1), candidate(2, selected=False)
    ci = comparison([c, shadow], [saved(c, 2), saved(shadow, 1)])["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == "calendar_missing"
    assert ci["paired_date_count"] == 1
    assert ci["effective_block_count"] is None


def test_unknown_strategy_versions_never_publish_confidence_for_mixed_history():
    calendar = [date(2026, 6, 1) + timedelta(days=i) for i in range(50)]
    members, outcomes = [], []
    for day in calendar:
        for is_selected in (True, False):
            c = base_candidate(len(members), selected=is_selected, day=str(day))
            members.append(c)
            outcomes.append(saved(c, 2 if is_selected else 1))
    ci = comparison(members, outcomes, calendar)["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == "strategy_unknown"
    assert ci["lower_pct"] is None and ci["upper_pct"] is None
    assert ci["paired_date_count"] == 50 and ci["effective_block_count"] == 10
    assert ci["mean_difference_pct"] == 1


@pytest.mark.parametrize("unpaired", [15, 16])
def test_interval_requires_at_least_eighty_percent_paired_dates(unpaired):
    calendar = [date(2026, 1, 1) + timedelta(days=i) for i in range(60 + unpaired)]
    members, outcomes = [], []
    for i, day in enumerate(calendar):
        for is_selected in ((True,) if 30 <= i < 30 + unpaired else (True, False)):
            c = candidate(len(members), day=str(day), selected=is_selected)
            members.append(c)
            outcomes.append(saved(c, 3 if is_selected else 1))
    ci = comparison(members, outcomes, calendar)["cost_scenarios"]["0"]["confidence"]
    assert ci["paired_date_count"] == 60 and ci["effective_block_count"] == 12
    assert ci["coverage_basis"] == "complete" and ci["mean_difference_pct"] == 2
    assert ci["status"] == ("estimated" if unpaired == 15 else "sparse_comparable_dates")
    assert ci["lower_pct"] == ci["upper_pct"] == (2 if unpaired == 15 else None)


@pytest.mark.parametrize("valid_risk", [16, 17])
def test_partial_returns_and_risk_use_their_own_coverage_at_every_cost(valid_risk):
    rows = [candidate(i, score=100-i) for i in range(21)]
    outcomes = [saved(c, i / 2, gross=i, adverse=-i if i < valid_risk else None)
                for i, c in enumerate(rows[:17])]
    outcomes += [saved(rows[17], 100) | {"status": "skipped", "skip_reason": "stock_split_in_window"},
                 saved(rows[18], 100) | {"status": "skipped", "skip_reason": "future_candidate_price"}]
    scenarios = comparison(rows, outcomes)["cost_scenarios"]
    for key, report in scenarios.items():
        cost = float(key)
        stats = report["selected"]
        assert (stats["coverage_status"], stats["coverage_ratio"], stats["data_gap_count"]) == ("partial", .85, 3)
        assert stats["excluded_event_count"] == 1 and stats["skipped_count"] == 2
        assert stats["missing_reasons"]["future_candidate_price"] == stats["missing_reasons"]["stock_split_in_window"] == 1
        assert stats["median_excess_return_pct"] == 4 - cost
        assert stats["positive_excess_rate"] == sum(i / 2 > cost for i in range(17)) / 17
        assert stats["median_return_pct"] == 8 - cost
        assert stats["worst_decile_mean_return_pct"] == .5 - cost
        assert stats["median_adverse_excursion_pct"] == (-8 if valid_risk == 17 else None)
        assert stats["worst_adverse_excursion_pct"] == (-16 if valid_risk == 17 else None)


@pytest.mark.parametrize("paired_days, expected", [(35, "insufficient_blocks"), (50, "estimated")])
def test_partial_confidence_keeps_progress_and_excludes_rows_without_returns(paired_days, expected):
    calendar = [date(2026, 1, 1) + timedelta(days=i) for i in range(paired_days + 6)]
    members, outcomes = [], []
    for day in calendar[:paired_days]:
        for is_selected in (True, False):
            c = candidate(len(members), day=str(day), selected=is_selected)
            members.append(c)
            outcomes.append(saved(c, 3 if is_selected else 1))
    no_return = candidate(len(members), day=str(calendar[0]))
    invalid = saved(no_return, 900)
    invalid["outcome"]["forward_return_pct"] = None
    ci = comparison(members + [no_return], outcomes + [invalid], calendar)["cost_scenarios"]["0"]["confidence"]
    assert ci["status"] == expected and ci["coverage_basis"] == "partial"
    assert ci["paired_date_count"] == paired_days and ci["effective_block_count"] == paired_days // 5
    assert ci["mean_difference_pct"] == 2
    assert ci["lower_pct"] == ci["upper_pct"] == (2 if expected == "estimated" else None)


def test_rounded_coverage_below_threshold_hides_research_metrics_at_every_cost():
    members = [candidate(i) for i in range(2013)]
    scenarios = comparison(members, [saved(c, 2) for c in members[:1711]])["cost_scenarios"]
    for report in scenarios.values():
        stats = report["selected"]
        assert (stats["evaluated_count"], stats["risk_sample_count"], stats["evaluable_count"]) == (1711, 1711, 2013)
        assert (stats["coverage_ratio"], stats["coverage_status"]) == (.85, "insufficient")
        for metric in ("median_excess_return_pct", "positive_excess_rate", "median_return_pct",
                       "worst_decile_mean_return_pct", "median_adverse_excursion_pct", "worst_adverse_excursion_pct"):
            assert stats[metric] is None


@pytest.mark.parametrize("fields,expected", [
    ({"corporate_action_sources": ["yfinance"]}, None),
    ({}, None),
    ({"corporate_action_sources": ["official_reports", "yfinance"]}, None),
    ({"cash_dividends_excluded": 0}, 3),
    ({"cash_dividends_excluded": 0,
      "total_return_dividend_status": "missing_total_return_dividend_dates"}, None),
    ({"cash_dividends_excluded": 0, "cash_dividend_in_window": 0,
      "total_return_dividend_status": "missing_total_return_dividend_dates"}, None),
    ({"cash_dividend_in_window": 0}, 3),
    ({"cash_dividend_in_window": 1}, 4),
    ({"corporate_action_sources": ["official_reports"]}, 5),
])
def test_historical_total_requires_evidence_of_earned_cash(fields, expected):
    c = candidate(1)
    row = saved(c, 1, gross=3)
    row["outcome"].update(entry_price=100, target_price=103, benchmark_return_pct=2, cash_dividends_excluded=2)
    row["outcome"].update(fields)
    result = comparison([c], [row])
    assert result["cost_scenarios"]["0"]["selected"]["median_return_pct"] == 3
    total = result["total_return_scenarios"]["0"]["selected"]
    assert total["median_return_pct"] == expected
    if expected is None:
        assert total["missing_reasons"] == {"missing_total_return_dividend_dates": 1}


def test_parallel_research_uses_historical_cash_and_separate_stop_coverage():
    rows = [candidate(i) for i in range(1, 11)]
    outcomes = [saved(c, 1, gross=3) for c in rows]
    for i, row in enumerate(outcomes):
        row["outcome"].update(entry_price=100, target_price=103, benchmark_return_pct=2,
                              cash_dividends_excluded=1, corporate_action_sources=["official_reports"])
        if i < 9:
            row["outcome"]["stop_loss_simulation"] = {
                "status": "evaluated", "triggered": i < 6, "return_pct": -1, "excess_return_vs_benchmark_pct": -3,
                "max_adverse_excursion_pct": -2}
    result = comparison(rows, outcomes)
    for cost in ("0", "0.5", "1"):
        price = result["cost_scenarios"][cost]["selected"]
        total = result["total_return_scenarios"][cost]["selected"]
        stop = result["stop_loss_scenarios"][cost]["selected"]
        assert price["median_return_pct"] == 3 - float(cost)
        assert total["median_return_pct"] == 4 - float(cost)
        assert total["median_excess_return_pct"] == 2 - float(cost)
        assert total["stop_triggered_count"] == price["stop_triggered_count"] == 0
        assert price["stop_triggered_rate"] is total["stop_triggered_rate"] is None
        assert stop["median_return_pct"] == -1 - float(cost)
        assert stop["median_adverse_excursion_pct"] == -2
        assert stop["coverage_status"] == "partial"
        assert stop["stop_triggered_count"] == 6 and stop["stop_triggered_rate"] == pytest.approx(6 / 9)
    outcomes[0]["outcome"]["stop_loss_simulation"] = {"status": "stop_basis_mismatch"}
    outcomes[0]["outcome"]["cash_dividends_excluded"] = None
    result = comparison(rows, outcomes)
    stop = result["stop_loss_scenarios"]["0"]["selected"]
    assert stop["coverage_status"] == "insufficient" and stop["stop_triggered_rate"] is None
    assert stop["missing_reasons"]["stop_basis_mismatch"] == 1
    assert result["total_return_scenarios"]["0"]["selected"]["evaluated_count"] == 9
    assert result["cost_scenarios"]["0"]["selected"]["coverage_status"] == "complete"
