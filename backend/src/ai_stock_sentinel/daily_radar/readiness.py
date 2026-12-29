"""Read-only operational inventory; execution success is not data readiness."""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from functools import lru_cache

from fastapi import HTTPException
from sqlalchemy import select, func, inspect

from ai_stock_sentinel.calibration.forward_validation import parse_date
from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.dependencies import DAILY_RADAR_REQUIRED_REFRESH_STEPS
from ai_stock_sentinel.daily_radar.forward_validation import (
    FORWARD_VALIDATION_VERSION, SIGNAL_TERMINAL_REASONS, forward_validation_candidates_from_runs,
    persisted_forward_validation_outcomes,
)
from ai_stock_sentinel.daily_radar.market_session import require_prepared_open_session
from ai_stock_sentinel.daily_radar.observation_validation import (
    OBSERVATION_DIAGNOSTIC_VERSION, EVENT_STATUSES, canonical_radar_run_ids,
)
from ai_stock_sentinel.daily_radar.pipeline_support import _require_complete_daily_radar_raw_rows
from ai_stock_sentinel.daily_radar.repository import (
    get_daily_radar_prepared_run, get_final_raw_data_rows_for_symbols,
)
from ai_stock_sentinel.daily_radar.research_validation import (
    RESEARCH_VALIDATION_VERSION, RESEARCH_TERMINAL_REASONS, RESEARCH_PRICE_BASIS,
)
from ai_stock_sentinel.daily_radar.trading_calendar import CalendarEvidenceIndex, load_calendar, stored_calendars
from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
from ai_stock_sentinel.daily_radar.trading_status import ENTRY_REASONS, HISTORICAL_CMODE_UNAVAILABLE, NO_TRADE_REASON
from ai_stock_sentinel.daily_radar.validation_inputs import (
    has_prior_observation, observation_origin_only_drift, validation_candidate_revision, validation_inputs_match,
    ORIGIN_SHIFTED, UNVERIFIED,
)
from ai_stock_sentinel.db.models import DailyRadarRun, DailyRadarCandidate, RadarInputManifest
from ai_stock_sentinel.radar_gap_contract import digest, validation_gap_key

_UNSET = object()


def recovery_action(reason):
    """Stable classes consumed by reports and the durable executor."""
    if reason == NO_TRADE_REASON or reason in ENTRY_REASONS:
        return None
    if reason in {"conflicting_price_records", "adjusted_history_changed", "price_basis_mismatch",
                  "research_basis_mismatch", "terminal_evidence_unverified", "calendar_evidence_conflict",
                  "signal_price_anchor_mismatch", "adjustment_factor_unverified", "official_corporate_action_in_window",
                  'calendar_window_unverified', 'newer_validation_result_preserved', HISTORICAL_CMODE_UNAVAILABLE, UNVERIFIED}:
        return "needs_review"
    if reason in {"research_recovery_budget_exhausted", "budget_exhausted", "validation_result_locked"}:
        return "resume"
    if reason in {"missing_observation_diagnostic", "observation_diagnostic_incomplete", ORIGIN_SHIFTED}:
        return "repair_diagnostic"
    if reason in {"official_calendar_unavailable", "calendar_window_mismatch", "non_trading_signal_date"}:
        return "repair_calendar"
    if reason in {"invalid_response", "invalid_research_ohlc"}:
        return "failed_internal"
    return "waiting_provider"


def _needs_diagnostic(candidate):
    origin = candidate.get("observation_origin") or {}
    return (candidate.get("selection_status") == "selected"
            and origin.get("candidate_id") == candidate["candidate_id"] and not has_prior_observation(candidate))


def classify_window(candidate, row, *, basis, window, as_of_date, calendar, require_window=True):
    """One shared readiness decision for reports and persisted work completion."""
    signal = date.fromisoformat(candidate["record_date"])
    calendar_ready = calendar is not None and calendar.through >= as_of_date
    future = [d for d in calendar.sessions if signal < d <= as_of_date] if calendar_ready else []
    target = future[window - 1] if len(future) >= window else None
    reason, state = None, "validated"
    if not calendar_ready:
        state, reason = "unknown_maturity", "official_calendar_unavailable"
    elif signal not in calendar.sessions:
        state, reason = "invalid_window", "non_trading_signal_date"
    elif target is None:
        state = "immature"
    elif row is None:
        state, reason = "missing_outcome", "validation_outcome_missing"
    elif not validation_inputs_match(candidate, row):
        if (basis == 'signal_close' and row.get('validation_version') == FORWARD_VALIDATION_VERSION
                and observation_origin_only_drift(candidate, row)):
            if row.get('target_date') != str(target):
                state, reason = 'invalid_window', 'calendar_window_mismatch'
            else:
                state, reason = 'missing_diagnostic', ORIGIN_SHIFTED
        else:
            state, reason = 'input_unverified', UNVERIFIED
    elif row["status"] == "skipped":
        reason = row["skip_reason"] or "validation_not_available"
        terminal = (reason in RESEARCH_TERMINAL_REASONS if basis == "next_open"
                    else reason in SIGNAL_TERMINAL_REASONS)
        if (terminal or reason in ENTRY_REASONS) and not terminal_evidence_matches(candidate, row, basis=basis,
                sessions=future[:window], as_of_date=as_of_date):
            terminal, reason = False, "terminal_evidence_unverified"
        state = "terminal" if terminal else "retryable"
    elif row["target_date"] != str(target):
        state, reason = "invalid_window", "calendar_window_mismatch"
    elif basis == "next_open" and (
            row["outcome"].get("return_basis") != "next_open"
            or row["outcome"].get("price_basis") != RESEARCH_PRICE_BASIS):
        state, reason = "invalid_window", "research_basis_mismatch"
    elif basis == "signal_close" and _needs_diagnostic(candidate):
        diagnostic = row["outcome"].get("observation_diagnostic") or {}
        if diagnostic.get("status") == "target_session_suspended":
            from ai_stock_sentinel.daily_radar.reviewed_publication_close import has_suspended_target
            if has_suspended_target(candidate, row, target):
                return "terminal", "target_session_suspended", target
        if (diagnostic.get("version") != OBSERVATION_DIAGNOSTIC_VERSION
                or diagnostic.get("status") == "not_first_observation"
                or diagnostic.get("first_seen_date") not in (None, candidate["record_date"])):
            state, reason = "missing_diagnostic", "missing_observation_diagnostic"
        elif (diagnostic.get("status") not in EVENT_STATUSES | {"already_broken_out", "already_invalidated"}
              or diagnostic.get("missing_reason")):
            state, reason = "missing_diagnostic", "observation_diagnostic_incomplete"
    check_window = state == 'validated' or (state == 'missing_diagnostic' and reason == ORIGIN_SHIFTED)
    if require_window and check_window and target is not None:
        from ai_stock_sentinel.daily_radar.window_identity import window_error
        if error := window_error(row, signal=signal, sessions=future[:window], basis=basis):
            state, reason = 'invalid_window', error
    return state, reason, target


def inventory_items(session, *, as_of_date, lookback_days=365, candidate_ids=None, include_gap_revision=False,
                    settle_later_results=False, lock_later_results=False, calendar_start=None,
                    calendar=_UNSET, origins=None, selected_counts=None):
    """Yield every expected window, including absent outcomes and diagnostics.

    Scope is explicit. No price-derived fallback can prove a missing window is
    immature. Caller may aggregate or persist work without truncating inventory.
    """
    start = as_of_date - timedelta(days=lookback_days - 1)
    candidates = forward_validation_candidates_from_runs(
        session, market="TW", start_date=start, end_date=as_of_date, candidate_ids=candidate_ids,
        origins=origins, selected_counts=selected_counts)
    if calendar is _UNSET:  # An explicit None is the batch's missing-calendar evidence.
        first = min((date.fromisoformat(c["record_date"]) for c in candidates), default=as_of_date)
        calendar = load_calendar(session, start_date=calendar_start or first, as_of_date=as_of_date)
    versions = {"signal_close": FORWARD_VALIDATION_VERSION, "next_open": RESEARCH_VALIDATION_VERSION}

    from ai_stock_sentinel.daily_radar.later_validation import later_window_evidence, later_results
    later_rows = later_results(session, candidates,
        versions=versions.values(), windows=DAILY_RADAR_VALIDATION_WINDOWS, cutoff=as_of_date,
        lock=lock_later_results) if settle_later_results else {}

    @lru_cache(maxsize=8)
    def later_calendars(cutoff):
        return CalendarEvidenceIndex(stored_calendars(session, as_of_date=cutoff))

    for basis, version in versions.items():
        active = candidates if basis == "signal_close" else [c for c in candidates
            if c["selection_status"] == "selected"
            or (c["selection_status"] == "shadow" and c["shadow_cohort"] == "comparable")]
        saved = {(r["candidate_id"], r["window_days"]): r for r in persisted_forward_validation_outcomes(
            session, active, windows=DAILY_RADAR_VALIDATION_WINDOWS,
            as_of_date=as_of_date, validation_version=version, evaluated_by_cutoff=True, preserve_origin_drift=True)}
        for candidate in active:
            signal = date.fromisoformat(candidate["record_date"])
            for window in DAILY_RADAR_VALIDATION_WINDOWS:
                row = saved.get((candidate["candidate_id"], window))
                later = later_rows.get((candidate['candidate_id'], window, version))
                state, reason, target = classify_window(candidate, None if later else row, basis=basis, window=window,
                    as_of_date=as_of_date, calendar=calendar)
                settlement = None
                if later and state == 'missing_outcome' and later.get('unavailable'):
                    state, reason = 'retryable', 'validation_result_locked'
                elif later and state == 'missing_outcome':
                    cutoff = date.fromisoformat(later['evaluation_as_of_date'])
                    settlement = later_window_evidence(candidate, later, basis=basis, window=window, calendar=calendar,
                        target=target, later_calendar=later_calendars(cutoff).for_signal(signal))
                    if settlement:
                        state, reason = settlement['state'], settlement['reason']
                    else:
                        state, reason = 'input_unverified', 'newer_validation_result_preserved'
                item = {"candidate_id": candidate["candidate_id"], "symbol": candidate["symbol"],
                    "candidate_revision": validation_candidate_revision(candidate),
                    "calendar_revision": fingerprint([str(d) for d in calendar.sessions if signal <= d <= target]) if target else None,
                    "signal_date": str(signal), "return_basis": basis, "validation_version": version,
                    "window_days": window, "expected_target_date": str(target) if target else None,
                    "state": state, "reason": reason, "next_action": recovery_action(reason) if reason else None}
                if settlement:
                    item['settled_by'] = settlement
                elif settle_later_results and row and state in {'terminal', 'validated'}:
                    item['result_as_of_date'] = row.get('evaluation_as_of_date')
                if include_gap_revision and state not in {"validated", "terminal", "immature"}:
                    item["gap_revision"] = fingerprint({
                        "status": row["status"] if row else None,
                        "skip_reason": row["skip_reason"] if row else None,
                        "target_date": row["target_date"] if row else None,
                        "outcome": row["outcome"] if row else None,
                    })
                yield item


def validation_inventory(session, *, as_of_date, lookback_days=365, sample_limit=100, known_hashes=None, due_after=None,
                         settle_later_results=False):
    calendar = load_calendar(session, start_date=as_of_date, as_of_date=as_of_date)
    reports = _empty_inventory(as_of_date, due_after, known_hashes)
    items = inventory_items(session, as_of_date=as_of_date, lookback_days=lookback_days,
                            include_gap_revision=sample_limit is None or known_hashes is not None,
                            settle_later_results=settle_later_results, lock_later_results=settle_later_results)
    _count_inventory(reports, items, as_of_date, sample_limit, known_hashes, due_after)
    return _finish_inventory(reports, calendar, as_of_date)


def _empty_inventory(as_of_date, due_after, known_hashes=None):
    reports = {basis: {"validation_version": version, "counts": Counter(), "reasons": Counter(), "gaps": [],
                       "flow": {"matured_on_run_date": 0, "settled_from_that_date": 0, "oldest_unresolved_target": None}}
        for basis, version in (("signal_close", FORWARD_VALIDATION_VERSION), ("next_open", RESEARCH_VALIDATION_VERSION))}
    if due_after is not None:
        for report in reports.values():
            report['due_interval'] = {'after': due_after, 'through': str(as_of_date), 'unresolved_count': 0}
    for report in reports.values():
        report["flow"]["pending_by_action"] = Counter()
    if known_hashes is not None:
        for report in reports.values():
            report['comparison'] = {'known': 0, 'new': 0}
    return reports


def _count_inventory(reports, items, as_of_date, sample_limit, known_hashes, due_after):
    from ai_stock_sentinel.daily_radar.planning_inventory import due_in_interval

    # Persisted page counters round-trip through JSON as plain dictionaries.
    for report in reports.values():
        report['counts'] = Counter(report['counts'])
        report['reasons'] = Counter(report['reasons'])
        report['flow']['pending_by_action'] = Counter(report['flow']['pending_by_action'])
    seen_windows = set()
    for item in items:
        report = reports[item["return_basis"]]
        report["counts"][item["state"]] += 1
        flow = report["flow"]
        target = item["expected_target_date"]
        if target == str(as_of_date) and item["state"] not in {"immature", "unknown_maturity"}:
            flow["matured_on_run_date"] += 1
            flow["settled_from_that_date"] += int(item["state"] in {"validated", "terminal"})
        if item["state"] not in {"validated", "terminal", "immature"}:
            report["reasons"][item["reason"]] += 1
            category = "unprocessed" if item["state"] == "missing_outcome" else item["next_action"]
            flow["pending_by_action"][category] += 1
            if target and (flow["oldest_unresolved_target"] is None or target < flow["oldest_unresolved_target"]):
                flow["oldest_unresolved_target"] = target
            if due_after is not None and due_in_interval(item, due_after, as_of_date):
                report['due_interval']['unresolved_count'] += 1
            if known_hashes is not None:
                window = (item['candidate_id'], item['return_basis'], item['window_days'])
                if window in seen_windows:
                    raise HTTPException(409, detail='duplicate_validation_gap')
                seen_windows.add(window)
                known = digest(validation_gap_key(item)) in known_hashes
                report['comparison']['known' if known else 'new'] += 1
                if known:
                    continue  # The compact report samples new gaps only.
            if sample_limit is None or len(report["gaps"]) < sample_limit:
                report["gaps"].append(item)


def _finish_inventory(reports, calendar, as_of_date):
    for report in reports.values():
        counts = report.pop("counts")
        for name in ("validated", "terminal", "immature", "unknown_maturity", "invalid_window",
                     "missing_outcome", "missing_diagnostic", "retryable", "input_unverified"):
            report[name + "_count"] = counts[name]
        gap_count = sum(report["reasons"].values())
        report["flow"]["unresolved"] = gap_count
        report.update(ready=gap_count == 0, calendar_ready=bool(
            calendar and calendar.through >= as_of_date and not counts["unknown_maturity"]),
            expected_window_count=sum(counts.values()),
            mature_window_count=sum(counts.values()) - counts["immature"] - counts["unknown_maturity"],
            unresolved_count=gap_count, gaps_truncated=gap_count > len(report["gaps"]),
            reasons=dict(report["reasons"]))
        report["flow"]["maturity_known"] = report["calendar_ready"]
        if not report["calendar_ready"]:
            report["flow"].update(matured_on_run_date=None, settled_from_that_date=None)
    return reports


VALIDATION_AUDIT_CANDIDATES = 200


def read_validation_page(db, job, scope, now, *, snapshot_revision=None):
    """Accumulate one ordered page in the caller's consistent snapshot."""
    from ai_stock_sentinel.daily_radar.planning_inventory import audit_candidate_page, audit_revision

    day = job.run_date
    after = scope.get('window_due_after')
    progress = scope.get('closing_audit') or {}
    revision = snapshot_revision or audit_revision(db, day)
    if progress.get('reuse') and scope.get('closing_revision') == revision:
        progress.update(revision=revision, first=scope['closing_calendar_start'], final=scope['audit'], ready=True)
        return
    if progress.get('revision') != revision:
        progress = {'revision': revision, 'processed_candidates': 0, 'reports': _empty_inventory(day, after)}
    scope['closing_audit'] = progress
    rows = audit_candidate_page(db, day, progress.get('cursor'), VALIDATION_AUDIT_CANDIDATES)
    page = rows[:VALIDATION_AUDIT_CANDIDATES]
    if not progress['processed_candidates']:
        progress['calendar_start'] = str(page[0].run_date if page else day)
    items = inventory_items(db, as_of_date=day, candidate_ids=[row.id for row in page],
                            calendar_start=date.fromisoformat(progress['calendar_start']), settle_later_results=True)
    reports = progress['reports']
    _count_inventory(reports, items, day, 100, None, after)
    progress['processed_candidates'] += len(page)
    if len(rows) > len(page):
        last = page[-1]
        progress['cursor'] = [str(last.run_date), last.sort_score, last.symbol]
        return
    calendar = load_calendar(db, start_date=day, as_of_date=day)
    _finish_inventory(reports, calendar, day)
    lanes = [reports[lane] for lane in job.lanes]
    ready = (all(lane['calendar_ready'] and lane['due_interval']['unresolved_count'] == 0 for lane in lanes)
             if after else all(lane['ready'] for lane in lanes))
    progress.pop('reports')
    progress.update(first=progress['calendar_start'], ready=ready,
                    final={'observed_at': now.isoformat(), 'data_ready': None, 'validation': reports})


def scoring_prerequisite_inputs(session, *, run_date, include_all_contexts=False, signal_anchors=None):
    """Actual publication prerequisites without scanning validation history."""
    from ai_stock_sentinel.daily_radar.work_queue import durable_enabled
    from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled
    prepared = get_daily_radar_prepared_run(session, run_date=run_date, market="TW")
    steps = prepared.step_statuses if prepared else {}
    blockers = []
    cache_rows = []
    contexts = {}
    if prepared is None:
        blockers.append({"reason": "prepared_run_missing", "next_action": "prepare_universe"})
    else:
        for step in DAILY_RADAR_REQUIRED_REFRESH_STEPS:
            data = steps.get(step) or {}
            if data.get("status") != "completed":
                blockers.append({"step": step, "reason": "refresh_step_incomplete",
                    "missing_symbols": data.get("missing_symbols", []),
                    "missing_symbol_reasons": data.get("missing_symbol_reasons", {}),
                    "next_action": "resume"})
        from ai_stock_sentinel.daily_radar.integrity import background_blockers
        from ai_stock_sentinel.daily_radar.repository import get_shared_background_context_trace_by_symbol
        required_contexts = ("lending", "full_margin") if durable_enabled() else ("full_margin",)
        contexts = get_shared_background_context_trace_by_symbol(session, symbols=prepared.selected_symbols,
            context_types=None if include_all_contexts else required_contexts, reference_date=run_date, point_in_time=True)
        blockers.extend(background_blockers(prepared, contexts))
        try:
            require_prepared_open_session(prepared)
            cache_rows = _require_complete_daily_radar_raw_rows(get_final_raw_data_rows_for_symbols(
                session, run_date=run_date, symbols=prepared.selected_symbols),
                selected_symbols=prepared.selected_symbols, run_date=run_date)
            if snapshots_enabled():
                from ai_stock_sentinel.daily_radar.price_acceptance import current_signal_bars
                accepted, rejected = current_signal_bars(session, cache_rows, run_date=run_date,
                                                         include_quote=signal_anchors is not None)
                if signal_anchors is not None:
                    signal_anchors.update(accepted)
                if rejected:
                    blockers.append({"reason": "daily_radar_raw_data_incomplete",
                        "missing_symbols": sorted(rejected), "price_reasons": rejected, "next_action": "resume"})
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"code": str(exc.detail)}
            blockers.append({"reason": detail.get("code"),
                "missing_symbols": detail.get("missing_symbols", []), "next_action": "resume"})
        if not prepared.market_context:
            blockers.append({"reason": "market_context_missing", "next_action": "resume"})
    if durable_enabled():
        from ai_stock_sentinel.daily_radar.pipeline_support import _required_institutional_archive_details
        from ai_stock_sentinel.db.models import TaiwanInstitutionalReportSnapshot
        try:
            if not inspect(session.connection()).has_table(TaiwanInstitutionalReportSnapshot.__tablename__):
                raise HTTPException(409, detail={'missing_markets': ['TW', 'TWO']})
            _required_institutional_archive_details(session, run_date=run_date)
        except HTTPException as exc:
            blockers.append({'step': 'refresh-institutional-flows',
                'reason': 'daily_radar_institutional_archive_incomplete',
                'missing_markets': exc.detail.get('missing_markets', ['TW', 'TWO']), 'next_action': 'resume'})
    return prepared, steps, blockers, cache_rows, contexts


def _live_margin_blocker(blocker):
    return blocker.get("step") == "refresh-full-margin" and blocker.get("reason") == "same_day_context_incomplete"


def _scoring_input_fingerprint(session, *, run_date, inputs, input_summary, include_optional_avwap,
                               frozen_audit, cache_rows):
    from ai_stock_sentinel.daily_radar.input_manifests import manifest_envelope

    def input_digest(payload):
        return fingerprint(manifest_envelope(run_date=run_date, market="TW", payload=payload))

    live_digest = input_digest(inputs)
    if not input_summary or input_summary["state"] != "recorded" or live_digest == input_summary["fingerprint"]:
        return live_digest
    expected = input_summary["fingerprint"]
    if not include_optional_avwap:
        manifest = session.get(RadarInputManifest, input_summary["manifest_id"])
        if manifest is None or not isinstance(manifest.payload, dict):
            return live_digest
        recorded_inputs = manifest.payload.get("inputs")
        recorded_avwap = recorded_inputs.get("phase1_contexts") if isinstance(recorded_inputs, dict) else None
        if not isinstance(recorded_avwap, dict) or recorded_avwap.keys() != inputs["phase1_contexts"].keys():
            return live_digest
        if not all(isinstance(ctx, dict) and ctx.get("symbol") == symbol
                   and ctx.get("data_date") == run_date.isoformat() and ctx.get("freshness") in ("fresh", "missing")
                   for symbol, ctx in recorded_avwap.items()):
            return live_digest
        # Only the optional attachment comes from the publication. All required inputs stay live.
        inputs = inputs | {"phase1_contexts": recorded_avwap}
        if "official_signal_anchors" in recorded_inputs:
            return expected if input_digest(inputs) == expected else live_digest

    # Pre-anchor publications can also predate signal quotes on otherwise identical raw candles.
    legacy_inputs = {k: v for k, v in inputs.items() if k != "official_signal_anchors"}

    def matches_legacy(records):
        if input_digest(legacy_inputs | {"records": records}) == expected:
            return True
        without_quotes = [{k: v for k, v in row.items() if k != "signal_quote"} for row in records]
        return input_digest(legacy_inputs | {"records": without_quotes}) == expected

    if matches_legacy(inputs["records"]):
        return expected
    if frozen_audit:
        # Older publications also predate the same-day margin projection.
        from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_cache_records
        if matches_legacy(load_daily_radar_cache_records(cache_rows)):
            return expected
    return live_digest


def read_readiness(session, *, run_date: date, lookback_days=365, include_all_validation_gaps=False,
                   scope='all', audit_completed_score=False, due_after=None, settle_later_results=False,
                   include_optional_avwap=False):
    """Caller holds a read-only/no-autoflush session; never fetches providers."""
    if scope == 'validation':
        return {'version': 'radar-readiness-v1', 'scope': scope, 'market': 'TW',
                'requested_run_date': str(run_date), 'effective_run_date': str(run_date),
                'validation': validation_inventory(session, as_of_date=run_date, lookback_days=lookback_days,
                    sample_limit=None if include_all_validation_gaps else 100, due_after=due_after,
                    settle_later_results=settle_later_results), 'data_ready': None}
    if scope not in {'all', 'publication'}:
        raise ValueError('invalid_readiness_scope')
    from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled
    anchors = {}
    prepared, steps, blockers, cache_rows, contexts = scoring_prerequisite_inputs(
        session, run_date=run_date, include_all_contexts=snapshots_enabled(), signal_anchors=anchors)
    run = session.scalar(select(DailyRadarRun).where(DailyRadarRun.id.in_(canonical_radar_run_ids(
        market="TW", start_date=run_date, end_date=run_date))))
    stored_selected_count = session.scalar(select(func.count()).select_from(DailyRadarCandidate).where(
        DailyRadarCandidate.run_id == run.id, DailyRadarCandidate.selection_status == "selected")) if run else None
    output_complete = bool(run and stored_selected_count == run.candidate_count)
    validation = (validation_inventory(session, as_of_date=run_date, lookback_days=lookback_days,
                                      sample_limit=None if include_all_validation_gaps else 100,
                                      settle_later_results=settle_later_results)
                  if scope == 'all' else {})
    input_summary = None
    if run and snapshots_enabled():
        from ai_stock_sentinel.daily_radar.input_manifests import published_input_summary
        input_summary = published_input_summary(session, run)
        if input_summary["state"] == "recorded":
            output_complete = output_complete and input_summary["output_complete"]

    frozen_audit = (audit_completed_score and run and run.status == "completed" and output_complete
                    and input_summary and input_summary["state"] == "recorded")
    current_digest = None
    if snapshots_enabled() and prepared is not None and (
            not blockers or (frozen_audit and all(_live_margin_blocker(b) for b in blockers))):
        from ai_stock_sentinel.daily_radar.input_manifests import collect_execution_inputs, prepared_input_context
        from ai_stock_sentinel.daily_radar.integrity import prepared_scoring_records
        current_inputs = collect_execution_inputs(session, run_date=run_date, market="TW",
            records=prepared_scoring_records(cache_rows, contexts), market_context=prepared.market_context,
            background_contexts=contexts, input_context=prepared_input_context(prepared, cache_rows), signal_anchors=anchors)
        current_digest = _scoring_input_fingerprint(session, run_date=run_date, inputs=current_inputs,
            input_summary=input_summary, include_optional_avwap=include_optional_avwap,
            frozen_audit=frozen_audit, cache_rows=cache_rows)
        if frozen_audit and current_digest == input_summary["fingerprint"]:
            blockers = [b for b in blockers if not _live_margin_blocker(b)]
    if input_summary is not None:
        input_summary["matches_current_inputs"] = bool(current_digest and input_summary.get("fingerprint") == current_digest)
    return {"version": "radar-readiness-v1", "scope": scope, "market": "TW", "requested_run_date": str(run_date),
        "effective_run_date": str(run_date), "lookback_days": lookback_days,
        "sample_start_date": str(run_date - timedelta(days=lookback_days - 1)),
        "scoring": {"ready": not blockers, "blockers": blockers,
            "full_margin_ready": bool(prepared and prepared.selected_symbols
                and not any(b.get("step") == "refresh-full-margin" for b in blockers)),
            "prepared_run_id": prepared.id if prepared else None,
            "input_fingerprint": current_digest,
            "symbol_count": len(prepared.selected_symbols) if prepared else 0,
            "steps": {key: steps.get(key) for key in DAILY_RADAR_REQUIRED_REFRESH_STEPS}},
        "publication": {"state": "published" if run else "not_published", "run_id": run.id if run else None,
            "status": run.status if run else None, "candidate_count": run.candidate_count if run else None,
            "stored_selected_count": stored_selected_count, "output_complete": output_complete,
            "input_manifest": input_summary},
        "validation": validation,
        "auxiliary": {key: steps.get(key) for key in ("refresh-avwap", "refresh-managed-raw-data")},
        "data_ready": None if scope == 'publication' else bool(run and run.status == "completed" and output_complete and not blockers
                           and (input_summary is None or (input_summary["state"] == "recorded"
                                and input_summary["matches_current_inputs"]))
                           and all(r["ready"] for r in validation.values()))}
