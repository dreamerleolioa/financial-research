"""Authenticated operational reads, separate from public research summaries."""
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.daily_radar.readiness import read_readiness, validation_inventory
from ai_stock_sentinel.daily_radar.schemas import ValidationGapBaseline
from .gap_reports import MAX_BATCH_PAGES, acknowledge, advance, comparison_report, pending, register, resume_reports
from ai_stock_sentinel.db.session import get_db

router = APIRouter()


@router.get("/internal/daily-radar/readiness", dependencies=[Depends(require_daily_radar_internal_auth)])
def get_readiness(run_date: date, market: Literal["TW"] = "TW",
                  lookback_days: int = Query(default=365, ge=1, le=1095), db: Session = Depends(get_db),
                  include_all_validation_gaps: bool = False, scope: Literal['all', 'publication', 'validation'] = 'all'):
    with db.no_autoflush:
        return read_readiness(db, run_date=run_date, lookback_days=lookback_days,
                              include_all_validation_gaps=include_all_validation_gaps, scope=scope)


@router.post("/internal/daily-radar/readiness/compare", dependencies=[Depends(require_daily_radar_internal_auth)])
def compare_validation_gaps(run_date: date, baseline: ValidationGapBaseline, db: Session = Depends(get_db)):
    hashes = set(baseline.hashes)
    if baseline.as_of_date > run_date or len(hashes) != len(baseline.hashes):
        raise HTTPException(422, detail='invalid_validation_gap_baseline')
    if db.get_bind().dialect.name == 'postgresql':
        db.connection(execution_options={'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True})
    with db.no_autoflush:
        validation = validation_inventory(db, as_of_date=run_date, sample_limit=5, known_hashes=hashes)
    return comparison_report(run_date, str(baseline.as_of_date), hashes, validation)


@router.post('/internal/daily-radar/gap-reports', dependencies=[Depends(require_daily_radar_internal_auth)])
def register_gap_report(run_date: date, baseline: ValidationGapBaseline, applicable: bool = True,
                        db: Session = Depends(get_db)):
    return register(db, run_date, baseline, applicable=applicable)


@router.get('/internal/daily-radar/gap-reports/due', dependencies=[Depends(require_daily_radar_internal_auth)])
def due_gap_reports(db: Session = Depends(get_db)):
    return {'reports': pending(db)}


@router.post('/internal/daily-radar/gap-reports/resume', dependencies=[Depends(require_daily_radar_internal_auth)])
def resume_gap_reports(db: Session = Depends(get_db)):
    return {'reports': resume_reports(db)}


@router.post('/internal/daily-radar/gap-reports/{key}/advance', dependencies=[Depends(require_daily_radar_internal_auth)])
def advance_gap_report(key: str, step: int = Query(ge=0), db: Session = Depends(get_db),
                       max_pages: Annotated[int, Query(ge=1, le=MAX_BATCH_PAGES)] = 1,
                       defer_if_runnable: bool = False):
    return advance(db, key, expected_step=step, max_pages=max_pages, defer_if_runnable=defer_if_runnable)


@router.post('/internal/daily-radar/gap-reports/{key}/ack', dependencies=[Depends(require_daily_radar_internal_auth)])
def acknowledge_gap_report(key: str, step: int = Query(ge=0), db: Session = Depends(get_db)):
    return acknowledge(db, key, step)
