from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from ai_stock_sentinel.db.models import DailyRadarPreparedRun, DailyRadarForwardValidationResult, RadarWorkItem, RadarJobWork
from ai_stock_sentinel.daily_radar import jobs
from ai_stock_sentinel.daily_radar.work_executor import advance_job
from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_VALIDATION_WINDOWS
from radar_calendar_support import calendar
from test_daily_radar_validation_read import add_run, add_candidate
from test_radar_jobs import db
from test_radar_job_postgres import pg_engine


DAY = date(2026, 11, 6)
SIGNAL = date(2026, 6, 1)
NOW = datetime(2026, 11, 7, 2, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def small_pages(monkeypatch):
    # Exercise page boundaries cheaply; the production-size test uses the real limit.
    monkeypatch.setattr(jobs, 'WINDOW_PLAN_CANDIDATES', 5)


def seed(db, count, *, done=False):
    run = add_run(db, SIGNAL, count=count)
    candidates = []
    for i in range(count):
        c = add_candidate(db, run, f'{1200+i}.TW')
        c.input_snapshot = dict(c.input_snapshot) | {'ohlcv': {'close': 100}}
        c.data_dates = {'ohlcv': '2026-05-29'}
        candidates.append(c)
        if done:
            for version in (FORWARD_VALIDATION_VERSION, RESEARCH_VALIDATION_VERSION):
                for window in DAILY_RADAR_VALIDATION_WINDOWS:
                    db.add(DailyRadarForwardValidationResult(candidate_id=c.id, window_days=window,
                        validation_version=version, status='skipped', signal_date=SIGNAL,
                        benchmark_symbol='TAIEX', evaluation_as_of_date=DAY,
                        skip_reason='stale_candidate_price', outcome={}))
    db.add(DailyRadarPreparedRun(run_date=DAY, market='TW', selected_symbols=[], universe=[], symbol_count=0,
        step_statuses={'validation-calendar': calendar(DAY-timedelta(days=364), DAY).payload()}))
    db.commit()
    return run, candidates


def active(db, job):
    return db.scalars(select(RadarWorkItem).join(RadarJobWork).where(RadarJobWork.job_id == job.id,
        RadarJobWork.active.is_(True), RadarWorkItem.stage == 'window')).all()


def finish_plan(db, job):
    for _ in range(60):
        if (job.scope.get('window_planning') or {}).get('complete'): return
        jobs.reconcile_job(db, job.id, now=NOW)
    raise AssertionError('bounded plan did not finish')


@pytest.mark.parametrize('count', [20, 200])
def test_registration_limits_window_materialization_and_sql_calls(db, count):
    seed(db, count)
    queries = []
    engine = db.get_bind()
    def record(*a): queries.append(a[2])
    event.listen(engine, 'before_cursor_execute', record)
    try: job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    finally: event.remove(engine, 'before_cursor_execute', record)
    assert len(active(db, job)) <= 50
    assert len(queries) < 300
    assert job.scope['window_planning']['complete'] is False
    assert job.scope['intent_complete'] is False


@pytest.mark.parametrize('count', [20, 200])
def test_planning_only_advances_resume_and_keep_every_window(db, count):
    seed(db, count, done=True)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    assert len(active(db, job)) <= 50
    for w in db.scalars(select(RadarWorkItem)): w.state = 'ready'
    db.commit()
    assert jobs.job_status(db, job.id)['runnable_now'] is True
    assert jobs.due_jobs(db, now=NOW)[0]['job_id'] == job.id
    def unexpected(*a): raise AssertionError('complete saved outcomes fetched providers')
    for _ in range(count // 5 + 1):
        result = advance_job(db, job.id, handlers=SimpleNamespace(collect=unexpected), now=NOW)
        assert result['advanced_count'] == 0
        if result['intent_complete']: break
        assert result['runnable_now'] is True
    assert result['intent_complete'] is True
    assert result['runnable_now'] is False
    rows = active(db, job)
    assert rows == []
    assert job.scope['window_planning']['accounted_windows'] == count * 10
    assert job.scope['window_planning']['processed_candidates'] == count


def test_input_change_mid_plan_restarts_epoch_and_retires_old_members(db):
    _, candidates = seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    epoch = job.scope['window_planning']['revision']
    previous = {w.id for w in active(db, job) if w.scope['candidate_id'] == candidates[0].id}
    candidates[0].input_snapshot = dict(candidates[0].input_snapshot) | {'ohlcv': {'close': 101}}
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW)
    assert job.scope['window_planning']['revision'] != epoch
    assert not previous.intersection(w.id for w in active(db, job))
    finish_plan(db, job)
    assert len(active(db, job)) == 200


def test_name_and_result_writes_do_not_restart_an_unfinished_plan(db):
    _, candidates = seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    epoch = job.scope['window_planning']['revision']
    candidates[0].name = 'display only'
    db.add(DailyRadarForwardValidationResult(candidate_id=candidates[0].id, window_days=5,
        validation_version=FORWARD_VALIDATION_VERSION, status='skipped', signal_date=SIGNAL,
        evaluation_as_of_date=DAY, skip_reason='stale_candidate_price', outcome={}))
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW)
    assert job.scope['window_planning']['revision'] == epoch
    assert job.scope['window_planning']['processed_candidates'] == 10


def test_origin_change_outside_lookback_restarts_current_inventory(db):
    _, candidates = seed(db, 20)
    old = add_run(db, date(2024, 6, 3)); add_candidate(db, old, candidates[0].symbol); db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    epoch = job.scope['window_planning']['revision']
    old.status = 'invalidated'; db.commit(); jobs.reconcile_job(db, job.id, now=NOW)
    assert job.scope['window_planning']['revision'] != epoch
    finish_plan(db, job)
    assert len(active(db, job)) == 200


def test_keyset_does_not_skip_zero_or_negative_candidate_ids(db):
    _, candidates = seed(db, 20)
    candidates[0].id, candidates[1].id = -2, 0
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    finish_plan(db, job)
    assert len(active(db, job)) == 200
    assert {-2, 0} <= {w.scope['candidate_id'] for w in active(db, job)}


def test_incomplete_plan_never_calls_final_readiness_or_reports_complete(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness
    seed(db, 20, done=True)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    for w in db.scalars(select(RadarWorkItem)): w.state = 'ready'
    db.commit()
    def unexpected(*a, **k): raise AssertionError('incomplete plan audited as complete')
    monkeypatch.setattr(readiness, 'read_readiness', unexpected)
    jobs.reconcile_job(db, job.id, now=NOW, audit=True)
    assert job.scope['window_planning']['complete'] is False
    assert job.scope['intent_complete'] is False and job.scope['audit_ready'] is False


def test_new_candidate_mid_plan_restarts_and_keeps_full_cohort(db):
    run, _ = seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    old = job.scope['window_planning']['revision']
    add_candidate(db, run, '1301.TW'); run.candidate_count = 21; db.commit()
    jobs.reconcile_job(db, job.id, now=NOW)
    assert job.scope['window_planning']['revision'] != old
    finish_plan(db, job)
    assert len(active(db, job)) == 210


def test_page_filter_keeps_full_pool_counts_and_explicit_empty_scope(db):
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
    from ai_stock_sentinel.daily_radar.readiness import inventory_items
    _, candidates = seed(db, 20)
    scoped = forward_validation_candidates_from_runs(db, market='TW', end_date=DAY,
        candidate_ids=[candidates[0].id])
    assert len(scoped) == 1 and scoped[0]['daily_selected_pool_count'] == 20
    assert list(inventory_items(db, as_of_date=DAY, candidate_ids=[])) == []
    assert len(list(inventory_items(db, as_of_date=DAY, candidate_ids=[candidates[0].id]))) == 10
    assert len(list(inventory_items(db, as_of_date=DAY))) == 200


def test_unused_large_snapshot_fields_do_not_restart_plan(db):
    _, candidates = seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    revision = job.scope['window_planning']['revision']
    candidates[0].input_snapshot = dict(candidates[0].input_snapshot) | {'unused_history': 'x'*100_000}
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW)
    assert job.scope['window_planning']['revision'] == revision
    assert job.scope['window_planning']['processed_candidates'] == 10


def test_postgres_epoch_uses_only_validation_inputs(pg_engine):
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base
    from ai_stock_sentinel.daily_radar.planning_inventory import inventory_input_revision
    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as db:
        _, candidates = seed(db, 20)
        first = inventory_input_revision(db, as_of_date=DAY)
        candidates[0].name = 'display only'
        candidates[0].input_snapshot = dict(candidates[0].input_snapshot) | {'unused_history': 'x'*100_000}
        db.commit()
        assert inventory_input_revision(db, as_of_date=DAY) == first
        candidates[0].input_snapshot = dict(candidates[0].input_snapshot) | {'ohlcv': {'close': 101}}
        db.commit()
        assert inventory_input_revision(db, as_of_date=DAY) != first


def test_postgres_concurrent_pages_resume_without_skipping_candidates(pg_engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base, RadarJob
    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as db:
        seed(db, 20, done=True)
        job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
        job_id = job.id
    start = Barrier(2)
    def page(_):
        with Session(pg_engine) as db:
            start.wait(timeout=10)
            jobs.reconcile_job(db, job_id, now=NOW)
    with ThreadPoolExecutor(max_workers=2) as executor: list(executor.map(page, range(2)))
    with Session(pg_engine) as db:
        job = db.get(RadarJob, job_id)
        assert job.scope['window_planning']['processed_candidates'] == 15
        assert len(active(db, job)) == 0
        assert job.scope['window_planning']['accounted_windows'] == 150
        finish_plan(db, job)
        assert len(active(db, job)) == 0
        assert job.scope['window_planning']['accounted_windows'] == 200


def test_postgres_last_page_rechecks_input_epoch_before_completing(pg_engine, monkeypatch):
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base, DailyRadarCandidate
    from ai_stock_sentinel.daily_radar import readiness
    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as db:
        _, candidates = seed(db, 6)
        first_id = candidates[0].id
        job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
        original = readiness.inventory_items
        changed = []
        def inventory(*a, **k):
            yield from original(*a, **k)
            if not changed:
                with Session(pg_engine) as other:
                    candidate = other.get(DailyRadarCandidate, first_id)
                    candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 101}}
                    other.commit()
                changed.append(True)
        monkeypatch.setattr(readiness, 'inventory_items', inventory)
        jobs.reconcile_job(db, job.id, now=NOW)
        assert job.scope['window_planning']['complete'] is False
        assert job.scope['intent_complete'] is False
        finish_plan(db, job)
        assert len(active(db, job)) == 60


def test_missing_calendar_requeues_its_owner_and_stops_window_claims(db):
    seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    row = db.scalar(select(DailyRadarPreparedRun)); row.step_statuses = {}
    calendar_work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'calendar'))
    calendar_work.state, calendar_work.result = 'ready', {}
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW, audit=True)
    assert job.scope['window_planning']['state'] == 'waiting_calendar'
    assert calendar_work.state == 'pending'
    assert active(db, job) == []
    assert job.scope['intent_complete'] is False


def test_calendar_conflict_stays_blocked_despite_covering_saved_proof(db):
    from ai_stock_sentinel.daily_radar.work_handlers import Collected
    from ai_stock_sentinel.daily_radar.trading_calendar import save_calendar
    seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'calendar'))
    for other in db.scalars(select(RadarWorkItem)):
        if other.id != work.id: other.state = 'ready'
    # Collected before a concurrent publisher's covering proof was committed.
    captured = calendar(DAY-timedelta(days=364), DAY, closed=(SIGNAL,))
    def collect(claim):
        assert claim.stage == 'calendar'
        return Collected(lambda db: save_calendar(db, captured))
    db.commit()
    advance_job(db, job.id, handlers=SimpleNamespace(collect=collect), now=NOW)
    assert (work.state, work.reason, work.retry_at) == ('needs_review', 'calendar_evidence_conflict', None)
    jobs.reconcile_job(db, job.id, now=NOW)
    assert work.state == 'needs_review'
    assert job.scope['intent_complete'] is False


def test_explicit_calendar_resolution_retries_owner_before_completion(db):
    seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'calendar'))
    # Simulate the separately authorized review/repair resetting its owner.
    work.state, work.reason, work.retry_at = 'pending', None, NOW
    for other in db.scalars(select(RadarWorkItem)):
        if other.id != work.id: other.state = 'ready'
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW)
    assert work.state == 'pending'
    assert job.scope['intent_complete'] is False
    # The real calendar handler must accept the proof before the owner is ready.
    advance_job(db, job.id, now=NOW)
    assert work.state == 'ready'
    finish_plan(db, job)
    assert len(active(db, job)) == 200


def test_late_page_preserves_earliest_result_audit_for_repaired_outcomes(db):
    _, candidates = seed(db, 6, done=True)
    row = db.scalar(select(DailyRadarForwardValidationResult).where(
        DailyRadarForwardValidationResult.candidate_id == candidates[0].id,
        DailyRadarForwardValidationResult.validation_version == FORWARD_VALIDATION_VERSION,
        DailyRadarForwardValidationResult.window_days == 5))
    row.status, row.target_date = 'validated', date(2026, 6, 9)
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    work = next(w for w in active(db, job) if w.scope['candidate_id'] == candidates[0].id
        and w.lane == 'signal_close' and w.scope['window_days'] == 5)
    assert work.state == 'needs_review'
    # An authorized repair updates the result after this page was registered.
    row.status, row.target_date = 'skipped', None
    db.commit()
    later = NOW + timedelta(minutes=51)
    jobs.reconcile_job(db, job.id, now=later)
    assert job.scope['window_planning']['complete'] is True
    assert job.scope['window_inventory_audited_at'] == NOW.isoformat()
    jobs.reconcile_job(db, job.id, now=later)
    assert work.state == 'ready'
    assert job.scope['window_result_audit']['processed_candidates'] == 5


def test_first_dated_validation_registers_due_windows_before_old_candidates(db):
    seed(db, 20)
    recent = add_candidate(db, add_run(db, date(2026, 10, 30)), '2615.TW')
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], owner='validation', now=NOW)
    assert {(w.lane, w.scope['window_days']) for w in active(db, job)
            if w.scope['candidate_id'] == recent.id} == {('signal_close', 5), ('next_open', 5)}
    finish_plan(db, job)
    assert len(active(db, job)) == 202


def test_following_dated_job_picks_up_missed_sessions_and_skips_old_work(db):
    seed(db, 20)
    previous_day = date(2026, 11, 3)
    db.add(DailyRadarPreparedRun(run_date=previous_day, market='TW', selected_symbols=[], universe=[],
        symbol_count=0, step_statuses={'validation-calendar': calendar(previous_day-timedelta(days=364), previous_day).payload()}))
    recent = [add_candidate(db, add_run(db, date(2026, 10, day)), f'23{day}.TW') for day in (28, 29, 30)]
    db.commit()
    previous = jobs.create_job(db, run_date=previous_day, lanes=['signal_close'], owner='validation', now=NOW)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close'], owner='validation', now=NOW)
    finish_plan(db, job)
    assert {(w.scope['candidate_id'], w.scope['window_days'], w.scope['expected_target_date'])
            for w in active(db, job)} == {(c.id, 5, f'2026-11-0{i}') for i, c in enumerate(recent, 4)}
    assert len(active(db, previous)) > 0
    assert jobs.create_job(db, run_date=DAY, lanes=['signal_close'], owner='validation', now=NOW).id == job.id


def test_daily_intent_can_finish_while_global_audit_retains_old_gaps(db):
    from ai_stock_sentinel.db.models import RadarJob
    seed(db, 2)
    previous = RadarJob(job_key='predecessor', market='TW', lanes=['signal_close'],
        run_date=DAY-timedelta(days=1), state='pending',
        scope={'scheduler_owner':'validation', 'dated_registration':True})
    db.add(previous)
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close'], owner='validation', now=NOW)
    for work in db.scalars(select(RadarWorkItem)):
        work.state = 'ready'
    db.commit()
    jobs.reconcile_job(db, job.id, now=NOW, audit=True)
    status = jobs.job_status(db, job.id)
    lane = status['last_audit']['validation']['signal_close']
    assert status['intent_complete'] and not lane['ready'] and lane['unresolved_count'] == 10
    assert lane['due_interval']['unresolved_count'] == 0
    assert job.scope['window_plan'] == job.scope['window_planning']['revision']


def test_bootstrap_does_not_mix_a_shorter_overdue_horizon_into_first_page(db):
    seed(db, 4)
    candidate = add_candidate(db, add_run(db, date(2026, 10, 23)), '2330.TW')
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close'], owner='validation', now=NOW)
    first = [w.scope['window_days'] for w in active(db, job) if w.scope['candidate_id']==candidate.id]
    assert first == [10]
    finish_plan(db, job)
    assert {w.scope['window_days'] for w in active(db, job) if w.scope['candidate_id']==candidate.id} == {5, 10}


def test_missed_session_candidates_do_not_fill_current_session_page(db):
    from ai_stock_sentinel.db.models import RadarJob
    seed(db, 4)
    db.add(RadarJob(job_key='previous-date', market='TW', lanes=['signal_close'],
                    run_date=date(2026, 11, 3), state='pending',
                    scope={'scheduler_owner':'validation','dated_registration':True}))
    catchup = add_run(db, date(2026, 10, 28), count=9)
    for n in range(9):
        add_candidate(db, catchup, f'{2500+n}.TW')
    fresh = add_candidate(db, add_run(db, date(2026,10,30)), '2330.TW')
    db.commit()
    job = jobs.create_job(db,run_date=DAY,lanes=['signal_close'],owner='validation',now=NOW)
    assert {w.scope['candidate_id'] for w in active(db,job)} == {fresh.id}
    finish_plan(db, job)
    assert len(active(db,job)) == 10


def test_targetless_gap_stays_in_global_review_without_blocking_daily_interval(db):
    from ai_stock_sentinel.daily_radar.readiness import validation_inventory
    seed(db, 1)
    add_candidate(db, add_run(db,date(2026,10,31)), '2330.TW')  # Saturday
    db.commit()
    report = validation_inventory(db,as_of_date=DAY,due_after='2026-11-05')['signal_close']
    assert report['ready'] is False
    assert any(g['reason']=='non_trading_signal_date' for g in report['gaps'])
    assert report['due_interval']['unresolved_count'] == 0


def test_dated_planning_keeps_its_cursor_after_same_day_scoring(db):
    seed(db, 20)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], owner='validation', now=NOW)
    first = dict(job.scope['window_planning'])
    add_candidate(db, add_run(db, DAY), '2615.TW')
    add_candidate(db, add_run(db, DAY - timedelta(days=1)), '2616.TW')
    db.commit()
    jobs.reconcile_job(db, job.id, now=NOW)
    later = job.scope['window_planning']
    assert later['revision'] == first['revision']
    assert later['processed_candidates'] > first['processed_candidates']
    assert later['cursor'] > first['cursor']


def test_first_dated_history_retains_recent_non_trading_origin_review(db):
    seed(db, 1)
    sunday = date(2026, 11, 1)
    invalid = add_candidate(db, add_run(db, sunday), '2615.TW')
    db.commit()
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], owner='validation', now=NOW)
    finish_plan(db, job)
    gaps = [w for w in active(db, job) if w.scope['candidate_id'] == invalid.id]
    assert gaps and all(w.scope['reason'] == 'non_trading_signal_date' for w in gaps)


def test_last_rescan_page_advances_only_one_closing_page_and_resumes(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness

    seed(db, 6, done=True)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    finish_plan(db, job)
    for work in db.scalars(select(RadarWorkItem)):
        work.state = 'ready'
    db.commit()
    later = NOW + timedelta(minutes=51)
    jobs.reconcile_job(db, job.id, now=later)
    assert job.scope['window_result_audit']['processed_candidates'] == 5
    expected = readiness.validation_inventory(db, as_of_date=DAY, settle_later_results=True)
    monkeypatch.setattr(readiness, 'VALIDATION_AUDIT_CANDIDATES', 2, raising=False)
    pages = []
    original = readiness.inventory_items

    def observe(*args, **kwargs):
        pages.append(kwargs.get('candidate_ids'))
        yield from original(*args, **kwargs)

    monkeypatch.setattr(readiness, 'inventory_items', observe)
    for processed in (2, 4, 6):
        result = advance_job(db, job.id, now=later)
        assert all(page is not None for page in pages), 'closing audit read the entire candidate history'
        if processed < 6:
            assert result['runnable_now'] and not result['intent_complete']
            assert result['closing_audit']['processed_candidates'] == processed
            assert result['last_audit'] is None
        if processed == 2:
            def interrupted(*args, **kwargs):
                yield next(original(*args, **kwargs))
                raise TimeoutError('interrupted after reading a window')

            with monkeypatch.context() as patch:
                patch.setattr(readiness, 'inventory_items', interrupted)
                with pytest.raises(TimeoutError):
                    advance_job(db, job.id, now=later)
            db.rollback()
            assert jobs.job_status(db, job.id)['closing_audit']['processed_candidates'] == 2
        db.expire_all()
    assert result['intent_complete'] and not result['runnable_now']
    assert result['last_audit']['validation'] == expected
    assert [len(page) for page in pages] == [1, 2, 2, 2]
    advance_job(db, job.id, now=later)
    assert [len(page) for page in pages] == [1, 2, 2, 2]


@pytest.mark.parametrize('changed', ['result', 'candidate', 'calendar'])
def test_closing_audit_rejects_mixed_revisions_and_keeps_last_complete_report(db, monkeypatch, changed):
    from ai_stock_sentinel.daily_radar import readiness

    _, candidates = seed(db, 6, done=True)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    finish_plan(db, job)
    for work in db.scalars(select(RadarWorkItem)):
        work.state = 'ready'
    db.commit()
    jobs.reconcile_job(db, job.id, now=NOW, audit=True)
    previous = job.scope['audit']
    later = NOW + timedelta(minutes=51)
    monkeypatch.setattr(readiness, 'VALIDATION_AUDIT_CANDIDATES', 2)
    jobs.reconcile_job(db, job.id, now=later)
    advance_job(db, job.id, now=later)
    assert job.scope['closing_audit']['processed_candidates'] == 2
    if changed == 'result':
        row = db.scalar(select(DailyRadarForwardValidationResult).where(
            DailyRadarForwardValidationResult.candidate_id == candidates[0].id))
        db.delete(row)
    elif changed == 'candidate':
        candidates[0].data_dates = {'ohlcv': str(SIGNAL)}
    else:
        prepared = db.scalar(select(DailyRadarPreparedRun))
        prepared.step_statuses = {'validation-calendar': calendar(DAY-timedelta(days=364), DAY, closed=(SIGNAL,)).payload()}
    db.commit()
    expected = readiness.validation_inventory(db, as_of_date=DAY, settle_later_results=True)
    assert expected != previous['validation']
    for _ in range(12):
        result = advance_job(db, job.id, now=later)
        if result['last_audit'] != previous:
            assert result['last_audit']['validation'] == expected
            break
        assert result['intent_complete'] is False
        if not result['runnable_now']:
            # Replanning may find required repairs before the closing pass is eligible.
            assert any(w.state not in {'ready', 'terminal'} for w in active(db, job))
            break
    else:
        pytest.fail('audit never published the corrected report or scheduled the required repair')


def test_concurrent_closing_pages_publish_once_after_rechecking_earlier_results(pg_engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base, RadarJob
    from ai_stock_sentinel.daily_radar import readiness

    Base.metadata.create_all(pg_engine)
    monkeypatch.setattr(readiness, 'VALIDATION_AUDIT_CANDIDATES', 2)
    with Session(pg_engine) as db:
        _, candidates = seed(db, 6, done=True)
        job = jobs.create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
        finish_plan(db, job)
        job_id, first_id = job.id, candidates[0].id
        for work in db.scalars(select(RadarWorkItem)):
            work.state = 'ready'
        db.commit()

    start = Barrier(2)
    def page():
        with Session(pg_engine) as db:
            start.wait(timeout=10)
            return advance_job(db, job_id, now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(page) for _ in range(2)]
        assert all(call.result()['runnable_now'] for call in calls)
    with Session(pg_engine) as reader:
        assert jobs.job_status(reader, job_id)['closing_audit']['processed_candidates'] == 4

    original = readiness.inventory_items
    def change_after_read(*args, **kwargs):
        yield from original(*args, **kwargs)
        with Session(pg_engine) as writer:
            row = writer.scalar(select(DailyRadarForwardValidationResult).where(
                DailyRadarForwardValidationResult.candidate_id == first_id))
            writer.delete(row)
            writer.commit()

    with Session(pg_engine) as db:
        with monkeypatch.context() as m:
            m.setattr(readiness, 'inventory_items', change_after_read)
            result = advance_job(db, job_id, now=NOW)
        assert result['last_audit'] is None and not result['intent_complete']
        assert result['closing_audit']['processed_candidates'] == 0 and result['runnable_now']
        expected = readiness.validation_inventory(db, as_of_date=DAY, settle_later_results=True)
        for _ in range(3):
            result = advance_job(db, job_id, now=NOW)
        assert result['last_audit']['validation'] == expected
        assert db.get(RadarJob, job_id).scope['window_result_audit']['state'] == 'planning'


def test_closing_pages_preserve_full_report_gap_samples_order_and_calendar(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness

    _, candidates = seed(db, 23)
    for i, candidate in enumerate(candidates):
        candidate.observation_score = i % 3
    older = add_run(db, SIGNAL - timedelta(days=5))
    add_candidate(db, older, '2233.TW', score=99)
    db.commit()
    day = SimpleNamespace(run_date=DAY, lanes=['signal_close', 'next_open'])
    scope = {'window_due_after': '2026-11-05'}
    expected = readiness.validation_inventory(db, as_of_date=DAY, settle_later_results=True,
                                              due_after=scope['window_due_after'])
    monkeypatch.setattr(readiness, 'VALIDATION_AUDIT_CANDIDATES', 5)
    for _ in range(5):
        readiness.read_validation_page(db, day, scope, NOW)
    assert scope['closing_audit']['final']['validation'] == expected
    for lane in expected.values():
        assert len(lane['gaps']) == 100 and lane['gaps_truncated']
        assert lane['due_interval']['unresolved_count'] == 0 < lane['unresolved_count']


def test_closing_revision_tracks_when_a_later_calendar_became_available(db):
    from ai_stock_sentinel.daily_radar.planning_inventory import audit_revision

    _, candidates = seed(db, 1, done=True)
    later = DAY + timedelta(days=4)
    row = db.scalar(select(DailyRadarForwardValidationResult).where(
        DailyRadarForwardValidationResult.candidate_id == candidates[0].id))
    row.evaluation_as_of_date = later
    proof = DailyRadarPreparedRun(run_date=later, market='TW', selected_symbols=[], universe=[], symbol_count=0,
        step_statuses={'validation-calendar': calendar(DAY-timedelta(days=364), DAY).payload()})
    db.add(proof)
    db.commit()
    original = audit_revision(db, DAY)
    proof.run_date = later - timedelta(days=1)
    db.commit()
    assert audit_revision(db, DAY) != original


def test_closing_audit_does_not_publish_a_page_from_a_temporary_candidate_order(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness

    _, candidates = seed(db, 6)
    job = SimpleNamespace(run_date=DAY, lanes=['signal_close', 'next_open'])
    scope = {}
    expected = readiness.validation_inventory(db, as_of_date=DAY, settle_later_results=True)
    monkeypatch.setattr(readiness, 'VALIDATION_AUDIT_CANDIDATES', 2)
    readiness.read_validation_page(db, job, scope, NOW)
    score = candidates[2].observation_score
    candidates[2].observation_score = 100
    db.commit()
    readiness.read_validation_page(db, job, scope, NOW)
    candidates[2].observation_score = score
    db.commit()
    for _ in range(5):
        readiness.read_validation_page(db, job, scope, NOW)
        if 'final' in scope['closing_audit']:
            break
    assert scope['closing_audit']['final']['validation'] == expected


def test_sealing_keeps_source_writes_out_until_the_report_commits(pg_engine, monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base
    from ai_stock_sentinel.daily_radar import closing_audit

    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as reader, Session(pg_engine) as writer:
        _, candidates = seed(reader, 2, done=True)
        job = jobs.create_job(reader, run_date=DAY, lanes=['signal_close'], now=NOW)
        for work in reader.scalars(select(RadarWorkItem)):
            work.state = 'ready'
        reader.commit()
        first = candidates[0].id
        protected = []
        original = closing_audit.audit_revision
        def repair_after_version_check(*args):
            version = original(*args)
            writer.execute(text("SET LOCAL lock_timeout='100ms'"))
            with pytest.raises(DBAPIError) as blocked:
                writer.execute(text('DELETE FROM daily_radar_forward_validation_results WHERE candidate_id=:id'),
                               {'id': first})
            assert blocked.value.orig.pgcode == '55P03'
            writer.rollback()
            protected.append(True)
            return version
        monkeypatch.setattr(closing_audit, 'audit_revision', repair_after_version_check)
        jobs.reconcile_job(reader, job.id, now=NOW, audit=True)
        assert protected == [True] and job.scope['intent_complete']
        writer.execute(text('DELETE FROM daily_radar_forward_validation_results WHERE candidate_id=:id'), {'id': first})
        writer.commit()


def test_delayed_seal_starts_backoff_at_contention_and_concurrent_sealer_honors_it(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import closing_audit

    seed(db, 2, done=True)
    job = jobs.create_job(db, run_date=DAY, lanes=['signal_close'], now=NOW)
    for work in db.scalars(select(RadarWorkItem)):
        work.state = 'ready'
    db.commit()
    clock = [NOW]
    attempts = []
    def busy(*args):
        clock[0] += timedelta(seconds=20)
        attempts.append(clock[0])
        return False

    monkeypatch.setattr(jobs, 'database_now', lambda db, override=None: override or clock[0])
    monkeypatch.setattr(closing_audit, 'database_now', lambda db, override=None: override or clock[0])
    monkeypatch.setattr(closing_audit, 'later_evidence_available', busy)
    result = advance_job(db, job.id)
    assert datetime.fromisoformat(job.scope['closing_audit']['retry_at']) == NOW + timedelta(seconds=35)
    assert not result['intent_complete']
    job_id = job.id
    db.commit()
    closing_audit._seal(db, job_id, None, False)  # A second request already finished its read phase.
    assert attempts == [NOW + timedelta(seconds=20)]
