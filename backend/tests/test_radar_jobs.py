from datetime import date, datetime, timezone, timedelta
import pytest
from sqlalchemy import create_engine, event, select, func
from sqlalchemy.orm import Session
from test_radar_work_queue import jsonb
from ai_stock_sentinel.db.models import Base, DailyRadarPreparedRun, RadarJob, RadarWorkItem, RadarJobWork, StockAnalysisCache
from ai_stock_sentinel.daily_radar.work_queue import aware, claim_work, finish_work
from ai_stock_sentinel.daily_radar.jobs import create_job, reconcile_job, job_status, due_jobs, resume_jobs, stage_time

NOW = datetime(2026, 11, 7, 2, tzinfo=timezone.utc)

@pytest.fixture
def db(tmp_path):
    engine = create_engine('sqlite+pysqlite:///' + str(tmp_path / 'jobs.sqlite'))
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_idempotent_intent_and_cross_midnight_resume_keep_date(db):
    job = create_job(db, run_date=date(2026, 11, 6), now=NOW)
    again = create_job(db, run_date=date(2026, 11, 6), now=NOW + timedelta(days=2))
    assert again.id == job.id
    assert due_jobs(db, now=NOW + timedelta(days=2))[0]['run_date'] == '2026-11-06'
    assert job_status(db, job.id)['data_ready'] is False
    assert db.scalar(select(func.count()).select_from(RadarJob)) == 1


@pytest.fixture
def failed_radar_job(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness

    day = date(2026, 11, 6)
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', selected_symbols=['2330.TW'],
                                 universe=[], symbol_count=1))
    db.add(StockAnalysisCache(symbol='2317.TW', record_date=day))
    db.commit()
    job = create_job(db, run_date=day, lanes=['auxiliary', 'publication'], owner='radar', now=NOW)
    work = {}
    for item in db.scalars(select(RadarWorkItem)):
        item.state, item.retry_at = 'ready', None
        if item.stage in {'ohlcv', 'managed-raw'}:
            item.state, item.reason = 'failed_internal', 'radar_collection_mutated_domain'
        elif item.stage == 'scoring':
            item.state, item.reason = 'waiting_dependency', 'prerequisite_data_invalidated'
        work[item.stage] = item
    job.next_attempt_at = NOW + timedelta(hours=1)
    db.commit()
    # Keep the publication audit focused on the one missing OHLCV input.
    steps = {step: {'status': 'completed'} for step in
             ('refresh-lending', 'refresh-full-margin', 'refresh-market-context')}
    monkeypatch.setattr(readiness, 'scoring_prerequisite_inputs',
                        lambda db, run_date: (None, steps, [{'step': 'refresh-ohlcv'}], [], {}))
    return job, work


def test_scheduled_resume_and_advance_do_not_retry_internal_failures(db, failed_radar_job):
    from ai_stock_sentinel.daily_radar.work_executor import advance_job

    job, work = failed_radar_job
    reconcile_job(db, job.id, now=NOW, recheck_publication=False)
    later = NOW + timedelta(hours=1)
    assert resume_jobs(db, owner='radar', now=later, publication_schedule=True) == [
        {'job_id': job.id, 'run_date': str(job.run_date), 'service_class': 'maintenance'}]
    assert claim_work(db, job_id=job.id, owner='radar', now=later) is None
    assert advance_job(db, job.id, owner='radar', now=later)['advanced_count'] == 0
    for stage in ('ohlcv', 'managed-raw'):
        item = work[stage]
        assert (item.state, item.reason, item.retry_at) == ('failed_internal', 'radar_collection_mutated_domain', None)
        assert claim_work(db, work_id=item.id, now=later) is None


def test_only_explicit_recheck_reopens_failed_scoring_with_complete_inputs(db, failed_radar_job, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness

    job, work = failed_radar_job
    for stage in ('ohlcv', 'managed-raw'):
        work[stage].state, work[stage].reason = 'ready', None
    scoring = work['scoring']
    scoring.state, scoring.reason = 'failed_internal', 'scoring_internal_error'
    db.commit()

    steps = {step: {'status': 'completed'} for step in readiness.DAILY_RADAR_REQUIRED_REFRESH_STEPS}
    monkeypatch.setattr(readiness, 'scoring_prerequisite_inputs',
                        lambda db, run_date: (None, steps, [], [], {}))
    reconcile_job(db, job.id, now=NOW, audit=True, recheck_publication=False)
    assert work['ohlcv'].state == 'ready'
    assert (scoring.state, scoring.reason, scoring.retry_at) == ('failed_internal', 'scoring_internal_error', None)
    assert claim_work(db, work_id=scoring.id, now=NOW) is None

    reconcile_job(db, job.id, now=NOW, audit=True, recheck_publication=True)
    assert (scoring.state, scoring.reason) == ('pending', 'internal_failure_recheck')
    assert aware(scoring.retry_at) == NOW
    assert claim_work(db, work_id=scoring.id, now=NOW).work_id == scoring.id


def test_publication_recheck_recovers_shared_and_auxiliary_failures_then_scoring(db, failed_radar_job):
    sibling, work = failed_radar_job
    day = sibling.run_date
    previous = create_job(db, run_date=day - timedelta(days=1), lanes=['publication'], owner='radar', now=NOW)
    other_day = db.scalar(select(RadarWorkItem).where(RadarWorkItem.run_date == previous.run_date,
                                                     RadarWorkItem.stage == 'market-session'))
    validation = create_job(db, run_date=day, lanes=['signal_close', 'next_open'], owner='validation', now=NOW)
    calendar = db.scalar(select(RadarWorkItem).where(RadarWorkItem.lane == 'validation'))
    for item in (calendar, other_day):
        item.state, item.reason, item.retry_at = 'failed_internal', 'unchanged', None
    held = work['avwap']
    held.state, held.lease_token, held.lease_expires_at = 'running', 'held', NOW + timedelta(minutes=3)
    db.commit()

    repair = create_job(db, run_date=day, lanes=['publication'], owner='radar', recheck_publication=True, now=NOW)
    assert repair.id != sibling.id
    assert db.get(RadarJobWork, (repair.id, work['managed-raw'].id)) is None
    for stage in ('ohlcv', 'managed-raw'):
        item = work[stage]
        assert (item.state, item.reason) == ('pending', 'internal_failure_recheck')
        assert aware(item.retry_at) == NOW
    assert aware(sibling.next_attempt_at) == NOW
    assert sibling.id in {row['job_id'] for row in resume_jobs(db, owner='radar', now=NOW)}
    assert db.get(RadarJobWork, (validation.id, calendar.id)).active
    for item in (calendar, other_day):
        assert (item.state, item.reason, item.retry_at) == ('failed_internal', 'unchanged', None)
    assert (held.state, held.lease_token, aware(held.lease_expires_at)) == ('running', 'held', NOW + timedelta(minutes=3))
    assert work['scoring'].state == 'waiting_dependency'

    for stage in ('ohlcv', 'scoring'):
        assert work[stage].state == 'pending'
        claim = claim_work(db, job_id=repair.id, owner='radar', now=NOW)
        assert claim.work_id == work[stage].id
        finish_work(db, claim, state='ready', now=NOW)
        db.commit()
        reconcile_job(db, repair.id, now=NOW)
        assert work[stage].state == 'ready'
    assert claim_work(db, job_id=sibling.id, owner='radar', now=NOW).stage == 'managed-raw'


def test_recheck_only_wakes_active_unsplit_radar_siblings_in_the_same_market(db):
    from ai_stock_sentinel.daily_radar.jobs import unit

    day = date(2026, 11, 6)
    repair = create_job(db, run_date=day, lanes=['publication'], owner='radar', now=NOW)
    earlier, later = NOW - timedelta(hours=1), NOW + timedelta(hours=1)

    def sibling(name, *, market='TW', active=True, scope=None, due=later):
        job = RadarJob(job_key=name, run_date=day, market=market, lanes=['auxiliary'],
                       scope=scope or {}, next_attempt_at=due)
        db.add(job)
        db.flush()
        work = unit(db, job, 'managed-raw', scope={'symbol': name}, lane='auxiliary', required=False, now=NOW)
        work.state, work.retry_at = 'failed_internal', None
        db.get(RadarJobWork, (job.id, work.id)).active = active
        return job, work

    dormant = sibling('dormant', due=None)
    overdue = sibling('overdue', due=earlier)
    excluded = [sibling('inactive', active=False), sibling('other-market', market='US'),
                sibling('split', scope={'successors': {'radar': repair.id}})]
    db.commit()
    reconcile_job(db, repair.id, now=NOW, recheck_publication=True)
    assert dormant[1].state == overdue[1].state == 'pending'
    assert aware(dormant[0].next_attempt_at) == NOW
    assert aware(overdue[0].next_attempt_at) == earlier
    for job, work in excluded:
        assert work.state == 'failed_internal' and aware(job.next_attempt_at) == later


def test_finishing_an_inherited_audit_does_not_implicitly_retry_failures(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import jobs

    day = date(2026, 11, 6)
    create_job(db, run_date=day, lanes=['publication', 'next_open'], now=NOW)
    session = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'market-session'))
    session.state, session.retry_at = 'failed_internal', None
    db.commit()
    with monkeypatch.context() as patch:
        patch.setattr(jobs, 'INHERIT_PAGE_SIZE', 1)
        child = create_job(db, run_date=day, lanes=['publication'], owner='radar', now=NOW, recheck_publication=True)
    assert child.scope['recheck_after_inherit']
    reconcile_job(db, child.id, now=NOW, recheck_publication=False)
    assert 'recheck_after_inherit' not in child.scope
    assert session.state == 'failed_internal'
    reconcile_job(db, child.id, now=NOW, recheck_publication=True)
    assert session.state == 'pending'


def test_publication_reconcile_reads_existing_queue_in_batches(db):
    day = date(2026, 11, 6)
    symbols = [f'{code}.TW' for code in range(1000, 1221)]
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', selected_symbols=symbols,
                                  universe=[], symbol_count=len(symbols)))
    db.commit()
    job_id = create_job(db, run_date=day, lanes=['publication'], now=NOW).id
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement.upper().split())

    engine = db.get_bind()
    event.listen(engine, 'before_cursor_execute', record)
    try:
        reconcile_job(db, job_id, now=NOW)
    finally:
        event.remove(engine, 'before_cursor_execute', record)

    queue_writes = [sql for sql in statements if sql[0] in {'INSERT', 'UPDATE', 'DELETE'}
                    and {'RADAR_WORK_ITEMS', 'RADAR_JOB_WORK'}.intersection(sql[:3])]
    assert not queue_writes, f'Existing queue issued {len(queue_writes)} writes'
    assert len(statements) < 80
    items = db.scalars(select(RadarWorkItem).order_by(RadarWorkItem.id)).all()
    assert len(items) == 671
    scoring = next(item for item in items if item.stage == 'scoring')
    inputs = [item for item in items if item.stage in {'lending', 'full-margin', 'ohlcv', 'market-context'}]
    assert scoring.dependencies == [item.work_key for item in inputs]
    assert [item.scope['symbol'] for item in inputs if item.stage == 'ohlcv'] == symbols


def test_publication_reconcile_repairs_missing_and_changed_memberships(db):
    day = date(2026, 11, 6)
    symbols = ['2330.TW', '2317.TW']
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', selected_symbols=symbols,
                                  universe=[], symbol_count=len(symbols)))
    db.commit()
    job_id = create_job(db, run_date=day, lanes=['publication'], now=NOW).id
    items = db.scalars(select(RadarWorkItem).order_by(RadarWorkItem.id)).all()
    for item in items:
        if item.stage in {'market-session', 'institutional', 'market-bars', 'prepare'}:
            item.state, item.retry_at = 'ready', None
    db.commit()
    reconcile_job(db, job_id, now=NOW)
    first, second = [item for item in items if item.stage == 'ohlcv']
    claim = claim_work(db, work_id=first.id, now=NOW)
    assert claim is not None
    membership = db.get(RadarJobWork, (job_id, first.id))
    membership.active, membership.required = False, False
    db.delete(db.get(RadarJobWork, (job_id, second.id)))
    db.commit()

    reconcile_job(db, job_id, now=NOW)

    for item in (first, second):
        membership = db.get(RadarJobWork, (job_id, item.id))
        assert membership.active and membership.required
    assert first.state == 'running' and first.lease_token == claim.token and first.attempt_count == 1
    assert second.state == 'pending'
    assert db.scalar(select(func.count()).select_from(RadarWorkItem)) == len(items)


def test_evening_stages_are_due_by_2130_taipei_without_moving_validation():
    day = date(2026, 11, 6)
    for stage, minute in [('full-margin', 15), ('ohlcv', 20), ('managed-raw', 25),
                          ('market-context', 25), ('scoring', 30)]:
        assert stage_time(day, stage) == datetime(2026, 11, 6, 13, minute, tzinfo=timezone.utc)
    assert stage_time(day, 'ohlcv') < stage_time(day, 'scoring')
    assert stage_time(day, 'calendar') == stage_time(day, 'window') == datetime(
        2026, 11, 6, 15, 50, tzinfo=timezone.utc)


def test_ready_publication_can_claim_scoring_at_2130_on_the_trading_day(db):
    day = date(2026, 11, 6)
    gate = datetime(2026, 11, 6, 13, 30, tzinfo=timezone.utc)
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', selected_symbols=['2330.TW'],
                                  universe=[], symbol_count=1))
    db.commit()
    job = create_job(db, run_date=day, lanes=['publication'], owner='radar', now=gate - timedelta(hours=3))
    for item in db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage != 'scoring')):
        item.state = 'ready'
    db.commit()
    reconcile_job(db, job.id, now=gate - timedelta(seconds=1))
    assert claim_work(db, job_id=job.id, owner='radar', now=gate - timedelta(seconds=1)) is None
    claim = claim_work(db, job_id=job.id, owner='radar', now=gate)
    assert claim.stage == 'scoring' and claim.run_date == day


def test_closed_proof_ends_publication_without_signals_but_keeps_validation_lanes(db):
    job = create_job(db, run_date=date(2026, 11, 6), now=NOW)
    claim = claim_work(db, job_id=job.id, now=NOW)
    assert claim.stage == 'market-session'
    finish_work(db, claim, state='terminal', result={'status': 'closed', 'run_date': '2026-11-06',
        'market': 'TW', 'provider': 'twse', 'dataset': 'MI_INDEX'}, now=NOW)
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    status = job_status(db, job.id)
    assert status['publication']['state'] == 'closed'
    assert status['data_ready'] is False
    assert db.scalar(select(func.count()).select_from(RadarWorkItem).where(RadarWorkItem.stage == 'scoring')) == 0
    assert db.scalar(select(func.count()).select_from(RadarWorkItem).where(RadarWorkItem.stage == 'calendar')) == 1


def test_status_never_exposes_managed_symbols_or_raw_work_scope(db):
    job = create_job(db, run_date=date(2026, 11, 6), now=NOW)
    job.scope = dict(job.scope) | {'managed_symbols': ['PRIVATE.TW']}
    db.commit()
    assert 'PRIVATE' not in str(job_status(db, job.id))


def test_prepare_discovers_bounded_historical_market_gap_and_waits_for_its_unit(db):
    from ai_stock_sentinel.daily_radar.jobs import unit
    job=create_job(db,run_date=date(2026,11,6),lanes=['publication'],now=NOW)
    units=db.scalars(select(RadarWorkItem)).all()
    for work in units:
        if work.stage in {'market-session','institutional','market-bars'}:
            work.state='ready'
    prep=next(w for w in units if w.stage=='prepare')
    prep.state='waiting_dependency';prep.result={'archive_gaps':{'2026-11-05':['TWO']}}
    db.commit();reconcile_job(db,job.id,now=NOW)
    gap=db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage=='market-bars',RadarWorkItem.scope['trade_date'].as_string()=='2026-11-05'))
    assert gap.scope['market']=='TWO' and gap.run_date==date(2026,11,6)
    assert gap.work_key in prep.dependencies and prep.state=='waiting_dependency'
    gap.state='ready';db.commit();reconcile_job(db,job.id,now=NOW)
    assert prep.state=='pending'


@pytest.mark.parametrize('newer_first',[False,True])
def test_window_sharing_and_explicit_backdated_scope(db,newer_first):
    from datetime import timedelta
    from test_daily_radar_forward_validation import _add_run,_add_candidate
    from radar_calendar_support import calendar
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun
    _add_candidate(db,_add_run(db))
    for day in (date(2026,6,8),date(2026,6,9)):
        db.add(DailyRadarPreparedRun(run_date=day,market='TW',status='prepared',selected_symbols=[],symbol_count=0,
            universe=[],errors=[],step_statuses={'validation-calendar':calendar(day-timedelta(days=364),day).payload()}))
    db.commit()
    days=[date(2026,6,8),date(2026,6,9)]
    if newer_first:days.reverse()
    for day in days:create_job(db,run_date=day,lanes=['signal_close'],now=NOW)
    windows=db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage=='window')).all()
    assert len(windows)==(2 if newer_first else 1)
    assert {w.scope['as_of_date'] for w in windows}==({'2026-06-08','2026-06-09'} if newer_first else {'2026-06-08'})


def test_existing_price_conflict_is_not_recalculated_for_each_daily_job(db, monkeypatch):
    from datetime import timedelta
    from test_daily_radar_forward_validation import _add_run, _add_candidate
    from radar_calendar_support import calendar
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun
    from ai_stock_sentinel.daily_radar import readiness

    candidate = _add_candidate(db, _add_run(db))
    candidate_id = candidate.id
    gap = {
        'candidate_id': candidate_id, 'candidate_revision': 'candidate-revision',
        'calendar_revision': 'calendar-revision', 'return_basis': 'next_open',
        'validation_version': 'daily-radar-next-open-price-v2', 'window_days': 5,
        'expected_target_date': '2026-06-08', 'state': 'retryable',
        'reason': 'conflicting_price_records', 'next_action': 'needs_review',
    }
    monkeypatch.setattr(readiness, 'inventory_items', lambda *args, **kwargs: [gap])
    for day in (date(2026, 6, 8), date(2026, 6, 9)):
        db.add(DailyRadarPreparedRun(run_date=day, market='TW', status='prepared',
            selected_symbols=[], symbol_count=0, universe=[], errors=[],
            step_statuses={'validation-calendar': calendar(day-timedelta(days=364), day).payload()}))
        db.commit()
        create_job(db, run_date=day, lanes=['next_open'], now=NOW)
        if day == date(2026, 6, 8):
            initial = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'window')).one()
            claim = claim_work(db, work_id=initial.id, now=NOW)
            assert claim is not None
            finish_work(db, claim, state='needs_review', reason=gap['reason'], now=NOW)
            db.commit()
    work = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'window')).one()
    assert work.state == 'needs_review' and work.attempt_count == 1
    assert db.scalar(select(func.count()).select_from(RadarJobWork).where(
        RadarJobWork.work_id == work.id, RadarJobWork.active.is_(True))) == 2
    assert claim_work(db, work_id=work.id, now=NOW + timedelta(days=1)) is None

    work.state, work.reason, work.retry_at = 'pending', 'source_revision_changed', NOW
    db.commit()
    day = date(2026, 6, 10)
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', status='prepared',
        selected_symbols=[], symbol_count=0, universe=[], errors=[],
        step_statuses={'validation-calendar': calendar(day-timedelta(days=364), day).payload()}))
    db.commit()
    create_job(db, run_date=day, lanes=['next_open'], now=NOW)
    assert claim_work(db, work_id=work.id, now=NOW).work_id == work.id


def test_cached_technical_conflict_retains_the_original_diagnostic(db):
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.raw_data import RawPayloadCollection
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers

    symbol = '3706.TW'
    day = date(2026, 11, 26)
    claim = SimpleNamespace(scope={'symbol': symbol}, run_date=day)
    diagnostic = {'conflicting_ohlc': {'provider': {'close': 59.6002}, 'official': {'close': 60.10}}}
    first = SimpleNamespace(diagnostics={symbol: diagnostic}, fetch=lambda *a, **kw: {})
    second = SimpleNamespace(diagnostics={}, fetch=lambda *a, **kw: pytest.fail('expected a cache hit'))
    for fetcher in (first, second):
        collection = RawPayloadCollection(day, (symbol,), fetcher)
        assert WorkHandlers(db)._capture_technical_payloads(collection, claim) == ({}, {symbol: diagnostic})
