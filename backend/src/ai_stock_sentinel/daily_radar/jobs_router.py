"""Internal durable execution API. Callers submit intent, never arbitrary work."""
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import inspect
from sqlalchemy.orm import Session
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.daily_radar.work_queue import durable_enabled
from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled
from ai_stock_sentinel.daily_radar.jobs import create_job, job_status, due_jobs, resume_jobs
from ai_stock_sentinel.daily_radar.schemas import JobRequest
from ai_stock_sentinel.daily_radar.work_executor import advance_job, MAX_VALIDATION_WINDOWS, MAX_PUBLICATION_ITEMS

router = APIRouter(prefix='/internal/daily-radar', dependencies=[Depends(require_daily_radar_internal_auth)])




def capabilities(db):
    tables = set(inspect(db.get_bind()).get_table_names())
    migrated = {'radar_jobs', 'radar_work_items', 'radar_job_work', 'radar_work_attempts',
                'radar_source_snapshots', 'radar_input_manifests', 'radar_run_inputs'} <= tables
    gap_reports = {'radar_gap_reports', 'radar_gap_report_pages'} <= tables
    return {'version': 'radar-durable-v1', 'enabled': durable_enabled() and snapshots_enabled() and migrated,
            'scoped_resume': True, 'gap_report_delivery_v1': gap_reports, 'gap_report_batch_advance': gap_reports,
            'publication_scheduling': True, 'parallel_window_advance': True, 'validation_window_batch': True, 'validation_gap_comparison': True,
            'durable_execution': durable_enabled(), 'source_snapshots': snapshots_enabled(), 'migrated': migrated}


def require_enabled(db):
    if not capabilities(db)['enabled']:
        raise HTTPException(status_code=503, detail={'code': 'radar_durable_execution_not_ready'})


@router.get('/capabilities')
def read_capabilities(db: Session = Depends(get_db)):
    return capabilities(db)


@router.post('/jobs', status_code=202)
def register_job(request: JobRequest, db: Session = Depends(get_db), owner: Literal['radar', 'validation'] | None = None):
    require_enabled(db)
    if request.gap_baseline is not None:
        from .gap_reports import report_transaction
        return report_transaction(db, lambda: _register_job(request, db, owner), repeatable=False)
    return _register_job(request, db, owner)


def _register_job(request, db, owner):
    header = None
    if request.gap_baseline is not None:
        if owner != 'validation' or set(request.lanes) - {'signal_close', 'next_open'}:
            raise HTTPException(422, detail='invalid_validation_gap_scope')
        from .gap_reports import register_intent, receipt
        header = register_intent(db, request.run_date, request.gap_baseline, request.baseline_applicable)
    try:
        job = create_job(db, run_date=request.run_date, lanes=request.lanes,
                         recheck_publication=request.recheck_publication, owner=owner,
                         defer_validation_audit=header is not None)
    except ValueError as exc:
        if str(exc) != 'radar_job_owner_mismatch':
            raise
        raise HTTPException(status_code=409, detail={'code': str(exc)}) from exc
    if job.state == 'split':
        raise HTTPException(status_code=409, detail={'code': 'radar_job_split', 'successors': job.scope['successors']})
    result = job_status(db, job.id) | {'accepted': True}
    if header is not None:
        result['gap_report'] = receipt(header)
    return result


@router.get('/jobs/due')
def read_due_jobs(limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)):
    require_enabled(db)
    return {'jobs': due_jobs(db, limit=limit)}


@router.post('/jobs/resume')
def resume(owner: Literal['radar', 'validation'], publication_schedule: bool = False, limit: int = Query(20, ge=1, le=100),
           db: Session = Depends(get_db)):
    require_enabled(db)
    return {'jobs': resume_jobs(db, owner=owner, limit=limit, publication_schedule=publication_schedule)}


@router.get('/jobs/{job_id}')
def read_job(job_id: int, db: Session = Depends(get_db)):
    require_enabled(db)
    try:
        return job_status(db, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={'code': str(exc)}) from exc


@router.post('/jobs/{job_id}/advance')
def advance(job_id: int, db: Session = Depends(get_db), window_only: bool = False,
            owner: Literal['radar', 'validation'] | None = None,
            max_publication: Annotated[int, Query(ge=1, le=MAX_PUBLICATION_ITEMS)] = 1,
            max_windows: Annotated[int, Query(ge=1, le=MAX_VALIDATION_WINDOWS)] = 1):
    require_enabled(db)
    try:
        if max_publication > 1:
            if owner != 'radar' or window_only or max_windows > 1:
                raise HTTPException(422, detail={'code': 'radar_publication_batch_scope_invalid'})
            return advance_job(db, job_id, owner=owner, max_publication=max_publication)
        if max_windows > 1:
            if owner != 'validation':
                raise HTTPException(422, detail={'code': 'radar_window_batch_scope_invalid'})
            return advance_job(db, job_id, window_only=window_only, owner=owner, max_windows=max_windows)
        if owner:
            return advance_job(db, job_id, window_only=window_only, owner=owner)
        return advance_job(db, job_id, window_only=window_only) if window_only else advance_job(db, job_id)
    except ValueError as exc:
        if str(exc) == 'radar_job_owner_mismatch':
            raise HTTPException(status_code=409, detail={'code': str(exc)}) from exc
        if str(exc) != 'radar_job_not_found':
            raise
        raise HTTPException(status_code=404, detail={'code': str(exc)}) from exc
