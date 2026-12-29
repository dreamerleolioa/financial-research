from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import ARRAY, JSON, Integer, and_, any_, case, column, func, literal, or_, select, true
from sqlalchemy.orm import Session
from ai_stock_sentinel.taiwan_symbols import taiwan_stock_symbol_predicate
from ai_stock_sentinel.data_sources.reviewed_market_lifecycle import termination_evidence

from ai_stock_sentinel.calibration import forward_validation as shared_forward_validation
from ai_stock_sentinel.calibration import twse_rights_recovery as rights
from ai_stock_sentinel.calibration import official_corporate_actions as corporate_actions
from ai_stock_sentinel.calibration.forward_validation import (
    DEFAULT_BENCHMARK_SYMBOL,
    DEFAULT_FORWARD_WINDOWS,
    ForwardValidationAdapter,
    TERMINAL_FORWARD_VALIDATION_SKIP_REASONS,
)
from ai_stock_sentinel.calibration.repository import (
    load_benchmark_prices_from_prepared_market_context as load_cached_benchmark_prices,
    load_price_series_from_raw_data as load_shared_price_series,
)
from ai_stock_sentinel.daily_radar.calibration import calibration_candidates_from_fixture
from ai_stock_sentinel.daily_radar.repository import PUBLIC_RUN_STATUSES
from ai_stock_sentinel.daily_radar.observation_validation import (
    canonical_radar_run_ids, evaluate_observation, load_observation_origins, observation_report, strategy_cohort,
)
from ai_stock_sentinel.daily_radar.scoring import RULE_VERSION, SCORING_VERSION
from ai_stock_sentinel.daily_radar.trading_status import ENTRY_NO_TRADE_KEY, ENTRY_REASONS, ENTRY_SUSPENDED_KEY
from ai_stock_sentinel.daily_radar.trading_status import NO_TRADE_KEY, NO_TRADE_REASON, matches_no_trade
from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_inputs, checked_validation_inputs
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate,
    DailyRadarForwardValidationResult,
    DailyRadarRun,
)


SIGNAL_TERMINAL_REASONS = TERMINAL_FORWARD_VALIDATION_SKIP_REASONS | corporate_actions.TERMINAL_REASONS | {NO_TRADE_REASON}
FORWARD_VALIDATION_VERSION = "daily-radar-forward-validation-v2"
FORWARD_VALIDATION_REPORT_VERSION = "daily-radar-forward-validation-report-v2"
DEFAULT_HIT_THRESHOLD_PCT = 0.0


@dataclass(frozen=True)
class ForwardValidationEvaluation:
    report: dict[str, Any]
    outcomes: list[dict[str, Any]]


def build_forward_validation_report(
    candidates: Iterable[Mapping[str, Any]],
    *,
    price_series_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]],
    benchmark_prices: Sequence[Mapping[str, Any]],
    market: str,
    sample_source: str,
    as_of_date: date | None = None,
    windows: Sequence[int] = DEFAULT_FORWARD_WINDOWS,
    benchmark_symbol: str = DEFAULT_BENCHMARK_SYMBOL,
    validation_version: str = FORWARD_VALIDATION_VERSION,
    hit_threshold_pct: float = DEFAULT_HIT_THRESHOLD_PCT,
    windows_by_candidate: Mapping[str, Sequence[int]] | None = None,
    aggregation_scope: str = "evaluation_batch",
    trading_calendar: Sequence[date] | None = None,
) -> ForwardValidationEvaluation:
    active_windows = _ordered_positive_values(windows)
    candidate_list = [dict(candidate) for candidate in candidates]
    evaluation = shared_forward_validation.evaluate_forward_validation(
        candidate_list,
        price_series_by_symbol=price_series_by_symbol,
        benchmark_prices=benchmark_prices,
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=as_of_date,
        windows=active_windows,
        benchmark_symbol=benchmark_symbol,
        validation_version=validation_version,
        hit_threshold_pct=hit_threshold_pct,
        windows_by_candidate=windows_by_candidate,
        trading_calendar=trading_calendar,
    )
    diagnosed_outcomes = _with_market_lifecycle_diagnostics(
        evaluation.outcomes, price_series_by_symbol=price_series_by_symbol,
        benchmark_prices=benchmark_prices, as_of_date=as_of_date, trading_calendar=trading_calendar,
    )
    diagnostic_benchmark = benchmark_prices if trading_calendar is None else [
        {"date": day.isoformat(), "close": 1} for day in trading_calendar]
    outcomes = _with_observation_diagnostics(
        candidate_list, diagnosed_outcomes, price_series_by_symbol=price_series_by_symbol,
        benchmark_prices=diagnostic_benchmark, as_of_date=as_of_date,
    )
    outcomes = bind_validation_inputs(candidate_list, outcomes)
    from ai_stock_sentinel.daily_radar.window_identity import bind_window
    calculation_days = (trading_calendar if trading_calendar is not None else
        shared_forward_validation.normalize_price_series(benchmark_prices).keys())
    outcomes = [bind_window(row, calculation_days, 'signal_close') for row in outcomes]

    report = _build_report_from_outcomes(
        candidate_list,
        outcomes,
        market=market,
        sample_source=sample_source,
        as_of_date=as_of_date,
        active_windows=active_windows,
        benchmark_symbol=benchmark_symbol,
        validation_version=validation_version,
        hit_threshold_pct=hit_threshold_pct,
        aggregation_scope=aggregation_scope,
        benchmark_prices=diagnostic_benchmark,
    )
    report.update(current_run_validation_diagnostics(outcomes))
    return ForwardValidationEvaluation(report=report, outcomes=outcomes)


def build_forward_validation_report_from_outcomes(
    candidates: Iterable[Mapping[str, Any]],
    outcomes: Iterable[Mapping[str, Any]],
    *,
    market: str,
    sample_source: str,
    as_of_date: date | None,
    windows: Sequence[int] = DEFAULT_FORWARD_WINDOWS,
    benchmark_symbol: str = DEFAULT_BENCHMARK_SYMBOL,
    validation_version: str = FORWARD_VALIDATION_VERSION,
    hit_threshold_pct: float = DEFAULT_HIT_THRESHOLD_PCT,
    aggregation_scope: str = "persisted_fixed_date_cohort",
    benchmark_prices: Sequence[Mapping[str, Any]] | None = None,
    trading_calendar: Sequence[date] | None = None,
) -> dict[str, Any]:
    saved_outcomes = [dict(outcome) for outcome in outcomes]
    invalid = []
    if trading_calendar is not None:
        from ai_stock_sentinel.daily_radar.trading_calendar import check_outcome_calendar
        saved_outcomes, invalid = check_outcome_calendar(saved_outcomes,trading_calendar)
        benchmark_prices = [{"date": str(day), "close": 1} for day in trading_calendar]
    report = _build_report_from_outcomes(
        [dict(candidate) for candidate in candidates],
        saved_outcomes,
        market=market,
        sample_source=sample_source,
        as_of_date=as_of_date,
        active_windows=_ordered_positive_values(windows),
        benchmark_symbol=benchmark_symbol,
        validation_version=validation_version,
        hit_threshold_pct=hit_threshold_pct,
        aggregation_scope=aggregation_scope,
        benchmark_prices=benchmark_prices,
    )

    report["calendar_invalid_windows"] = invalid
    return report


def _build_report_from_outcomes(
    candidates: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    *,
    market: str,
    sample_source: str,
    as_of_date: date | None,
    active_windows: Sequence[int],
    benchmark_symbol: str,
    validation_version: str,
    hit_threshold_pct: float,
    aggregation_scope: str,
    benchmark_prices: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    from ai_stock_sentinel.daily_radar.reviewed_publication_close import performance_rows
    outcome_rows = performance_rows(candidates, [dict(outcome) for outcome in outcomes])
    valid_outcomes = [outcome for outcome in outcome_rows if outcome["status"] == "validated"]
    selected_valid_outcomes = [
        outcome for outcome in valid_outcomes if _selection_status(outcome) == "selected"
    ]
    shadow_valid_outcomes = [
        outcome for outcome in valid_outcomes if _selection_status(outcome) == "shadow"
    ]
    return {
        "metadata": {
            "report_version": FORWARD_VALIDATION_REPORT_VERSION,
            "validation_version": validation_version,
            "market": market,
            "sample_source": sample_source,
            "as_of_date": as_of_date.isoformat() if as_of_date is not None else None,
            "windows": active_windows,
            "benchmark_symbol": benchmark_symbol,
            "hit_threshold_pct": hit_threshold_pct,
            "aggregation_scope": aggregation_scope,
            "positioning": "rule_quality_calibration_diagnostic_not_performance_marketing",
        },
        "sample_summary": _sample_summary(candidates, outcome_rows, active_windows),
        "selection_diagnostics": _selection_diagnostics(
            outcome_rows,
            active_windows,
            hit_threshold_pct=hit_threshold_pct,
        ),
        "observation_diagnostics": observation_report(
            candidates, outcome_rows, active_windows, as_of_date=as_of_date, benchmark_prices=benchmark_prices,
        ),
        "shadow_prefilter_reason_outcomes": _grouped_outcomes(
            shadow_valid_outcomes,
            _prefilter_reason_codes,
        ),
        "eligibility_audit_outcomes": _grouped_outcomes(
            [row for row in shadow_valid_outcomes if _shadow_cohort(row) == "eligibility_audit"],
            _prefilter_reason_codes,
        ),
        "bucket_outcomes": _grouped_outcomes(selected_valid_outcomes, _primary_bucket),
        "secondary_bucket_outcomes": _grouped_outcomes(selected_valid_outcomes, _secondary_buckets),
        "rule_outcomes": _grouped_outcomes(selected_valid_outcomes, _matched_rule_codes),
        "risk_label_outcomes": _grouped_outcomes(selected_valid_outcomes, _risk_labels),
        "market_regime_outcomes": _grouped_outcomes(selected_valid_outcomes, _market_regime),
        "relative_strength_bucket_outcomes": _grouped_outcomes(
            selected_valid_outcomes,
            _relative_strength_bucket,
        ),
        "repeat_status_outcomes": _grouped_outcomes(selected_valid_outcomes, _repeat_status),
        "score_decile_outcomes": _grouped_outcomes(selected_valid_outcomes, _score_decile),
        "data_freshness_outcomes": _grouped_outcomes(
            selected_valid_outcomes,
            _data_freshness_status_from_outcome,
        ),
        "ablation_candidates": _ablation_candidates(selected_valid_outcomes),
        "skip_reasons": dict(
            sorted(
                Counter(
                    str(row.get("skip_reason") or "unknown")
                    for row in outcome_rows
                    if row["status"] == "skipped"
                ).items()
            )
        ),
        "version_manifest": {
            "scoring_version": SCORING_VERSION,
            "rule_version": RULE_VERSION,
            "validation_version": validation_version,
            "report_version": FORWARD_VALIDATION_REPORT_VERSION,
            "live_scoring_changed": False,
            "live_ranking_changed": False,
            "diagnostic_only": True,
        },
    }


def evaluate_forward_window(
    candidate: Mapping[str, Any],
    *,
    price_series: Sequence[Mapping[str, Any]],
    benchmark_prices: Sequence[Mapping[str, Any]],
    window_days: int,
    as_of_date: date | None,
    benchmark_symbol: str,
    validation_version: str,
    hit_threshold_pct: float,
    allowed_no_trade_dates: Collection[date] = (),
) -> dict[str, Any]:
    result = shared_forward_validation.evaluate_forward_window(
        candidate,
        price_series=price_series,
        benchmark_prices=benchmark_prices,
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        window_days=window_days,
        as_of_date=as_of_date,
        benchmark_symbol=benchmark_symbol,
        validation_version=validation_version,
        hit_threshold_pct=hit_threshold_pct,
        allowed_no_trade_dates=allowed_no_trade_dates,
    )
    prices = {str(candidate.get("symbol")): price_series}
    results = _with_market_lifecycle_diagnostics(
        [result], price_series_by_symbol=prices, benchmark_prices=benchmark_prices, as_of_date=as_of_date,
    )
    diagnosed = _with_observation_diagnostics(
        [candidate], results, price_series_by_symbol=prices,
        benchmark_prices=benchmark_prices, as_of_date=as_of_date, allowed_no_trade_dates=allowed_no_trade_dates,
    )[0]
    from ai_stock_sentinel.daily_radar.window_identity import bind_window
    return bind_window(diagnosed, shared_forward_validation.normalize_price_series(benchmark_prices).keys(), 'signal_close')


def _with_market_lifecycle_diagnostics(outcomes, *, price_series_by_symbol, benchmark_prices, as_of_date, trading_calendar=None):
    calendar = shared_forward_validation.normalize_price_series(benchmark_prices)
    if trading_calendar is not None:
        calendar = {day: {"close": 1} for day in trading_calendar}
    normalized = {}
    diagnosed = []
    for original in outcomes:
        if original["status"] != "skipped":
            diagnosed.append(original)
            continue
        row = dict(original)
        signal = _parse_date(row.get("signal_date"))
        symbol = str(row.get("symbol") or "")
        expected = [day for day, _ in shared_forward_validation.future_price_rows(
            calendar, signal, as_of_date,
        )][:int(row["window_days"])] if signal else []
        if symbol not in normalized:
            normalized[symbol] = shared_forward_validation.normalize_price_series(price_series_by_symbol.get(symbol, []))
        missing = [day.isoformat() for day in expected if day not in normalized[symbol]]
        target = expected[-1] if len(expected) == int(row["window_days"]) else None
        evidence = termination_evidence(symbol, as_of_date=as_of_date) if as_of_date else None
        payload = dict(row.get("outcome") or {})
        if (row.get("skip_reason") == "missing_future_price" and evidence and signal in calendar
                and signal < evidence.trading_stop_date and target is not None
                and target >= evidence.trading_stop_date):
            row["skip_reason"] = "trading_terminated_in_window"
            row["target_date"] = target.isoformat()
            payload["market_lifecycle"] = evidence.payload()
        payload.update(missing_dates=payload.get("missing_dates", missing),
                       expected_target_date=target.isoformat() if target else None)
        row["outcome"] = payload
        diagnosed.append(row)
    return diagnosed


def current_run_validation_diagnostics(outcomes):
    skipped = [row for row in outcomes if row["status"] == "skipped"]
    gaps = []
    for row in skipped:
        payload = row.get("outcome") or {}
        gaps.append({
            "candidate_id": row.get("candidate_id"), "symbol": row.get("symbol"),
            "signal_date": row.get("signal_date"), "window_days": row["window_days"],
            "target_date": row.get("target_date") or payload.get("expected_target_date"),
            "skip_reason": row.get("skip_reason"), "missing_dates": payload.get("missing_dates", []),
            "retryable": row.get("skip_reason") not in SIGNAL_TERMINAL_REASONS,
            **({"market_lifecycle": payload["market_lifecycle"]} if payload.get("market_lifecycle") else {}),
        })
    return {"current_run_skip_reasons": dict(Counter(row["skip_reason"] for row in skipped)),
            "current_run_gaps": gaps}


def _proven_termination(*, symbol, signal_date, target_date, evaluation_date, payload):
    from ai_stock_sentinel.daily_radar.trading_status import DELISTING_KEY, matches_delisting
    if signal_date is None or target_date is None or evaluation_date is None or target_date > evaluation_date:
        return False
    if matches_delisting(_mapping(payload).get(DELISTING_KEY), symbol=symbol, signal_date=signal_date, target_date=target_date):
        return True
    evidence = termination_evidence(symbol, as_of_date=evaluation_date)
    return (evidence is not None
            and signal_date < evidence.trading_stop_date <= target_date
            and _mapping(payload).get("market_lifecycle") == evidence.payload())


def _with_observation_diagnostics(candidates, outcomes, *, price_series_by_symbol,
                                 benchmark_prices, as_of_date, allowed_no_trade_dates=()):
    from ai_stock_sentinel.calibration.forward_validation import candidate_key
    by_key = {candidate_key(candidate): candidate for candidate in candidates}
    enriched = []
    for outcome in outcomes:
        if outcome["status"] != "validated":
            enriched.append(outcome)
            continue
        candidate = by_key[candidate_key(dict(outcome) | {"record_date": outcome.get("signal_date")})]
        diagnostic = evaluate_observation(
            candidate, price_series=price_series_by_symbol.get(str(candidate.get("symbol"))) or [],
            benchmark_prices=benchmark_prices, window_days=int(outcome["window_days"]),
            as_of_date=as_of_date, allowed_no_trade_dates=allowed_no_trade_dates,
        )
        enriched.append(dict(outcome) | {"outcome": dict(outcome["outcome"]) | {
            "observation_diagnostic": diagnostic,
        }})
    return enriched


def forward_validation_snapshot_columns(*, compact=False):
    """Shared input projection for snapshots and bounded-planner epochs."""
    columns = (
        DailyRadarCandidate.id.label("candidate_id"), DailyRadarCandidate.run_id,
        DailyRadarRun.run_date, DailyRadarRun.candidate_count.label("daily_selected_pool_count"),
        *[getattr(DailyRadarCandidate, field) for field in (
            "symbol", "name", "primary_bucket", "secondary_buckets", "observation_score",
            "bucket_scores", "risk_labels", "matched_rules", "repeat_status",
            "data_dates", "selection_status", "prefilter_status", "prefilter_reasons", "shadow_cohort",
        )],
        DailyRadarCandidate.input_snapshot["ohlcv"]["close"].as_json().label("close"),
        *[DailyRadarCandidate.input_snapshot["indicators"][field].as_json().label(field)
          for field in ("support_level", "resistance_level", "ma20", "ma60")],
        DailyRadarCandidate.input_snapshot["versions"].as_json().label("versions"),
        DailyRadarCandidate.input_snapshot["selection_version"].as_json().label("selection_version"),
        DailyRadarCandidate.input_snapshot["market_context"]["regime"].as_json().label("market_regime"),
        _candidate_benchmark_column().label("candidate_benchmark"),
        DailyRadarCandidate.score_breakdown["relative_strength"]["freshness"].as_json().label("relative_freshness"),
        DailyRadarCandidate.score_breakdown["relative_strength"]["relative_value"].as_json().label("relative_value"),
        DailyRadarCandidate.score_breakdown["market_context"]["details"]["regime"].as_json().label("score_market_regime"),
    )
    if compact:
        # Trigger-maintained projection avoids repeated detoasting of replay history.
        projected = {'close', 'support_level', 'resistance_level', 'ma20', 'ma60',
                     'versions', 'selection_version', 'market_regime', 'candidate_benchmark',
                     'relative_freshness', 'relative_value', 'score_market_regime'}
        return tuple(DailyRadarCandidate.validation_projection[column.key].as_json().label(column.key)
                     if column.key in projected else column for column in columns)
    return columns


def validation_candidate_order():
    # Use the same stable sample order for full reports and resumable audits.
    return (DailyRadarRun.run_date.asc(), DailyRadarRun.created_at.desc(), DailyRadarRun.id.desc(),
            DailyRadarCandidate.observation_score.desc(), DailyRadarCandidate.symbol.asc(), DailyRadarCandidate.id.asc())


def shared_observation_origin(
    origins: Mapping[tuple[str, tuple[str, ...]], Mapping[str, Any]],
    *,
    symbol: str,
    cohort: tuple[str, ...],
    selection_status: str,
) -> Mapping[str, Any] | None:
    """A shadow must not inherit a selection from another page in the batch."""
    return origins.get((symbol, cohort)) if selection_status == "selected" else None


def forward_validation_candidates_from_runs(
    session: Session,
    *,
    market: str,
    start_date: date | None = None,
    end_date: date | None = None,
    statuses: tuple[str, ...] = PUBLIC_RUN_STATUSES,
    include_candidate_ids: Sequence[int] = (),
    symbols: Sequence[str] | None = None,
    candidate_ids: Sequence[int] | None = None,
    comparable_pool_only: bool = False,
    origins: Mapping[tuple[str, tuple[str, ...]], Mapping[str, Any]] | None = None,
    selected_counts: Mapping[date, int] | None = None,
) -> list[dict[str, Any]]:
    compact = session.get_bind().dialect.name == 'postgresql'
    run_filter = DailyRadarRun.id.in_(canonical_radar_run_ids(
        market=market, start_date=start_date, end_date=end_date, statuses=statuses,
    ))
    if include_candidate_ids:
        run_filter = or_(run_filter, and_(
            DailyRadarCandidate.id.in_(include_candidate_ids),
            DailyRadarRun.id.in_(canonical_radar_run_ids(market=market, end_date=end_date, statuses=statuses)),
        ))
    query = (
        select(*forward_validation_snapshot_columns(compact=compact))
        .join(DailyRadarRun, DailyRadarCandidate.run_id == DailyRadarRun.id)
        .where(run_filter)
    )
    if market.upper() == "TW":
        query = query.where(taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol))
    if symbols is not None:
        query = query.where(DailyRadarCandidate.symbol.in_(symbols))
    if candidate_ids is not None:
        query = query.where(DailyRadarCandidate.id.in_(candidate_ids))
    if comparable_pool_only:
        query = query.where(or_(DailyRadarCandidate.selection_status == 'selected', and_(
            DailyRadarCandidate.selection_status == 'shadow', DailyRadarCandidate.shadow_cohort == 'comparable')))
    query = query.order_by(*validation_candidate_order())
    # Server-side cursors prevent parallel plans for the compact PostgreSQL projection.
    if not compact and not (comparable_pool_only and start_date and end_date and (end_date - start_date).days < 90):
        query = query.execution_options(yield_per=128)
    rows = session.execute(query).mappings()
    snapshots = [_candidate_snapshot(row) for row in rows]
    if market.upper() == "TW" and selected_counts is not None:
        for item in snapshots:
            item["daily_selected_pool_count"] = selected_counts.get(date.fromisoformat(item["record_date"]), 0)
    elif market.upper() == "TW":
        counts = dict(session.execute(select(DailyRadarCandidate.run_id, func.count())
            .where(DailyRadarCandidate.run_id.in_({item["run_id"] for item in snapshots}),
                   DailyRadarCandidate.selection_status == "selected",
                   taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol))
            .group_by(DailyRadarCandidate.run_id)).all()) if snapshots else {}
        for item in snapshots:
            item["daily_selected_pool_count"] = counts.get(item["run_id"], 0)
    if snapshots:
        shared_origins = origins is not None
        if origins is None:
            through_date = max(_parse_date(candidate["record_date"]) for candidate in snapshots)
            origins = load_observation_origins(session, snapshots, market=market, through_date=through_date)
        for candidate in snapshots:
            symbol = candidate["symbol"]
            cohort = strategy_cohort(candidate)
            candidate["observation_origin"] = (
                shared_observation_origin(
                    origins, symbol=symbol, cohort=cohort, selection_status=candidate["selection_status"],
                )
                if shared_origins else origins.get((symbol, cohort))
            )
    return snapshots


def load_forward_prices_from_fixture(
    fixture_dir: str | Path,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], str]:
    path = Path(fixture_dir) / "forward_prices.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("records") if isinstance(payload, Mapping) else None
    prices_by_symbol = {
        str(record.get("symbol")): list(record.get("prices") or [])
        for record in records or []
        if isinstance(record, Mapping)
    }
    benchmark = payload.get("benchmark") if isinstance(payload, Mapping) else {}
    benchmark_symbol = str(_mapping(benchmark).get("symbol") or DEFAULT_BENCHMARK_SYMBOL)
    benchmark_prices = list(_mapping(benchmark).get("prices") or [])
    return prices_by_symbol, benchmark_prices, benchmark_symbol


def forward_validation_fixture_inputs(
    *,
    fixture_dir: str | Path,
    run_date: date,
    market: str,
    candidate_limit: int = 100,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]], str]:
    candidates = calibration_candidates_from_fixture(
        fixture_dir=fixture_dir,
        run_date=run_date,
        market=market,
        candidate_limit=candidate_limit,
    )
    prices_by_symbol, benchmark_prices, benchmark_symbol = load_forward_prices_from_fixture(fixture_dir)
    return candidates, prices_by_symbol, benchmark_prices, benchmark_symbol


def load_price_series_from_raw_data(
    session: Session,
    *,
    symbols: Iterable[str],
    start_date: date,
    end_date: date,
) -> dict[str, list[dict[str, Any]]]:
    return load_shared_price_series(
        session,
        symbols=list(symbols),
        start_date=start_date,
        end_date=end_date,
    )


def load_benchmark_prices_from_prepared_market_context(
    session: Session,
    *,
    market: str,
    benchmark_symbol: str,
    as_of_date: date,
    required_dates: Iterable[date] = (),
) -> list[dict[str, Any]]:
    return load_cached_benchmark_prices(
        session,
        market=market,
        benchmark_symbol=benchmark_symbol,
        as_of_date=as_of_date,
        required_dates=required_dates,
    )


def validate_forward_validation_benchmark(
    candidates: Iterable[Mapping[str, Any]],
    *,
    benchmark_symbol: str,
) -> None:
    mismatched_candidate_ids = [
        int(candidate["candidate_id"])
        for candidate in candidates
        if candidate.get("candidate_id") is not None
        and candidate_forward_validation_benchmark_symbol(
            candidate.get("input_snapshot")
        )
        != benchmark_symbol
    ]
    if mismatched_candidate_ids:
        raise ValueError(
            "Daily Radar forward validation benchmark must match the benchmark "
            "used by every scoring candidate"
        )


def candidate_forward_validation_benchmark_symbol(input_snapshot: Any) -> str:
    replay_input = _mapping(_mapping(input_snapshot).get("replay_input"))
    market_context = _mapping(replay_input.get("market_context"))
    benchmark = _mapping(market_context.get("benchmark"))
    return str(benchmark.get("symbol") or DEFAULT_BENCHMARK_SYMBOL)


def _candidate_benchmark_column():
    return DailyRadarCandidate.input_snapshot["replay_input"]["market_context"]["benchmark"]["symbol"].as_json()


def forward_validation_result_revision(row):
    if row is None:
        return None
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    return fingerprint({key: (value.isoformat() if isinstance(value, (date, datetime)) else value)
        for key in ('id', 'status', 'signal_date', 'target_date', 'benchmark_symbol',
                    'evaluation_as_of_date', 'skip_reason', 'outcome', 'updated_at')
        for value in [getattr(row, key)]})


def is_original_rights_conflict_recovery(existing, outcome):
    """Existing official recovery may revisit its exact original conflict target.

    This exception only concerns the cutoff guard. Candidate/result revisions,
    canonical ownership and the writer's official evidence guards still apply.
    """
    if existing is None or outcome is None:
        return False
    target = _parse_date(outcome.get('target_date'))
    proof = _mapping(_mapping(outcome.get('outcome')).get(rights.PROVENANCE_KEY))
    event = _mapping(proof.get('event'))
    symbol = str(outcome.get('symbol') or '')
    return (outcome.get('validation_version') == rights.RESEARCH_VERSION
        and existing.validation_version == rights.RESEARCH_VERSION
        and existing.candidate_id == outcome.get('candidate_id') and existing.window_days == outcome.get('window_days')
        and outcome.get('status') == 'validated' and existing.status == 'skipped'
        and existing.skip_reason == rights.CONFLICT_REASON
        and target is not None and target == _parse_date(outcome.get('evaluation_as_of_date'))
        and existing.signal_date == _parse_date(outcome.get('signal_date')) and existing.signal_date < target
        and existing.benchmark_symbol == outcome.get('benchmark_symbol') == 'TAIEX'
        and _mapping(existing.outcome).get('expected_target_date') == str(target)
        and existing.evaluation_as_of_date is not None and existing.evaluation_as_of_date >= target
        and proof.get('evidence_version') == 'twse-cash-rights-v1'
        and event.get('type') == 'cash_rights_issue' and event.get('symbol') == symbol and symbol.endswith('.TW'))


def upsert_forward_validation_results(
    session: Session,
    outcomes: Iterable[Mapping[str, Any]],
    *,
    terminal_skip_reasons=SIGNAL_TERMINAL_REASONS,
    require_existing_conflict: bool = False,
    calendar=None,
    expected_revisions: Mapping[tuple, str | None] | None = None,
) -> dict[str, int]:
    from ai_stock_sentinel.daily_radar.trading_status import DELISTING_KEY, expected_target, matches_delisting
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar
    from ai_stock_sentinel.daily_radar.dividend_anchor import check_published_inputs
    from ai_stock_sentinel.daily_radar.price_acceptance import (
        PRICE_EVIDENCE, RETRYABLE_PRICE_REASONS, verify_price_lock,
    )
    from ai_stock_sentinel.daily_radar.validation_preparation import ValidationAcceptanceConflict

    outcome_rows = sorted(
        (row for row in outcomes if row.get("candidate_id") is not None),
        key=lambda row: (int(row["candidate_id"]), int(row["window_days"]), str(row["validation_version"])),
    )
    candidate_ids = {
        int(outcome["candidate_id"])
        for outcome in outcome_rows
        if outcome.get("candidate_id") is not None
    }
    candidate_identity_by_id = {
        int(candidate_id): (
            run_date,
            str(benchmark_symbol or DEFAULT_BENCHMARK_SYMBOL),
            symbol,
            market, published_close,
        )
        for candidate_id, run_date, benchmark_symbol, symbol, market, published_close in session.execute(
            select(
                DailyRadarCandidate.id,
                DailyRadarRun.run_date,
                _candidate_benchmark_column(),
                DailyRadarCandidate.symbol,
                DailyRadarRun.market, DailyRadarCandidate.input_snapshot["ohlcv"]["close"].as_string(),
            )
            .join(DailyRadarRun, DailyRadarCandidate.run_id == DailyRadarRun.id)
            .where(DailyRadarCandidate.id.in_(candidate_ids))
            .execution_options(yield_per=128)
        )
    }
    preserved_conflicts = []
    written = 0
    validated = 0
    skipped = 0
    retryable_skipped = 0
    terminal_skipped = 0
    for outcome in outcome_rows:
        candidate_id = outcome.get("candidate_id")
        signal_date = _parse_date(outcome.get("signal_date"))
        if signal_date is None:
            raise ValueError(
                "Daily Radar validation outcome requires a valid signal_date"
            )
        benchmark_symbol = str(outcome.get("benchmark_symbol") or "")
        candidate_identity = candidate_identity_by_id.get(int(candidate_id))
        if candidate_identity is None:
            raise ValueError(
                f"Daily Radar validation candidate {candidate_id} does not exist"
            )
        expected_signal_date, expected_benchmark_symbol, candidate_symbol, candidate_market, published_close = candidate_identity
        if (
            signal_date != expected_signal_date
            or benchmark_symbol != expected_benchmark_symbol
        ):
            raise ValueError(
                "Daily Radar validation identity must match its scoring candidate"
            )
        research_window = outcome["validation_version"] == rights.RESEARCH_VERSION
        verify_price_lock(outcome, symbol=candidate_symbol, basis="next_open" if research_window else "signal_close")
        check_published_inputs(session, candidate_id, outcome)
        statement = select(DailyRadarForwardValidationResult).where(
            DailyRadarForwardValidationResult.candidate_id == int(candidate_id),
            DailyRadarForwardValidationResult.window_days == int(outcome["window_days"]),
            DailyRadarForwardValidationResult.validation_version == str(outcome["validation_version"]),
        )
        # Recheck ownership under a row lock, including signal-close writes.
        # A request prepared before repair or a range/CLI writer must not remove
        # reviewed history after the discovery-time exclusion has already run.
        statement = statement.with_for_update().execution_options(populate_existing=True)
        existing = session.execute(statement).scalar_one_or_none()
        incoming_cutoff = _parse_date(outcome.get('evaluation_as_of_date'))
        incoming_payload = _mapping(outcome.get("outcome"))
        saved_payload = _mapping(existing.outcome) if existing is not None else {}
        has_entry = (outcome.get("skip_reason") in ENTRY_REASONS or ENTRY_SUSPENDED_KEY in incoming_payload
                     or ENTRY_NO_TRADE_KEY in incoming_payload)
        saved_entry = research_window and existing is not None and existing.skip_reason in ENTRY_REASONS
        if has_entry or saved_entry:
            from ai_stock_sentinel.daily_radar.terminal_integrity import entry_matches_calendar

            saved_cutoff = existing.evaluation_as_of_date if saved_entry else None
            cutoff = max(filter(None, (incoming_cutoff, saved_cutoff)), default=None)
            entry_cal = calendar or (cutoff and load_calendar(session, start_date=signal_date, as_of_date=cutoff))
            if has_entry:
                if (not research_window or outcome.get("skip_reason") not in ENTRY_REASONS
                        or not entry_matches_calendar(outcome, entry_cal, symbol=candidate_symbol, signal=signal_date)):
                    raise ValueError("invalid_entry_session_evidence")
                if existing is not None and existing.status == "validated":
                    continue
            if saved_entry:
                fields = ("status", "skip_reason", "outcome", "target_date", "window_days", "evaluation_as_of_date")
                saved = {key: getattr(existing, key) for key in fields}
                if entry_matches_calendar(saved, entry_cal, symbol=candidate_symbol, signal=signal_date):
                    continue
        has_suspension = (outcome.get("skip_reason") == "target_session_suspended"
                          or existing is not None and existing.skip_reason == "target_session_suspended")
        expected_day = None
        has_no_trade = (outcome.get("skip_reason") == NO_TRADE_REASON or NO_TRADE_KEY in incoming_payload
                        or existing is not None and existing.skip_reason == NO_TRADE_REASON)
        if has_suspension or has_no_trade or DELISTING_KEY in incoming_payload or DELISTING_KEY in saved_payload:
            window_calendar = calendar or (load_calendar(session, start_date=signal_date, as_of_date=incoming_cutoff)
                                           if incoming_cutoff else None)
            expected_day = expected_target(window_calendar, signal_date, int(outcome["window_days"]), incoming_cutoff)
        if outcome.get("skip_reason") == NO_TRADE_REASON or NO_TRADE_KEY in incoming_payload:
            if (expected_day is None or outcome.get("skip_reason") != NO_TRADE_REASON or outcome.get("status") != "skipped"
                    or _parse_date(outcome.get("target_date")) != expected_day
                    or incoming_payload.get("expected_target_date") != str(expected_day)
                    or not matches_no_trade(incoming_payload.get(NO_TRADE_KEY), symbol=candidate_symbol, target=expected_day)):
                raise ValueError("invalid_target_no_trade_evidence")
            if existing is not None and existing.status == "validated":
                continue
        if (existing is not None and existing.skip_reason == NO_TRADE_REASON and existing.status == "skipped"
                and expected_day is not None and existing.target_date == expected_day
                and existing.evaluation_as_of_date is not None and existing.evaluation_as_of_date >= expected_day
                and saved_payload.get("expected_target_date") == str(expected_day)
                and matches_no_trade(saved_payload.get(NO_TRADE_KEY), symbol=candidate_symbol, target=expected_day)):
            continue
        if DELISTING_KEY in incoming_payload:
            if (expected_day is None or outcome.get("skip_reason") != "trading_terminated_in_window"
                    or outcome.get("status") != "skipped" or _parse_date(outcome.get("target_date")) != expected_day
                    or incoming_payload.get("expected_target_date") != str(expected_day)
                    or not matches_delisting(incoming_payload[DELISTING_KEY], symbol=candidate_symbol,
                                             signal_date=signal_date, target_date=expected_day)):
                raise ValueError("invalid_target_delisting_evidence")
            if existing is not None and existing.status == "validated":
                continue
        if (DELISTING_KEY in saved_payload and expected_day is not None and existing.target_date == expected_day
                and existing.status == "skipped" and existing.skip_reason == "trading_terminated_in_window"
                and existing.evaluation_as_of_date is not None and existing.evaluation_as_of_date >= expected_day
                and saved_payload.get("expected_target_date") == str(expected_day)
                and matches_delisting(saved_payload[DELISTING_KEY], symbol=candidate_symbol,
                                      signal_date=signal_date, target_date=expected_day)):
            continue
        if has_suspension:
            from ai_stock_sentinel.daily_radar.trading_status import CONFLICT, KEY, matches, suspension_conflicts
            if suspension_conflicts(existing, outcome, calendar=window_calendar, symbol=candidate_symbol):
                preserved_conflicts.append({"candidate_id": candidate_id, "window_days": outcome["window_days"],
                                            "target_date": str(expected_day), "reason": CONFLICT})
                continue
            if (existing is not None and existing.status == 'skipped' and existing.skip_reason == 'target_session_suspended'
                    and existing.target_date == expected_day
                    and matches(_mapping(existing.outcome).get(KEY), symbol=candidate_symbol, target=expected_day)):
                continue
        if (expected_revisions is not None and existing is not None and existing.evaluation_as_of_date is not None
                and (incoming_cutoff is None or existing.evaluation_as_of_date > incoming_cutoff)
                and not is_original_rights_conflict_recovery(existing, outcome)):
            continue
        signal_terminal = not research_window and outcome.get("skip_reason") in corporate_actions.TERMINAL_REASONS
        saved_terminal = not research_window and existing is not None and existing.skip_reason in corporate_actions.TERMINAL_REASONS
        if signal_terminal or saved_terminal:
            from ai_stock_sentinel.daily_radar.signal_action_evidence import matches_calendar
            from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar

            action_calendar = calendar or (load_calendar(session, start_date=signal_date, as_of_date=incoming_cutoff)
                                           if incoming_cutoff else None)
            if signal_terminal and (outcome["validation_version"] != FORWARD_VALIDATION_VERSION or benchmark_symbol != "TAIEX"
                    or candidate_market != "TW" or not matches_calendar(outcome, action_calendar, symbol=candidate_symbol,
                                                                         signal=signal_date, cutoff=incoming_cutoff, published_close=published_close)):
                raise ValueError("invalid_signal_action_evidence")
            if saved_terminal:
                saved = {"status": existing.status, "target_date": existing.target_date, "window_days": existing.window_days,
                         "skip_reason": existing.skip_reason, "outcome": existing.outcome}
                saved_terminal = matches_calendar(saved, action_calendar, symbol=candidate_symbol,
                                                  signal=signal_date, cutoff=existing.evaluation_as_of_date, published_close=published_close)
            if signal_terminal and existing is not None and existing.skip_reason == "conflicting_price_records":
                preserved_conflicts.append({"candidate_id": candidate_id, "window_days": outcome["window_days"],
                                            "target_date": str(existing.target_date), "reason": existing.skip_reason})
                continue
            if existing is not None and ((signal_terminal and existing.status == "validated")
                                         or (saved_terminal and outcome["status"] == "validated")):
                preserved_conflicts.append({"candidate_id": candidate_id, "window_days": outcome["window_days"],
                                            "target_date": str(existing.target_date),
                                            "reason": "validated_return_conflicts_with_corporate_action"})
                continue
            if saved_terminal:
                continue
        key = (int(candidate_id), int(outcome['window_days']), str(outcome['validation_version']))
        if expected_revisions is not None and (key not in expected_revisions
                or forward_validation_result_revision(existing) != expected_revisions[key]):
            continue
        if existing is not None and _mapping(existing.outcome).get("historical_repair"):
            continue
        saved_lock = (existing.outcome or {}).get(PRICE_EVIDENCE) if existing is not None else None
        if saved_lock is not None:
            incoming_lock = _mapping(outcome.get("outcome")).get(PRICE_EVIDENCE)
            if incoming_lock is not None and incoming_lock["sha256"] != saved_lock["sha256"]:
                from ai_stock_sentinel.daily_radar.price_acceptance import (
                    same_official_inputs_without_vendor, same_reviewed_price_version,
                )
                incoming = _mapping(outcome.get("outcome"))
                if not (same_official_inputs_without_vendor(existing.outcome, incoming)
                        or same_reviewed_price_version(existing.outcome, incoming)):
                    raise ValidationAcceptanceConflict("validation_price_version_changed")
            continue
        if existing is not None and existing.status == "validated" and outcome.get("skip_reason") in RETRYABLE_PRICE_REASONS:
            continue
        from ai_stock_sentinel.daily_radar.price_acceptance import VENDOR_UNAVAILABLE
        if (existing is not None and existing.skip_reason == "conflicting_price_records"
                and (outcome.get("skip_reason") in {
                    "official_validation_price_missing", "official_validation_events_unverified",
                    "validation_price_source_unavailable", "official_suspension_report_unavailable",
                } or _mapping(outcome.get("outcome")).get(VENDOR_UNAVAILABLE))):
            # Failed collection supplies no evidence that the prior conflict is gone.
            continue
        payload = dict(_mapping(outcome.get("outcome")))
        if outcome.get('skip_reason') == 'target_session_suspended':
            if existing is not None and existing.status == 'validated':
                continue
            from ai_stock_sentinel.daily_radar.trading_status import KEY, matches
            target = _parse_date(outcome.get('target_date'))
            cutoff = _parse_date(outcome.get('evaluation_as_of_date'))
            if (outcome.get('status') != 'skipped' or target is None or cutoff is None
                    or target != expected_day or not signal_date < target <= cutoff
                    or not matches(payload.get(KEY), symbol=candidate_symbol, target=target)):
                raise ValueError('invalid_target_suspension_evidence')
        if (research_window and existing is not None and existing.status == "skipped"
                and existing.skip_reason in corporate_actions.TERMINAL_REASONS
                and corporate_actions.PROVENANCE_KEY in existing.outcome):
            continue
        if (research_window and existing is not None and existing.status == "validated"
                and (rights.PROVENANCE_KEY in existing.outcome or "reviewed_rights_recovery" in existing.outcome)):
            continue
        if require_existing_conflict and rights.PROVENANCE_KEY not in payload:
            continue
        official_terminal = outcome.get("skip_reason") in corporate_actions.TERMINAL_REASONS
        if official_terminal and research_window:
            proof = _mapping(payload.get(corporate_actions.PROVENANCE_KEY))
            event = _mapping(proof.get("event"))
            target = _parse_date(payload.get("expected_target_date"))
            cutoff = _parse_date(outcome.get("evaluation_as_of_date"))
            event_date = _parse_date(event.get("effective_date"))
            if (not research_window or candidate_market != "TW" or benchmark_symbol != "TAIEX"
                    or outcome.get("status") != "skipped" or event.get("symbol") != candidate_symbol
                    or not corporate_actions.valid_precision_version(proof, event, outcome["skip_reason"])
                    or not target or not cutoff or not event_date or not signal_date < event_date <= target <= cutoff
                    or (existing is not None and (existing.status != "skipped"
                                                   or existing.skip_reason in terminal_skip_reasons
                                                   or (existing.evaluation_as_of_date is not None
                                                       and existing.evaluation_as_of_date > cutoff)))):
                continue
        if rights.PROVENANCE_KEY in payload:
            target = _parse_date(outcome.get("target_date"))
            cutoff = _parse_date(outcome.get("evaluation_as_of_date"))
            event = _mapping(_mapping(payload[rights.PROVENANCE_KEY]).get("event"))
            if (not research_window or candidate_market != "TW" or not candidate_symbol.endswith(".TW")
                    or event.get("symbol") != candidate_symbol or benchmark_symbol != "TAIEX"
                    or outcome.get("status") != "validated" or not target or not cutoff or not signal_date < target <= cutoff
                    or (existing is not None and
                        (existing.status != "skipped" or existing.skip_reason in terminal_skip_reasons))):
                continue
            if require_existing_conflict and (
                target != cutoff or existing is None or existing.skip_reason != rights.CONFLICT_REASON
                or existing.signal_date != signal_date or existing.benchmark_symbol != benchmark_symbol
                or existing.outcome.get("expected_target_date") != target.isoformat()
                or existing.evaluation_as_of_date is None or existing.evaluation_as_of_date < target
            ):
                continue
        if official_terminal or rights.PROVENANCE_KEY in payload:
            # Recheck the canonical scoring run after external reads, while saving only the selected identity.
            if session.scalar(select(DailyRadarCandidate.id).where(
                DailyRadarCandidate.id == int(candidate_id),
                DailyRadarCandidate.run_id.in_(canonical_radar_run_ids(
                    market=candidate_market, start_date=signal_date, end_date=signal_date,
                )),
            )) is None:
                continue
        if outcome.get("status") == "skipped":
            payload = dict(outcome.get("outcome") or {}) | {"skip_reason": outcome.get("skip_reason")}
        if existing is None:
            existing = DailyRadarForwardValidationResult(
                candidate_id=int(candidate_id),
                window_days=int(outcome["window_days"]),
                validation_version=str(outcome["validation_version"]),
                status=str(outcome["status"]),
                signal_date=signal_date,
                target_date=_parse_date(outcome.get("target_date")),
                benchmark_symbol=benchmark_symbol,
                evaluation_as_of_date=_parse_date(outcome.get("evaluation_as_of_date")),
                outcome=payload,
                skip_reason=outcome.get("skip_reason"),
            )
        else:
            existing.status = str(outcome["status"])
            existing.signal_date = signal_date
            existing.target_date = _parse_date(outcome.get("target_date"))
            existing.benchmark_symbol = benchmark_symbol
            existing.evaluation_as_of_date = _parse_date(outcome.get("evaluation_as_of_date"))
            existing.outcome = payload
            existing.skip_reason = outcome.get("skip_reason")
            # A retry is an attempt even when its error payload is unchanged.
            existing.updated_at = datetime.now(timezone.utc)
        session.add(existing)
        written += 1
        if outcome.get("status") == "validated":
            validated += 1
        else:
            skipped += 1
            if outcome.get("skip_reason") in terminal_skip_reasons:
                terminal_skipped += 1
            else:
                retryable_skipped += 1
    session.flush()
    return {
        **({"preserved_conflicts": preserved_conflicts} if preserved_conflicts else {}),
        "records_written": written,
        "validated_count": validated,
        "skipped_count": skipped,
        "retryable_skipped_count": retryable_skipped,
        "terminal_skipped_count": terminal_skipped,
    }


def _summary_outcome(column, dialect):
    """Remove archived repair inputs in SQL, before JSON reaches the process.

    Keep current input identity, terminal/action proofs and repair ownership.
    Repair manifests, write revisions and rollback use full ORM snapshots,
    never this projection. No evidence is changed in the database.
    """
    if dialect == 'postgresql':
        from sqlalchemy.dialects.postgresql import array
        return (column.op('-')('reviewed_official_window')
                .op('#-')(array(['historical_repair', 'prior_evidence']))
                .op('#-')(array(['validation_price_evidence', 'stock']))
                .op('#-')(array(['validation_price_evidence', 'benchmark'])))
    if dialect == 'sqlite':
        return func.json_remove(column, '$.reviewed_official_window',
                                '$.historical_repair.prior_evidence', '$.validation_price_evidence.stock',
                                '$.validation_price_evidence.benchmark', type_=JSON)
    raise ValueError('unsupported_validation_summary_dialect')


def _public_outcome_columns(outcome, dialect, *, include_price_evidence):
    fields = ('forward_return_pct', 'excess_return_vs_benchmark_pct', 'max_adverse_excursion_pct',
              'entry_price', 'target_price', 'benchmark_return_pct', 'cash_dividends_excluded',
              'cash_dividend_in_window', 'corporate_action_sources',
              'total_return_pct', 'total_excess_return_vs_benchmark_pct', 'stop_loss_simulation',
              'return_basis', 'price_basis', 'entry_date', 'validation_input', 'validation_window',
              'observation_diagnostic')
    record = None
    if dialect == 'postgresql':
        from sqlalchemy.dialects.postgresql import JSONB
        # Unpack the compressed outcome once, keeping booleans, numbers and objects as JSONB.
        keys = fields + ('historical_repair', 'official_rights_recovery', 'official_corporate_action',
                         'reviewed_official_window')
        if include_price_evidence:
            keys += ('validation_price_evidence',)
        record = (func.jsonb_to_record(outcome).table_valued(*(column(key, JSONB) for key in keys))
                  .render_derived(with_types=True).lateral('j'))
        source = record.c
        pairs = [part for key in fields for part in (key, source[key])]
        repair = source.historical_repair
        metadata = case((func.jsonb_typeof(repair) == 'object', repair.op('-')('prior_evidence')), else_=repair)
        payload = func.jsonb_build_object(*pairs, 'historical_repair', metadata, type_=JSONB)
        # jsonb_to_record maps both missing and explicit JSON null to SQL NULL.
        has_window = or_(source.validation_window.is_not(None), outcome.op('?')('validation_window'))
    elif dialect == 'sqlite':
        # The JSON arrow preserves booleans and nested objects inside json_object.
        source = outcome
        pairs = [part for key in fields for part in (key, source.op('->')(f'$.{key}'))]
        metadata = func.json_remove(source.op('->')('$.historical_repair'), '$.prior_evidence')
        payload = func.json_object(*pairs, 'historical_repair', metadata, type_=JSON)
        has_window = func.json_type(source, '$.validation_window').is_not(None)
    else:
        raise ValueError('unsupported_validation_summary_dialect')
    # A missing identity may use legacy session evidence. An explicit null is invalid.
    columns = (payload.label('outcome'), has_window.label('has_window_identity'),
               source['official_rights_recovery']['session_dates'].label('rights_sessions'),
               source['official_corporate_action']['session_dates'].label('action_sessions'),
               source['reviewed_official_window']['session_dates'].label('window_session_dates'))
    if include_price_evidence:
        # Keep event dates and adjustment evidence without loading the frozen price arrays.
        proof = source['validation_price_evidence']
        columns += (proof['events'].label('locked_price_events'),
                    proof['factors'].label('locked_price_factors'),
                    proof['rights_terms'].label('locked_rights_terms'))
    return record, columns


def persisted_forward_validation_outcomes(
    session: Session,
    candidates: Iterable[Mapping[str, Any]],
    *,
    windows: Sequence[int],
    as_of_date: date,
    validation_version: str = FORWARD_VALIDATION_VERSION,
    evaluated_by_cutoff: bool = False,
    summary_fields_only: bool = False,
    candidate_revisions: dict[str, str] | None = None,
    preserve_origin_drift: bool = False,
) -> list[dict[str, Any]]:
    """Read saved windows. A shared revision cache belongs to this candidate snapshot batch only."""
    candidate_by_id = {
        int(candidate["candidate_id"]): dict(candidate)
        for candidate in candidates
        if candidate.get("candidate_id") is not None
    }
    if not candidate_by_id:
        return []
    active_windows = _ordered_positive_values(windows)
    model = DailyRadarForwardValidationResult
    dialect = session.get_bind().dialect.name
    if summary_fields_only:
        record, payload_columns = _public_outcome_columns(
            model.outcome, dialect, include_price_evidence=validation_version == rights.RESEARCH_VERSION)
    else:
        record = None
        payload_columns = (_summary_outcome(model.outcome, dialect).label('outcome'),
                           model.outcome['reviewed_official_window']['session_dates'].label('window_session_dates'))
    candidate_filter = (model.candidate_id == any_(literal(list(candidate_by_id), type_=ARRAY(Integer)))
                        if dialect == 'postgresql' else model.candidate_id.in_(candidate_by_id))
    query = (
        select(model.candidate_id, model.signal_date, model.window_days, model.validation_version,
               model.benchmark_symbol, model.evaluation_as_of_date, model.status, model.target_date,
               model.skip_reason, *payload_columns)
        .where(candidate_filter, model.window_days.in_(active_windows), model.validation_version == validation_version)
    )
    if record is not None:
        query = query.join_from(model, record, true())
    if evaluated_by_cutoff:
        query = query.where(or_(model.evaluation_as_of_date.is_(None), model.evaluation_as_of_date <= as_of_date))
    results = session.execute(query)
    outcomes: list[dict[str, Any]] = []
    for result in results:
        candidate = candidate_by_id[result.candidate_id]
        candidate_signal_date = _parse_date(candidate.get("record_date"))
        expected_benchmark = candidate_forward_validation_benchmark_symbol(
            candidate.get("input_snapshot")
        )
        if (
            result.status not in {"validated", "skipped"}
            or candidate_signal_date is None
            or result.signal_date != candidate_signal_date
            or result.benchmark_symbol != expected_benchmark
        ):
            continue
        if (
            result.status == "validated"
            and (result.target_date is None or result.target_date > as_of_date)
        ):
            continue
        if (
            result.status == "skipped"
            and (
                result.evaluation_as_of_date is None
                or result.evaluation_as_of_date > as_of_date
            )
        ):
            continue
        payload = dict(result.outcome or {})
        if summary_fields_only:
            if not result.has_window_identity:
                payload.pop('validation_window')
            legacy_sessions = [days for days in (result.rights_sessions, result.action_sessions) if days is not None]
            extra = {'additional_window_session_dates': legacy_sessions} if legacy_sessions else {}
            # Preserve the original public projection for rows without these optional fields.
            for key in ('cash_dividend_in_window', 'corporate_action_sources'):
                if payload.get(key) is None:
                    payload.pop(key, None)
            if validation_version == rights.RESEARCH_VERSION:
                extra.update(locked_price_events=result.locked_price_events,
                             locked_price_factors=result.locked_price_factors,
                             locked_rights_terms=result.locked_rights_terms)
        else:
            extra = {'candidate_snapshot': dict(DAILY_RADAR_FORWARD_ADAPTER.candidate_snapshot(candidate))}
        outcomes.append(
            {
                "candidate_id": result.candidate_id,
                "symbol": str(candidate.get("symbol") or ""),
                "signal_date": result.signal_date.isoformat(),
                "window_days": result.window_days,
                "validation_version": result.validation_version,
                "benchmark_symbol": result.benchmark_symbol,
                "evaluation_as_of_date": (
                    result.evaluation_as_of_date.isoformat()
                    if result.evaluation_as_of_date
                    else None
                ),
                **extra,
                "status": result.status,
                "target_date": result.target_date.isoformat() if result.target_date else None,
                "skip_reason": result.skip_reason,
                "outcome": payload,
                "window_session_dates": result.window_session_dates,
            }
        )
    outcomes.sort(key=lambda row: (row["signal_date"], row["candidate_id"], row["window_days"]))
    # Only the inventory classifier needs the original validated status to
    # distinguish repairable diagnostics. Reports still reject stale proofs.
    return checked_validation_inputs(candidate_by_id.values(), outcomes, revisions=candidate_revisions,
        preserve_origin_drift=preserve_origin_drift and validation_version == FORWARD_VALIDATION_VERSION)


def default_due_start_date(as_of_date: date, max_window: int = max(DEFAULT_FORWARD_WINDOWS)) -> date:
    return shared_forward_validation.default_due_start_date(as_of_date, max_window)


def due_windows_by_candidate(
    candidates: Iterable[Mapping[str, Any]],
    *,
    as_of_date: date,
    windows: Sequence[int],
    price_series_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    benchmark_prices: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, list[int]]:
    return shared_forward_validation.due_windows_by_candidate(
        candidates,
        adapter=DAILY_RADAR_FORWARD_ADAPTER,
        as_of_date=as_of_date,
        windows=windows,
        price_series_by_symbol=price_series_by_symbol,
        benchmark_prices=benchmark_prices,
    )


def exclude_persisted_daily_radar_windows(
    session: Session,
    windows_by_candidate: Mapping[str, Sequence[int]],
    *,
    validation_version: str = FORWARD_VALIDATION_VERSION,
    benchmark_symbol: str = DEFAULT_BENCHMARK_SYMBOL,
    terminal_skip_reasons=SIGNAL_TERMINAL_REASONS,
    as_of_date: date | None = None,
    calendar=None,
) -> dict[str, list[int]]:
    candidate_ids = [
        int(key.removeprefix("id:"))
        for key in windows_by_candidate
        if key.startswith("id:") and key.removeprefix("id:").isdigit()
    ]
    if not candidate_ids:
        return {
            key: list(windows)
            for key, windows in windows_by_candidate.items()
            if windows
        }
    dialect = session.get_bind().dialect.name
    payload = DailyRadarForwardValidationResult.outcome
    # A legacy marker containing only prior_evidence is still nonempty/owned
    # after its large value is omitted. Test key existence, including JSON null.
    prior_present = (payload['historical_repair'].has_key('prior_evidence') if dialect == 'postgresql'
                     else func.json_type(payload, '$.historical_repair.prior_evidence').is_not(None))
    def complete_window(row):
        if row["skip_reason"] in ENTRY_REASONS:
            from ai_stock_sentinel.daily_radar.terminal_integrity import entry_matches_calendar
            return validation_version == rights.RESEARCH_VERSION and entry_matches_calendar(
                row, calendar, symbol=row["symbol"], signal=row["run_date"])
        if validation_version == FORWARD_VALIDATION_VERSION and row['skip_reason'] in corporate_actions.TERMINAL_REASONS:
            from ai_stock_sentinel.daily_radar.signal_action_evidence import matches_calendar
            return matches_calendar(row, calendar, symbol=row['symbol'], signal=row['run_date'], cutoff=row['evaluation_as_of_date'],
                                    published_close=row['published_close'])
        if row["skip_reason"] == "trading_terminated_in_window" and "official_tpex_delisting" in _mapping(row["outcome"]):
            from ai_stock_sentinel.daily_radar.trading_status import expected_target
            target = expected_target(calendar, row["run_date"], row["window_days"], row["evaluation_as_of_date"])
            return (row["status"] == "skipped" and target is not None and _parse_date(row["target_date"]) == target
                    and row["outcome"].get("expected_target_date") == str(target))
        if row["skip_reason"] == NO_TRADE_REASON:
            from ai_stock_sentinel.daily_radar.trading_status import expected_target
            target = expected_target(calendar, row["run_date"], row["window_days"], row["evaluation_as_of_date"])
            return (row["status"] == "skipped" and target is not None and _parse_date(row["target_date"]) == target
                    and _mapping(row["outcome"]).get("expected_target_date") == str(target)
                    and matches_no_trade(_mapping(row["outcome"]).get(NO_TRADE_KEY), symbol=row["symbol"], target=target))
        if row['skip_reason'] == 'target_session_suspended':
            from ai_stock_sentinel.daily_radar.trading_status import KEY, matches
            from ai_stock_sentinel.daily_radar.trading_status import expected_target
            target = expected_target(calendar, row['run_date'], row['window_days'], as_of_date or row['evaluation_as_of_date'])
            return (row['status'] == 'skipped' and target is not None and _parse_date(row['target_date']) == target
                    and row['evaluation_as_of_date'] is not None and row['evaluation_as_of_date'] >= target
                    and matches(_mapping(row['outcome']).get(KEY), symbol=row['symbol'], target=target))
        if row['status'] != 'validated' or row['historical_prior_present'] or _mapping(row['outcome']).get('historical_repair'):
            return True  # Reviewed rows require explicit manual repair, never ordinary overwrite.
        if benchmark_symbol != 'TAIEX':
            return True  # Do not apply Taiwan sessions to other benchmarks.
        if calendar is None:
            return False
        from ai_stock_sentinel.daily_radar.window_identity import window_error
        expected = [d for d in calendar.sessions if d > row['signal_date']][:row['window_days']]
        return len(expected) == row['window_days'] and window_error(row, signal=row['signal_date'], sessions=expected,
            basis='next_open' if validation_version.startswith('daily-radar-next-open') else 'signal_close') is None
    terminal = {
        (row["candidate_id"], row["window_days"])
        for row in session.execute(
            select(
                DailyRadarForwardValidationResult.candidate_id,
                DailyRadarForwardValidationResult.window_days,
                DailyRadarForwardValidationResult.signal_date,
                DailyRadarForwardValidationResult.benchmark_symbol,
                DailyRadarForwardValidationResult.status,
                DailyRadarForwardValidationResult.evaluation_as_of_date,
                DailyRadarForwardValidationResult.skip_reason,
                DailyRadarForwardValidationResult.target_date,
                _summary_outcome(payload, dialect).label('outcome'),
                prior_present.label('historical_prior_present'),
                DailyRadarCandidate.symbol,
                DailyRadarRun.run_date,
                _candidate_benchmark_column().label("candidate_benchmark"),
                DailyRadarCandidate.input_snapshot["ohlcv"]["close"].as_string().label("published_close"),
            )
            .join(DailyRadarCandidate, DailyRadarForwardValidationResult.candidate_id == DailyRadarCandidate.id)
            .join(DailyRadarRun, DailyRadarCandidate.run_id == DailyRadarRun.id)
            .where(
                DailyRadarForwardValidationResult.candidate_id.in_(candidate_ids),
                DailyRadarForwardValidationResult.validation_version == validation_version,
            )
            .execution_options(yield_per=128)
        ).mappings()
        if (
            complete_window(row) and row["signal_date"] == row["run_date"]
            and row["benchmark_symbol"] == benchmark_symbol
            and row["benchmark_symbol"] == str(row["candidate_benchmark"] or DEFAULT_BENCHMARK_SYMBOL)
            and (as_of_date is None
                 or (row["status"] == "validated" and row["target_date"] is not None
                     and row["target_date"] <= as_of_date)
                 or (row["status"] == "skipped" and row["evaluation_as_of_date"] is not None
                     and row["evaluation_as_of_date"] <= as_of_date))
            and (row["skip_reason"] != "trading_terminated_in_window" or _proven_termination(
                symbol=row["symbol"], signal_date=row["signal_date"], target_date=row["target_date"],
                evaluation_date=row["evaluation_as_of_date"], payload=row["outcome"],
            ))
            and (
                row["status"] == "validated"
                or bool(_mapping(row["outcome"]).get("historical_repair"))
                or bool(row['historical_prior_present'])
                or (
                    row["status"] == "skipped"
                    and row["evaluation_as_of_date"] is not None
                    and row["skip_reason"] in terminal_skip_reasons
                )
            )
        )
    }
    pending: dict[str, list[int]] = {}
    for key, windows in windows_by_candidate.items():
        if key.startswith("id:") and key.removeprefix("id:").isdigit():
            candidate_id = int(key.removeprefix("id:"))
            remaining = [
                int(window)
                for window in windows
                if (candidate_id, int(window)) not in terminal
            ]
        else:
            remaining = [int(window) for window in windows]
        if remaining:
            pending[key] = remaining
    return pending


def symbols_requiring_forward_price_refresh(
    candidates: Iterable[Mapping[str, Any]],
    *,
    windows_by_candidate: Mapping[str, Sequence[int]],
    price_series_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]],
    benchmark_prices: Sequence[Mapping[str, Any]] | None = None,
    as_of_date: date,
) -> list[str]:
    return shared_forward_validation.symbols_requiring_forward_price_refresh(
        candidates,
        windows_by_candidate=windows_by_candidate,
        price_series_by_symbol=price_series_by_symbol,
        benchmark_prices=benchmark_prices,
        as_of_date=as_of_date,
    )


def benchmark_requires_forward_price_refresh(
    candidates: Iterable[Mapping[str, Any]],
    *,
    windows_by_candidate: Mapping[str, Sequence[int]],
    benchmark_prices: Sequence[Mapping[str, Any]],
    as_of_date: date,
) -> bool:
    return shared_forward_validation.benchmark_requires_forward_price_refresh(
        candidates,
        windows_by_candidate=windows_by_candidate,
        benchmark_prices=benchmark_prices,
        as_of_date=as_of_date,
    )


def merge_price_series(
    existing: Mapping[str, Sequence[Mapping[str, Any]]],
    fetched: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    return shared_forward_validation.merge_price_series(existing, fetched)


def write_report(report: Mapping[str, Any], path: str | Path) -> None:
    Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _sample_summary(
    candidates: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    windows: Sequence[int],
) -> dict[str, Any]:
    validated_by_window = Counter(int(outcome["window_days"]) for outcome in outcomes if outcome["status"] == "validated")
    skipped_by_window = Counter(int(outcome["window_days"]) for outcome in outcomes if outcome["status"] == "skipped")
    return {
        "candidate_count": len(candidates),
        "window_count": len(windows),
        "evaluated_sample_count": len(outcomes),
        "validated_sample_count": sum(validated_by_window.values()),
        "skipped_sample_count": sum(skipped_by_window.values()),
        "validated_by_window": {str(window): validated_by_window[window] for window in windows},
        "skipped_by_window": {str(window): skipped_by_window[window] for window in windows},
    }


def _selection_diagnostics(
    outcomes: Sequence[Mapping[str, Any]],
    windows: Sequence[int],
    *,
    hit_threshold_pct: float,
) -> dict[str, dict[str, Any]]:
    diagnostics: dict[str, dict[str, Any]] = {}
    for window in windows:
        rows = [row for row in outcomes if int(row.get("window_days") or 0) == window]
        selected = [row for row in rows if _selection_status(row) == "selected"]
        comparable_shadow = [
            row
            for row in rows
            if _selection_status(row) == "shadow" and _shadow_cohort(row) == "comparable"
        ]
        eligibility_audit = [
            row
            for row in rows
            if _selection_status(row) == "shadow" and _shadow_cohort(row) == "eligibility_audit"
        ]
        selected_valid = _validated_rows(selected)
        comparable_valid = _validated_rows(comparable_shadow)
        comparable_pool = selected_valid + comparable_valid
        diagnostics[str(window)] = {
            "population_scope": "selected_plus_comparable_shadow_within_daily_universe",
            "selected_validation": _validation_summary(selected),
            "comparable_shadow_validation": _validation_summary(comparable_shadow),
            "eligibility_audit_validation": _validation_summary(eligibility_audit),
            "absolute_positive": _conditional_selection_metric(
                selected_valid,
                comparable_valid,
                hit=lambda row: _is_hit(row),
            ),
            "benchmark_outperformance": _conditional_selection_metric(
                selected_valid,
                comparable_valid,
                hit=lambda row: _is_benchmark_outperformance(row, hit_threshold_pct),
            ),
            "validated_selected_share_within_comparable_pool": _ratio(
                len(selected_valid),
                len(comparable_pool),
            ),
        }
    return diagnostics


def _selection_status(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("selection_status") or "selected")


def _shadow_cohort(outcome: Mapping[str, Any]) -> str:
    snapshot = _mapping(outcome.get("candidate_snapshot"))
    explicit = str(snapshot.get("shadow_cohort") or "")
    if explicit in {"comparable", "eligibility_audit"}:
        return explicit
    reason_codes = set(_prefilter_reason_codes(outcome))
    if reason_codes.intersection({"low_liquidity", "min_price"}):
        return "eligibility_audit"
    return "comparable"


def _validated_rows(outcomes: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [row for row in outcomes if row.get("status") == "validated"]


def _validation_summary(outcomes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    attempted_count = len(outcomes)
    validated_count = sum(row.get("status") == "validated" for row in outcomes)
    skipped = [row for row in outcomes if row.get("status") == "skipped"]
    skip_reasons = Counter(str(row.get("skip_reason") or "unknown") for row in skipped)
    return {
        "attempted_count": attempted_count,
        "validated_count": validated_count,
        "skipped_count": len(skipped),
        "validation_rate": _ratio(validated_count, attempted_count),
        "skip_rate": _ratio(len(skipped), attempted_count),
        "skip_reasons": dict(sorted(skip_reasons.items())),
    }


def _conditional_selection_metric(
    selected: Sequence[Mapping[str, Any]],
    comparable_shadow: Sequence[Mapping[str, Any]],
    *,
    hit: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any]:
    selected_hits = sum(bool(hit(row)) for row in selected)
    shadow_hits = sum(bool(hit(row)) for row in comparable_shadow)
    observed_positive_count = selected_hits + shadow_hits
    return {
        "selected_hit_count": selected_hits,
        "comparable_shadow_hit_count": shadow_hits,
        "conditional_selected_precision": _ratio(selected_hits, len(selected)),
        "conditional_recall_within_observed_comparable_pool": _ratio(
            selected_hits,
            observed_positive_count,
        ),
        "observed_comparable_shadow_miss_share": _ratio(
            shadow_hits,
            observed_positive_count,
        ),
    }


def _is_hit(outcome: Mapping[str, Any]) -> bool:
    return _mapping(outcome.get("outcome")).get("hit_above_threshold") is True


def _is_benchmark_outperformance(outcome: Mapping[str, Any], threshold_pct: float) -> bool:
    excess_return = _float_or_none(
        _mapping(outcome.get("outcome")).get("excess_return_vs_benchmark_pct")
    )
    return excess_return is not None and excess_return > threshold_pct


def _grouped_outcomes(
    outcomes: Sequence[Mapping[str, Any]],
    dimension: Any,
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[int, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for outcome in outcomes:
        values = dimension(outcome)
        if isinstance(values, str):
            values = [values]
        for value in values:
            grouped[str(value)][int(outcome["window_days"])].append(outcome)
    return {
        group: {
            str(window): _aggregate_outcomes(rows)
            for window, rows in sorted(windows.items())
        }
        for group, windows in sorted(grouped.items())
    }


def _aggregate_outcomes(outcomes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [dict(_mapping(outcome.get("outcome"))) for outcome in outcomes]
    forward_returns = [_float(row.get("forward_return_pct")) for row in rows]
    excess_returns = [_float(row.get("excess_return_vs_benchmark_pct")) for row in rows]
    mfe = [_float(row.get("max_favorable_excursion_pct")) for row in rows]
    mae = [_float(row.get("max_adverse_excursion_pct")) for row in rows]
    positives = [value for value in forward_returns if value > 0]
    negatives = [value for value in forward_returns if value < 0]
    known_defense = [row for row in rows if row.get("close_below_defense_reference") is not None]
    close_below_count = sum(1 for row in known_defense if row.get("close_below_defense_reference") is True)
    return {
        "sample_count": len(rows),
        "average_forward_return_pct": _average(forward_returns),
        "average_excess_return_vs_benchmark_pct": _average(excess_returns),
        "average_max_favorable_excursion_pct": _average(mfe),
        "average_max_adverse_excursion_pct": _average(mae),
        "close_below_defense_reference_count": close_below_count,
        "close_below_defense_reference_ratio": _ratio(close_below_count, len(known_defense)),
        "hit_rate_above_threshold": _ratio(sum(1 for row in rows if row.get("hit_above_threshold") is True), len(rows)),
        "profit_factor_like_ratio": _profit_factor_like_ratio(positives, negatives),
    }


def _ablation_candidates(outcomes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    rule_groups = _grouped_outcomes(outcomes, _matched_rule_codes)
    for rule_id, windows in rule_groups.items():
        for window, metrics in windows.items():
            sample_count = int(metrics.get("sample_count") or 0)
            average_excess = metrics.get("average_excess_return_vs_benchmark_pct")
            if sample_count < 5 or (average_excess is not None and float(average_excess) < 0):
                rows.append(
                    {
                        "dimension": "matched_rule_code",
                        "value": rule_id,
                        "window_days": int(window),
                        "sample_count": sample_count,
                        "average_excess_return_vs_benchmark_pct": average_excess,
                        "reason": "low_sample_or_negative_excess_diagnostic_only",
                    }
                )
    return sorted(rows, key=lambda row: (row["value"], row["window_days"]))


def _candidate_dimensions(candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "primary_bucket": _primary_bucket_from_candidate(candidate),
        "secondary_buckets": _secondary_buckets_from_candidate(candidate),
        "matched_rule_codes": _matched_rule_codes_from_candidate(candidate),
        "risk_labels": _risk_labels_from_candidate(candidate),
        "market_regime": _market_regime_from_candidate(candidate),
        "relative_strength_bucket": _relative_strength_bucket_from_candidate(candidate),
        "repeat_status": str(candidate.get("repeat_status") or "unknown"),
        "score_decile": _score_decile_from_candidate(candidate),
        "data_freshness_status": _data_freshness_status(candidate),
        "selection_status": str(candidate.get("selection_status") or "selected"),
        "shadow_cohort": candidate.get("shadow_cohort"),
        "prefilter_status": str(candidate.get("prefilter_status") or "accepted"),
        "prefilter_reason_codes": [
            str(reason.get("code") or "")
            for reason in candidate.get("prefilter_reasons") or []
            if isinstance(reason, Mapping) and str(reason.get("code") or "")
        ],
    }


def _primary_bucket(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("primary_bucket") or "unknown")


def _secondary_buckets(outcome: Mapping[str, Any]) -> list[str]:
    values = _mapping(outcome.get("candidate_snapshot")).get("secondary_buckets")
    return list(values) if isinstance(values, list) and values else ["none"]


def _matched_rule_codes(outcome: Mapping[str, Any]) -> list[str]:
    values = _mapping(outcome.get("candidate_snapshot")).get("matched_rule_codes")
    return list(values) if isinstance(values, list) and values else ["none"]


def _risk_labels(outcome: Mapping[str, Any]) -> list[str]:
    values = _mapping(outcome.get("candidate_snapshot")).get("risk_labels")
    return list(values) if isinstance(values, list) and values else ["none"]


def _prefilter_reason_codes(outcome: Mapping[str, Any]) -> list[str]:
    values = _mapping(outcome.get("candidate_snapshot")).get("prefilter_reason_codes")
    return list(values) if isinstance(values, list) and values else ["none"]


def _market_regime(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("market_regime") or "unknown")


def _relative_strength_bucket(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("relative_strength_bucket") or "unknown")


def _repeat_status(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("repeat_status") or "unknown")


def _score_decile(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("score_decile") or "unknown")


def _data_freshness_status_from_outcome(outcome: Mapping[str, Any]) -> str:
    return str(_mapping(outcome.get("candidate_snapshot")).get("data_freshness_status") or "unknown")


def _primary_bucket_from_candidate(candidate: Mapping[str, Any]) -> str:
    return str(candidate.get("primary_bucket") or "unknown")


def _secondary_buckets_from_candidate(candidate: Mapping[str, Any]) -> list[str]:
    values = candidate.get("secondary_buckets")
    return [str(value) for value in values] if isinstance(values, list) and values else ["none"]


def _matched_rule_codes_from_candidate(candidate: Mapping[str, Any]) -> list[str]:
    codes: list[str] = []
    for rule in _as_list(candidate.get("matched_rules")):
        if isinstance(rule, Mapping):
            codes.append(str(rule.get("rule_id") or "unknown_rule"))
        else:
            codes.append(str(rule))
    return codes or ["none"]


def _risk_labels_from_candidate(candidate: Mapping[str, Any]) -> list[str]:
    values = candidate.get("risk_labels")
    return [str(value) for value in values] if isinstance(values, list) and values else ["none"]


def _market_regime_from_candidate(candidate: Mapping[str, Any]) -> str:
    input_snapshot = _mapping(candidate.get("input_snapshot"))
    market = _mapping(input_snapshot.get("market_context"))
    score_market = _mapping(_mapping(_mapping(candidate.get("score_breakdown")).get("market_context")).get("details"))
    return str(market.get("regime") or score_market.get("regime") or "unknown")


def _relative_strength_bucket_from_candidate(candidate: Mapping[str, Any]) -> str:
    relative_strength = _mapping(_mapping(candidate.get("score_breakdown")).get("relative_strength"))
    freshness = str(relative_strength.get("freshness") or "")
    if freshness and freshness != "fresh":
        return freshness
    value = relative_strength.get("relative_value")
    if value is None:
        return "missing"
    numeric = _float(value)
    if numeric >= 0.02:
        return "positive"
    if numeric <= -0.02:
        return "negative"
    return "neutral"


def _score_decile_from_candidate(candidate: Mapping[str, Any]) -> str:
    score = _int(candidate.get("observation_score"))
    lower = min(90, max(0, (score // 10) * 10))
    upper = lower + 9
    return f"{lower:02d}-{upper:02d}"


def _data_freshness_status(candidate: Mapping[str, Any]) -> str:
    if "data_gap" in set(_risk_labels_from_candidate(candidate)):
        return "data_gap"
    signal_date = _parse_date(candidate.get("record_date"))
    ohlcv_date = _parse_date(_mapping(candidate.get("data_dates")).get("ohlcv"))
    if signal_date is not None and ohlcv_date is not None and ohlcv_date < signal_date:
        return "stale"
    if ohlcv_date is None:
        return "unknown"
    return "fresh"


def _candidate_snapshot(row: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = {field: row[field] for field in (
        "candidate_id", "run_id", "symbol", "name", "daily_selected_pool_count", "primary_bucket",
        "observation_score", "repeat_status", "selection_status", "prefilter_status", "shadow_cohort",
    )}
    snapshot["record_date"] = row["run_date"].isoformat()
    for field in ("secondary_buckets", "risk_labels", "matched_rules", "prefilter_reasons"):
        snapshot[field] = list(row[field] or [])
    for field in ("bucket_scores", "data_dates"):
        snapshot[field] = dict(row[field] or {})
    snapshot["score_breakdown"] = {
        "relative_strength": {"freshness": row["relative_freshness"], "relative_value": row["relative_value"]},
        "market_context": {"details": {"regime": row["score_market_regime"]}},
    }
    snapshot["input_snapshot"] = {
        "ohlcv": {"close": row["close"]},
        "indicators": {field: row[field] for field in ("support_level", "resistance_level", "ma20", "ma60")},
        "versions": row["versions"] or {},
        "selection_version": row["selection_version"],
        "market_context": {"regime": row["market_regime"]},
        "replay_input": {"market_context": {"benchmark": {"symbol": row["candidate_benchmark"]}}},
    }
    return snapshot


def _entry_price(candidate: Mapping[str, Any], prices: Mapping[date, Mapping[str, float]], signal_date: date) -> float | None:
    snapshot_close = _float_or_none(_mapping(_mapping(candidate.get("input_snapshot")).get("ohlcv")).get("close"))
    if snapshot_close is not None and snapshot_close > 0:
        return snapshot_close
    return _close_on(prices, signal_date)


def _close_on(prices: Mapping[date, Mapping[str, float]], row_date: date) -> float | None:
    row = prices.get(row_date)
    if row is None:
        return None
    return row.get("close")


def _defense_reference(candidate: Mapping[str, Any]) -> dict[str, Any]:
    indicators = _mapping(_mapping(candidate.get("input_snapshot")).get("indicators"))
    for source in ("support_level", "ma20", "ma60"):
        value = _float_or_none(indicators.get(source))
        if value is not None and value > 0:
            return {"source": source, "value": _round(value)}
    return {"source": None, "value": None}


def _profit_factor_like_ratio(positives: Sequence[float], negatives: Sequence[float]) -> float | None:
    if not positives and not negatives:
        return None
    downside = abs(sum(negatives))
    if downside == 0:
        return None if not positives else round(float(sum(positives)), 4)
    return _round(float(sum(positives)) / downside)


def _average(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return _round(sum(values) / len(values))


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return _round(numerator / denominator)


def _ordered_positive_values(values: Sequence[int]) -> list[int]:
    return sorted({int(value) for value in values if int(value) > 0})


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return []


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _float(value: Any) -> float:
    parsed = _float_or_none(value)
    return parsed if parsed is not None else 0.0


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    return int(value)


def _round(value: float) -> float:
    return round(float(value), 4)


DAILY_RADAR_FORWARD_ADAPTER = ForwardValidationAdapter(
    candidate_snapshot=_candidate_dimensions,
    entry_price=_entry_price,
    defense_reference=_defense_reference,
    freshness_status=_data_freshness_status,
    reject_price_conflicts=True,
)


__all__ = [
    "DAILY_RADAR_FORWARD_ADAPTER",
    "DEFAULT_BENCHMARK_SYMBOL",
    "DEFAULT_FORWARD_WINDOWS",
    "FORWARD_VALIDATION_REPORT_VERSION",
    "FORWARD_VALIDATION_VERSION",
    "ForwardValidationEvaluation",
    "build_forward_validation_report",
    "build_forward_validation_report_from_outcomes",
    "candidate_forward_validation_benchmark_symbol",
    "default_due_start_date",
    "due_windows_by_candidate",
    "exclude_persisted_daily_radar_windows",
    "evaluate_forward_window",
    "forward_validation_candidates_from_runs",
    "forward_validation_fixture_inputs",
    "load_forward_prices_from_fixture",
    "load_benchmark_prices_from_prepared_market_context",
    "load_price_series_from_raw_data",
    "persisted_forward_validation_outcomes",
    "benchmark_requires_forward_price_refresh",
    "merge_price_series",
    "shared_observation_origin",
    "symbols_requiring_forward_price_refresh",
    "upsert_forward_validation_results",
    "validate_forward_validation_benchmark",
    "write_report",
]
