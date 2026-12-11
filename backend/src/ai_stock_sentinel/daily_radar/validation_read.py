"""Public observation summaries from persisted data only; no evaluation or refresh."""
from __future__ import annotations

import json
from datetime import date, timedelta

from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.forward_validation import parse_date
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
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.schemas import (
    DailyRadarObservationStats, DailyRadarValidationCohort, DailyRadarValidationResponse,
)

MAX_EFFECTIVE_CALENDAR_LAG_DAYS = 14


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
