"""Identify the exact inputs used by each report page in the caller's DB snapshot."""
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import Text, cast, func, literal, literal_column, or_, select

from ai_stock_sentinel.db.models import DailyRadarCandidate as Candidate, DailyRadarRun as Run
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult as Result
from ai_stock_sentinel.taiwan_symbols import taiwan_stock_symbol_predicate
from .constants import DAILY_RADAR_VALIDATION_WINDOWS
from .forward_validation import FORWARD_VALIDATION_VERSION, forward_validation_snapshot_columns
from .observation_validation import canonical_radar_run_ids, load_observation_origins, strategy_cohort
from .research_validation import RESEARCH_VALIDATION_VERSION
from .source_snapshots import fingerprint
from .trading_calendar import load_calendar


def source_pages(db, day, size, *, ids=None):
    pg = db.get_bind().dialect.name == 'postgresql'
    runs = canonical_radar_run_ids(market='TW', start_date=day - timedelta(days=364), end_date=day)
    members = select(Candidate.id).join(Run).where(Run.id.in_(runs), taiwan_stock_symbol_predicate(Candidate.symbol))
    first = db.scalar(members.with_only_columns(func.min(Run.run_date))) or day
    calendar = load_calendar(db, start_date=first, as_of_date=day)
    calendar_hash = fingerprint(calendar.payload() if calendar else None)
    if ids is not None:
        members = members.where(Candidate.id.in_(ids))
    projection = Candidate.validation_projection if pg else Candidate.input_snapshot
    columns = [Candidate.id, Run.run_date, Candidate.symbol, Candidate.selection_status, Candidate.observation_score,
               projection['versions'].as_json(), projection['selection_version'].as_string()]
    if pg:
        columns.append(Candidate.validation_input_hash)
    else:
        columns.extend(forward_validation_snapshot_columns())
    candidates = list(db.execute(members.with_only_columns(*columns).order_by(
        Run.run_date, Candidate.observation_score.desc(), Candidate.symbol, Candidate.id)))
    origins = load_observation_origins(db, [dict(symbol=r[2], selection_status=r[3]) for r in candidates],
                                      market='TW', through_date=day)
    # Count selected symbols for the entire canonical date, even for a subset page.
    counts = dict(db.execute(select(Run.run_date, func.count()).select_from(Run).join(Candidate).where(
        Run.id.in_(runs), Candidate.selection_status == 'selected', taiwan_stock_symbol_predicate(Candidate.symbol))
        .group_by(Run.run_date)).all())
    result_version = [cast(literal_column('xmin'), Text)] if pg else [
        Result.status, Result.signal_date, Result.target_date, Result.benchmark_symbol,
        Result.skip_reason, Result.outcome, Result.evaluation_as_of_date]
    results = select(Result.candidate_id, Result.id, Result.validation_version, Result.window_days, *result_version).where(
        Result.candidate_id.in_(members), Result.window_days.in_(DAILY_RADAR_VALIDATION_WINDOWS),
        Result.validation_version.in_((FORWARD_VALIDATION_VERSION, RESEARCH_VALIDATION_VERSION)),
        or_(Result.evaluation_as_of_date.is_(None), Result.evaluation_as_of_date <= day))
    versions = defaultdict(list)
    if pg:
        # A result revision changes on every DB update. Return one short digest per
        # candidate, avoiding a transfer of the entire year's rows at registration/seal.
        from sqlalchemy.dialects.postgresql import aggregate_order_by
        marker = func.md5(cast(func.jsonb_build_array(Result.id, result_version[0]), Text))
        signature = func.md5(func.string_agg(marker, aggregate_order_by(literal(''), Result.id)))
        versions.update(dict(db.execute(results.with_only_columns(Result.candidate_id, signature)
                                        .group_by(Result.candidate_id)).all()))
    else:
        for row in db.execute(results.order_by(Result.candidate_id, Result.id)):
            versions[row[0]].append([v.isoformat() if hasattr(v, 'isoformat') else v for v in row[1:]])
    by_date = defaultdict(list)
    for row in candidates:
        cid, signal, symbol, selection, score, cohort_versions, selection_version = row[:7]
        revision = [v.isoformat() if hasattr(v, 'isoformat') else v for v in row[7:]]
        if pg and len(revision[0] or '') != 32:
            raise ValueError('radar_validation_projection_unrecorded')
        cohort = strategy_cohort({'input_snapshot': {'versions': cohort_versions, 'selection_version': selection_version}})
        origin = origins.get((symbol, cohort)) if selection == 'selected' else None
        by_date[signal].append((cid, revision, origin, versions[cid]))
    pages = {}
    for signal, rows in by_date.items():
        for start in range(0, len(rows), size):
            chunk = rows[start:start+size]
            ids_in_order = [entry[0] for entry in chunk]
            revisions = {'candidates': fingerprint([counts.get(signal, 0), [(r[0], r[1]) for r in chunk]]),
                         'origins': fingerprint([r[2] for r in chunk]), 'calendar': calendar_hash,
                         'outcomes': fingerprint([r[3] for r in chunk])}
            pages[(signal, start // size)] = (ids_in_order, revisions)
    return pages, first
