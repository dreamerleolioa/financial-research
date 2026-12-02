from datetime import timedelta

from sqlalchemy import update

from ai_stock_sentinel.daily_radar import jobs
from ai_stock_sentinel.db.models import RadarJob, RadarWorkItem
from test_radar_input_repair import db
from test_radar_job_postgres import pg_engine
from test_radar_jobs import NOW


def test_publication_competes_by_date_before_limit(db):
    for age in range(1, 24):
        jobs.create_job(db, run_date=NOW.date() - timedelta(days=age),
                        lanes=['publication'], owner='radar', now=NOW)
    db.execute(update(RadarWorkItem).values(state='ready'))
    # Older due jobs still need their periodic audit but have no required work to claim.
    db.execute(update(RadarJob).values(next_attempt_at=NOW - timedelta(days=2)))
    day = NOW.date() - timedelta(days=1)
    jobs.create_job(db, run_date=day, lanes=['publication', 'auxiliary'], owner='radar', now=NOW)
    db.execute(update(RadarWorkItem).where(RadarWorkItem.run_date == day,
        RadarWorkItem.stage == 'market-session').values(state='pending', retry_at=NOW))
    db.commit()
    pool = jobs.resume_jobs(db, owner='radar', now=NOW, limit=4, publication_schedule=True)
    assert pool[0]['run_date'] == str(day)
    assert pool[0]['service_class'] == 'publication'
    assert len(pool) == len({row['run_date'] for row in pool}) == 4
    assert any(row['service_class'] == 'maintenance' for row in pool)


def test_time_allocation_measures_elapsed_time():
    from radar_publication_driver import PublicationSchedule
    jobs = [dict(job_id=i, run_date=str(i), service_class='maintenance') for i in range(5)]
    jobs.append(dict(job_id=5, run_date='5', service_class='publication'))
    queue = PublicationSchedule(jobs)
    elapsed = {'publication': 0, 'maintenance': 0}
    old_dates = set()
    for _ in range(55):
        job = queue.take()
        category = job['service_class']
        seconds = 1 if category == 'publication' else 3
        elapsed[category] += seconds
        if category == 'maintenance':
            old_dates.add(job['run_date'])
        queue.finish(job, seconds, again=True)
    assert abs(elapsed['publication'] - 3 * elapsed['maintenance']) <= 9
    assert len(old_dates) == 5


def test_dated_batch_commits_each_independent_symbol_and_stops_on_provider_wait(db, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import select
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun, RadarWorkAttempt
    from ai_stock_sentinel.daily_radar.work_executor import advance_job
    from ai_stock_sentinel.daily_radar.work_handlers import Collected

    day = NOW.date() - timedelta(days=1)
    symbols = [f'{i}.TW' for i in range(1200, 1423)]
    db.add(DailyRadarPreparedRun(run_date=day, market='TW', selected_symbols=symbols, universe=[], symbol_count=223))
    db.commit()
    job = jobs.create_job(db, run_date=day, lanes=['publication'], owner='radar', now=NOW)
    db.execute(update(RadarWorkItem).where(RadarWorkItem.stage.in_(
        ['market-session', 'institutional', 'market-bars', 'prepare'])).values(state='ready'))
    db.commit()
    # This synthetic collector tests leases and durable item commits; the scale
    # integration uses real domain receipts and their prerequisite audit.
    monkeypatch.setattr('ai_stock_sentinel.daily_radar.readiness.scoring_prerequisite_inputs',
                        lambda *args, **kwargs: (None, {'refresh-lending': {'status': 'completed'}}, [], None, None))
    observed = []
    def collect(claim):
        observed.append((claim.stage, claim.scope['symbol']))
        if len(observed) == 6:
            return Collected(lambda db: {'state': 'waiting_provider', 'reason': 'radar_provider_unavailable'})
        return Collected(lambda db: {'state': 'ready'})
    outcome = advance_job(db, job.id, now=NOW, owner='radar', max_publication=8, handlers=SimpleNamespace(collect=collect))
    assert outcome['advanced_count'] == 6
    assert [x[0] for x in observed] == ['lending'] * 6
    attempts = db.scalars(select(RadarWorkAttempt).order_by(RadarWorkAttempt.id)).all()
    assert [a.state for a in attempts] == ['ready'] * 5 + ['waiting_provider']
    remaining = advance_job(db, job.id, now=NOW, owner='radar', max_publication=8, handlers=SimpleNamespace(collect=collect))
    assert remaining['advanced_count'] == 8
    assert len(set(observed)) == 14


def test_resume_consumes_remaining_date_work_on_the_normal_driver_entry(tmp_path):
    from run_daily_radar_jobs import run
    day = '2026-11-30'
    jobs = [{'job_id': i, 'run_date': '2026-11-' + str(23+i), 'service_class':'maintenance'} for i in range(5)]
    jobs.append({'job_id': 7, 'run_date':day, 'service_class':'publication'})

    def replay(new):
        seconds, totals = [0], {j['run_date']: 0 for j in jobs}
        def capabilities(*args, **kwargs):
            return {'enabled':True, 'version':'radar-durable-v1', 'scoped_resume':True,
                    'publication_scheduling':new}
        def write(url, token, payload, **kwargs):
            if '/resume?' in url:
                assert ('publication_schedule=true' in url) == new
                return {'jobs':jobs}
            job = next(j for j in jobs if f"/{j['job_id']}/advance" in url)
            count = 8 if new and job['run_date'] == day else 1
            seconds[0] += 5 + count * 2
            totals[job['run_date']] += count
            return {'effective_run_date':job['run_date'], 'requested_run_date':job['run_date'],
                    'advanced_count':count, 'runnable_now':True, 'publication_runnable':job['run_date']==day}
        result = run(endpoint='https://fixture',token='fixture',output_dir=tmp_path/str(new),
                     resume=True, owner='radar', clock=lambda: seconds[0], read=capabilities,write=write,
                     max_seconds=600, max_work=150)
        assert result['budget_exhausted']
        return totals
    before, after = replay(False), replay(True)
    assert after[day] > before[day] * 3 and all(after.values())
    print(f'PUBLICATION_REPLAY before={before[day]} after={after[day]} maintenance={sum(after.values()) - after[day]}')


def test_shared_publication_chooses_sibling_with_free_slot(db):
    from sqlalchemy import select
    from ai_stock_sentinel.daily_radar.work_queue import claim_work
    day = NOW.date() - timedelta(days=1)
    busy = jobs.create_job(db, run_date=day, lanes=['publication'], owner='radar', now=NOW)
    free = jobs.create_job(db, run_date=day, lanes=['publication', 'auxiliary'], owner='radar', now=NOW)
    db.execute(update(RadarWorkItem).where(RadarWorkItem.run_date == day).values(state='pending', retry_at=NOW))
    claim = claim_work(db, job_id=busy.id, owner='radar', slot='normal', now=NOW)
    assert claim is not None
    db.commit()
    assert db.scalar(select(RadarWorkItem.id).where(RadarWorkItem.id != claim.work_id, RadarWorkItem.lane=='publication'))
    refs = jobs.resume_jobs(db, owner='radar', now=NOW, limit=1, publication_schedule=True)
    assert refs == [{'job_id':free.id, 'run_date':str(day), 'service_class':'publication'}]


def test_busy_sibling_still_counts_toward_date_service_recency(db):
    from ai_stock_sentinel.daily_radar.work_queue import claim_work
    day = NOW.date() - timedelta(days=1)
    other = jobs.create_job(db,run_date=day-timedelta(days=1),lanes=['publication'],owner='radar',now=NOW)
    busy = jobs.create_job(db,run_date=day,lanes=['publication'],owner='radar',now=NOW)
    free = jobs.create_job(db,run_date=day,lanes=['publication','auxiliary'],owner='radar',now=NOW)
    db.execute(update(RadarWorkItem).values(state='pending',retry_at=NOW))
    assert claim_work(db,job_id=busy.id,owner='radar',slot='normal',now=NOW)
    busy.last_advanced_at,free.last_advanced_at = NOW,NOW-timedelta(minutes=30)
    other.last_advanced_at = NOW-timedelta(minutes=10)
    db.commit()
    rows = jobs.resume_jobs(db,owner='radar',now=NOW,limit=1,publication_schedule=True)
    assert rows[0]['job_id'] == other.id
