"""Persist a bounded batch of validation pages, then seal against current evidence."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from time import monotonic

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from ai_stock_sentinel.db.models import RadarJob, RadarJobWork, RadarWorkItem
from .planning_inventory import audit_revision, later_evidence_available
from .readiness import read_validation_page
from .work_queue import aware, database_now


def _locked_job(db, job_id):
    return db.scalar(select(RadarJob).where(RadarJob.id == job_id).with_for_update()
                     .execution_options(populate_existing=True))


def _read_pages(db, job_id, clock_override, pg, max_pages, deadline):
    # Reconciliation already committed the pending checkpoint. This transaction
    # owns its connection, including at pool_size=1, and sees one input snapshot.
    if pg:
        db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
    else:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
    job = _locked_job(db, job_id)
    now = database_now(db, clock_override)
    scope = deepcopy(job.scope)
    checkpoint = scope.get('closing_audit')
    if checkpoint is None or (checkpoint.get('retry_at') and
                              aware(datetime.fromisoformat(checkpoint['retry_at'])) > now):
        db.commit()
        return False
    if 'final' not in checkpoint:
        next_work = checkpoint.get('next_work_at')
        # Never reuse a persisted revision as proof of this transaction's inputs.
        revision = audit_revision(db, job.run_date)
        for _ in range(max_pages):
            read_validation_page(db, job, scope, now, snapshot_revision=revision)
            if 'final' in scope['closing_audit'] or monotonic() >= deadline:
                break
        scope['closing_audit']['next_work_at'] = next_work
        job.scope = scope
    complete = 'final' in scope['closing_audit']
    db.commit()
    return complete


def _seal(db, job_id, clock_override, pg):
    if not pg:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
    job = _locked_job(db, job_id)
    now = database_now(db, clock_override)
    scope = deepcopy(job.scope)
    checkpoint = scope.get('closing_audit') or {}
    if 'final' not in checkpoint or (checkpoint.get('retry_at') and
                                     aware(datetime.fromisoformat(checkpoint['retry_at'])) > now):
        db.commit()
        return job
    try:
        with db.begin_nested():
            if pg:
                # Prevent phantoms, calendar moves and ordinary SQL repairs
                # between the final version read and the job commit. Never queue
                # behind an active writer; page evaluation is already finished.
                db.execute(text('LOCK TABLE daily_radar_runs, daily_radar_candidates, '
                                'daily_radar_forward_validation_results, daily_radar_prepared_runs, '
                                'radar_work_items IN SHARE MODE NOWAIT'))
            available = later_evidence_available(db, job.run_date, date.fromisoformat(checkpoint['first']))
            unfinished = db.scalar(select(RadarWorkItem.id).join(RadarJobWork).where(
                RadarJobWork.job_id == job_id, RadarJobWork.active.is_(True), RadarJobWork.required.is_(True),
                RadarWorkItem.state.not_in(('ready', 'terminal'))).limit(1))
            current = audit_revision(db, job.run_date) if available and unfinished is None else None
    except DBAPIError as exc:
        if getattr(exc.orig, 'pgcode', None) != '55P03':
            raise
        available = False
    if not available:
        retry = database_now(db, clock_override) + timedelta(seconds=15)
        checkpoint['retry_at'] = retry.isoformat()
        next_work = checkpoint.get('next_work_at')
        job.next_attempt_at = min(retry, aware(datetime.fromisoformat(next_work))) if next_work else retry
    elif current != checkpoint['revision']:
        scope['closing_audit'] = {'processed_candidates': 0}
        job.next_attempt_at = now
    else:
        ready = checkpoint['ready']
        scope.pop('closing_audit')
        scope.update(audit=checkpoint['final'], intent_complete=ready, closing_revision=current,
                     closing_calendar_start=checkpoint['first'])
        if ready:
            job.state = 'ready'
            scope['window_inventory_audited_at'] = now.isoformat()
            next_work = checkpoint.get('next_work_at')
            job.next_attempt_at = aware(datetime.fromisoformat(next_work)) if next_work else now + timedelta(hours=1)
        else:
            scope['window_result_audit'] = {'state': 'planning', 'complete': False}
            job.next_attempt_at = now
    job.scope = scope
    db.commit()
    return job


def advance_closing_job(db, job_id, clock_override, *, max_pages=1, max_seconds=5.0):
    pg = db.get_bind().dialect.name == 'postgresql'
    deadline = monotonic() + max_seconds
    for _ in range(2):
        try:
            complete = _read_pages(db, job_id, clock_override, pg, max_pages, deadline)
            break
        except DBAPIError as exc:
            db.rollback()
            if getattr(exc.orig, 'pgcode', None) != '40001':
                raise
            # A concurrent reconciler changed the locked checkpoint. Retry
            # from its committed state with a fresh repeatable-read snapshot.
    else:
        return db.get(RadarJob, job_id)
    return _seal(db, job_id, clock_override, pg) if complete else db.get(RadarJob, job_id)
