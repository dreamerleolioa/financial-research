"""Compact input epochs and keyset pages for the complete Radar inventory."""
from datetime import date, datetime, timedelta
from hashlib import sha256

from sqlalchemy import Text, cast, func, literal, literal_column, or_, and_, select, tuple_, BigInteger
from sqlalchemy.dialects.postgresql import aggregate_order_by

from ai_stock_sentinel.db.models import DailyRadarCandidate, DailyRadarRun, DailyRadarForwardValidationResult
from ai_stock_sentinel.daily_radar.observation_validation import canonical_radar_run_ids
from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_snapshot_columns, validation_candidate_order
from ai_stock_sentinel.daily_radar.source_snapshots import canonical_json, fingerprint
from ai_stock_sentinel.taiwan_symbols import taiwan_stock_symbol_predicate


def _digest(db, query, columns, order):
    if db.get_bind().dialect.name == 'postgresql':
        entry = func.md5(cast(func.jsonb_build_array(*columns), Text))
        rows = query.with_only_columns(order.label('ordering'), entry.label('digest')).subquery()
        # Return a scalar, not every candidate's potentially large JSON snapshot.
        return db.scalar(select(func.md5(func.string_agg(rows.c.digest,
            aggregate_order_by(literal(''), rows.c.ordering)))))
    digest = sha256()
    for row in db.execute(query.with_only_columns(*columns).order_by(order).execution_options(yield_per=128)):
        values = [v.isoformat() if isinstance(v, (date, datetime)) else v for v in row]
        digest.update(canonical_json(values).encode())
        digest.update(b'\n')
    return digest.hexdigest()


def _planning_runs(as_of_date, *, start_date=None, extra_dates=()):
    through = max((as_of_date, *extra_dates))
    runs = canonical_radar_run_ids(market='TW', start_date=start_date, end_date=through)
    if not extra_dates:
        return runs
    return select(DailyRadarRun.id).where(DailyRadarRun.id.in_(runs), or_(
        DailyRadarRun.run_date <= as_of_date, DailyRadarRun.run_date.in_(extra_dates)))


def inventory_input_revision(db, *, as_of_date, extra_dates=()):
    """Include canonical origin history; exclude display names and result writes."""
    runs = _planning_runs(as_of_date, extra_dates=extra_dates)
    columns = [c for c in forward_validation_snapshot_columns() if c.key != 'name']
    run_columns = [DailyRadarRun.id, DailyRadarRun.run_date, DailyRadarRun.status, DailyRadarRun.candidate_count]
    candidates = select(*columns).join(DailyRadarRun, DailyRadarCandidate.run_id == DailyRadarRun.id).where(
        DailyRadarRun.id.in_(runs), taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol))
    run_query = select(*run_columns).where(DailyRadarRun.id.in_(runs))
    if db.get_bind().dialect.name == 'postgresql':
        # The database trigger maintains the exact candidate input projection.
        # Run-level fields (canonical status/date/pool count) remain independent.
        columns = [DailyRadarCandidate.id, DailyRadarCandidate.validation_input_hash]
        candidates = candidates.with_only_columns(*columns)
        invalid = candidates.where(func.length(DailyRadarCandidate.validation_input_hash) != 32).limit(1)
        if db.execute(invalid).first() is not None:
            raise ValueError('radar_validation_projection_unrecorded')
    return fingerprint({'candidates': _digest(db, candidates, columns, DailyRadarCandidate.id),
                        'runs': _digest(db, run_query, run_columns, DailyRadarRun.id)})


def due_in_interval(item, after, through):
    target = item['expected_target_date']
    return (item['reason'] != 'non_trading_signal_date' and target is not None
            and str(after) < target <= str(through))


def maturity_signal_dates(calendar, *, after, through):
    """Signal sessions with a horizon ending in the open interval (after, through]."""
    from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
    days = calendar.sessions
    return {days[index - window] for index, day in enumerate(days) if after < day <= through
            for window in DAILY_RADAR_VALIDATION_WINDOWS if index >= window}


def candidate_page(db, *, start_date, as_of_date, after, limit, include_dates=None, extra_dates=()):
    query = select(DailyRadarCandidate.id).where(
        DailyRadarCandidate.run_id.in_(_planning_runs(as_of_date, start_date=start_date, extra_dates=extra_dates)),
        taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol))
    if include_dates is not None:
        query = query.join(DailyRadarRun, DailyRadarRun.id == DailyRadarCandidate.run_id)
        query = query.where(DailyRadarRun.run_date.in_(include_dates))
    if after is not None:
        query = query.where(DailyRadarCandidate.id > after)
    return list(db.scalars(query.order_by(DailyRadarCandidate.id).limit(limit + 1)))


def _audit_candidates(day):
    runs = _planning_runs(day, start_date=day - timedelta(days=364))
    return select(DailyRadarCandidate.id, DailyRadarRun.run_date).select_from(DailyRadarCandidate).join(DailyRadarRun,
        DailyRadarCandidate.run_id == DailyRadarRun.id).where(DailyRadarCandidate.run_id.in_(runs),
        taiwan_stock_symbol_predicate(DailyRadarCandidate.symbol))


def audit_candidate_page(db, day, cursor, limit):
    candidate = DailyRadarCandidate
    score = -cast(candidate.observation_score, BigInteger)
    # There is one canonical run per day. Symbol is unique within that run.
    query = _audit_candidates(day).add_columns(score.label('sort_score'), candidate.symbol)
    order = (DailyRadarRun.run_date, score, candidate.symbol)
    if cursor is not None:
        query = query.where(tuple_(*order) > tuple_(date.fromisoformat(cursor[0]), cursor[1], cursor[2]))
    return db.execute(query.order_by(*order).limit(limit + 1)).all()


def _audit_results(day):
    from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
    result = DailyRadarForwardValidationResult
    query = _audit_candidates(day).join(result, result.candidate_id == DailyRadarCandidate.id)
    return query.with_only_columns(result.id).where(
        result.window_days.in_(DAILY_RADAR_VALIDATION_WINDOWS),
        result.validation_version.in_((FORWARD_VALIDATION_VERSION, RESEARCH_VALIDATION_VERSION)))


def _mature_windows(sessions):
    from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
    return [and_(DailyRadarForwardValidationResult.window_days == w, DailyRadarRun.run_date <= sessions[-w-1])
            for w in DAILY_RADAR_VALIDATION_WINDOWS if len(sessions) > w]


def later_evidence_available(db, day, first):
    """A locked later row matters only if the inventory can use it at this cutoff."""
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar

    if db.get_bind().dialect.name != 'postgresql':
        return True
    calendar = load_calendar(db, start_date=first, as_of_date=day)
    if not calendar or calendar.through < day:
        return True
    sessions = [d for d in calendar.sessions if d <= day]
    result, candidate = DailyRadarForwardValidationResult, DailyRadarCandidate
    mature = _mature_windows(sessions)
    if not mature:
        return True
    later = _audit_results(day).where(result.evaluation_as_of_date > day,
        DailyRadarRun.run_date.in_(sessions), or_(*mature),
        or_(result.validation_version == FORWARD_VALIDATION_VERSION, candidate.selection_status == 'selected',
            and_(candidate.selection_status == 'shadow', candidate.shadow_cohort == 'comparable')))
    available = later.with_for_update(of=result, read=True, skip_locked=True).cte('available_later')
    expected, locked = db.execute(select(later.with_only_columns(func.count()).scalar_subquery(),
        select(func.count()).select_from(available).scalar_subquery())).one()
    return expected == locked


def audit_revision(db, day):
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar, stored_calendar_evidence

    result, relevant = DailyRadarForwardValidationResult, _audit_results(day)
    first = db.scalar(_audit_candidates(day).with_only_columns(func.min(DailyRadarRun.run_date)))
    calendar = load_calendar(db, start_date=first or day, as_of_date=day)
    if calendar is not None and calendar.through >= day:
        # Only a proven trading session can exclude an immature later result.
        # Apply the same cutoff to the row digest and the latest calendar source.
        sessions = [d for d in calendar.sessions if d <= day]
        relevant = relevant.where(or_(result.evaluation_as_of_date <= day,
            DailyRadarRun.run_date.not_in(sessions), *_mature_windows(sessions)))
    # xmin detects direct SQL result repairs without reading archived price payloads.
    if db.get_bind().dialect.name == 'postgresql':
        columns = [result.id, cast(literal_column(f'{result.__tablename__}.xmin'), Text)]
    else:
        columns = list(result.__table__.columns)
    latest = db.scalar(relevant.with_only_columns(func.max(result.evaluation_as_of_date)))
    calendars = stored_calendar_evidence(db, as_of_date=max(day, latest or day))
    return fingerprint({'version': 2, 'inputs': inventory_input_revision(db, as_of_date=day),
                        'results': _digest(db, relevant, columns, result.id),
                        'calendars': sorted((str(source), fingerprint(c.payload())) for source, c in calendars)})
