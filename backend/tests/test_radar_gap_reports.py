from datetime import timedelta
from test_radar_job_postgres import pg_engine
from test_radar_jobs import db
from test_radar_bounded_planning import DAY, SIGNAL, seed
from test_daily_radar_validation_read import add_candidate, add_run
from ai_stock_sentinel.daily_radar.readiness_router import compare_validation_gaps
from ai_stock_sentinel.daily_radar.schemas import ValidationGapBaseline
from ai_stock_sentinel.radar_gap_contract import COMPARISON_VERSION, digest, validation_gap_key


def test_known_validation_gaps_are_unique_reviewed_windows():
    import json
    import re
    from pathlib import Path
    from ai_stock_sentinel.radar_gap_contract import GAP_FIELDS

    path = Path(__file__).resolve().parents[2] / ".github/data/daily-radar-known-validation-gaps.json"
    baseline = json.loads(path.read_text())
    assert baseline["version"] == "radar-known-validation-gaps-v1"
    assert baseline["as_of_date"] == "2026-12-16"
    gaps = baseline["gaps"]
    keys = [validation_gap_key(gap) for gap in gaps]
    assert keys == sorted(keys)
    # Different candidates can share an outcome revision. Actions hashes the entire window identity.
    hashes = [digest(key) for key in keys]
    assert len(gaps) == len(set(hashes)) == 2411
    ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=baseline["as_of_date"], hashes=hashes)
    for gap in gaps:
        assert gap.keys() == {*GAP_FIELDS, "next_action"}
        assert gap["expected_target_date"] <= baseline["as_of_date"]
        assert all(re.fullmatch("[0-9a-f]{64}", gap[field])
                   for field in ("candidate_revision", "calendar_revision", "gap_revision"))
    anchor = "signal_price_anchor_mismatch"
    missing = "tpex_cmode_historical_snapshot_unavailable"
    reviewed = {
        3895: (60, "2026-12-07", anchor), 6423: (40, "2026-11-30", "official_corporate_action_in_window"),
        7166: (40, "2026-12-03", anchor), 7198: (40, "2026-12-03", missing),
        7261: (40, "2026-12-03", anchor), 7570: (40, "2026-12-04", anchor),
        7575: (40, "2026-12-04", missing), 12612: (20, "2026-11-30", missing),
    }
    added = [gap for gap in gaps if gap["candidate_id"] in reviewed]
    assert len(added) == len(reviewed)
    assert {gap["candidate_id"]: (gap["window_days"], gap["expected_target_date"], gap["reason"])
            for gap in added} == reviewed
    assert all((gap["return_basis"], gap["validation_version"], gap["state"], gap["next_action"]) ==
               ("signal_close", "daily-radar-forward-validation-v2", "retryable", "needs_review") for gap in added)


def test_partial_report_survives_retry_and_matches_reference(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    seed(db, 7)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    expected = compare_validation_gaps(DAY, baseline, db)
    db.rollback()
    report = gap_reports.register(db, DAY, baseline)
    first = gap_reports.advance(db, report['id'], expected_step=0, page_size=2)
    assert first['state'] == 'pending'
    assert gap_reports.advance(db, report['id'], expected_step=0, page_size=2) == first
    current = first
    while current['state'] != 'complete':
        current = gap_reports.advance(db, report['id'], expected_step=current['step'], page_size=2)
        assert current['step'] < 20
    assert current['report'] == expected
    other = add_run(db, SIGNAL + timedelta(days=1), count=1)
    add_candidate(db, other, '2330.TW')
    db.commit()
    refreshed = gap_reports.register(db, DAY, baseline)
    assert refreshed['state'] == 'pending'
    assert refreshed['id'] == report['id']


def test_postgres_gap_report_matches_full_scale(pg_engine):
    import json
    import os
    from statistics import quantiles
    from time import monotonic
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.db.models import Base, DailyRadarPreparedRun
    from ai_stock_sentinel.daily_radar import gap_reports
    from radar_calendar_support import calendar
    from test_radar_scale_workflow import seed_history, DAY as scale_day

    n = int(os.getenv('RADAR_SCALE_CANDIDATES', '230'))
    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as db:
        seed_history(db, n, min(n, 1088))
        db.add(DailyRadarPreparedRun(run_date=scale_day, market='TW', selected_symbols=[], universe=[],
            symbol_count=0, step_statuses={'validation-calendar': calendar(scale_day-timedelta(days=364), scale_day).payload()}))
        db.commit()
        baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=scale_day, hashes=[])
        expected = compare_validation_gaps(scale_day, baseline, db)
        db.rollback()
        times = []
        start = monotonic()
        header = gap_reports.register_intent(db, scale_day, baseline, True)
        ref = gap_reports.receipt(header)
        db.commit()
        times.append(monotonic()-start)
        while ref['state'] != 'complete':
            start = monotonic()
            ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
            times.append(monotonic()-start)
            assert len(times) <= n + 3
        assert ref['report'] == expected
        p95 = quantiles(times, n=100, method='inclusive')[94]
        print('GAP_SCALE', json.dumps(dict(candidates=n, windows=n*10, requests=len(times),
              register=times[0], seal=times[-1], p95=p95, maximum=max(times))), flush=True)
        assert p95 < 30 and max(times) < 90



def test_only_changed_page_is_replaced_and_future_result_does_not_settle(db, monkeypatch):
    from sqlalchemy import select, update
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import RadarGapReportPage, DailyRadarForwardValidationResult as Result
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    _, candidates = seed(db, 6, done=True)
    cid = candidates[0].id
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    for _ in range(3):
        ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    db.execute(update(Result).where(Result.candidate_id == cid).values(evaluation_as_of_date=DAY + timedelta(days=1)))
    db.commit()
    ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    assert ref['state'] == 'pending' and ref['last_change']['sources'] == ['outcomes']
    assert len(db.scalars(select(RadarGapReportPage).where(RadarGapReportPage.summary.is_(None))).all()) == 1
    db.rollback()
    for _ in range(2):
        ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    assert ref['state'] == 'complete'
    assert ref['report'] == compare_validation_gaps(DAY, baseline, db)
    db.rollback()
    assert [r['id'] for r in gap_reports.pending(db)] == [ref['id']]
    db.rollback()
    gap_reports.acknowledge(db, ref['id'], ref['step']-1)
    assert gap_reports.pending(db)
    db.rollback()
    gap_reports.acknowledge(db, ref['id'], ref['step'])
    assert not gap_reports.pending(db)


def test_concurrent_page_replay_commits_once_and_migration_round_trips(pg_engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy import inspect
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import Base, RadarGapReport, RadarGapReportPage
    from test_radar_job_postgres import _migration
    tables = [t for t in Base.metadata.sorted_tables if t not in (RadarGapReport.__table__, RadarGapReportPage.__table__)]
    Base.metadata.create_all(pg_engine, tables=tables)
    revision = 'f07b8c9d0e1f_add_radar_gap_reports.py'
    with pg_engine.begin() as conn:
        _migration(conn, revision)
    with Session(pg_engine) as db:
        seed(db, 4)
        baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
        ref = gap_reports.register(db, DAY, baseline)
    gate = Barrier(2)
    def claim():
        with Session(pg_engine) as db:
            gate.wait(10)
            return gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(claim) for _ in range(2)]
        results = [f.result(timeout=30) for f in futures]
    assert results[0] == results[1] and results[0]['step'] == 1
    with pg_engine.begin() as conn:
        _migration(conn, revision, 'downgrade')
        assert 'radar_gap_reports' not in inspect(conn).get_table_names()
        assert 'daily_radar_runs' in inspect(conn).get_table_names()


import pytest


def _summarized_pages(db):
    from sqlalchemy import select
    from ai_stock_sentinel.db.models import RadarGapReportPage as Page
    numbers = db.scalars(select(Page.page_number).where(Page.summary.is_not(None)).order_by(Page.page_number)).all()
    db.rollback()
    return numbers


def test_batch_seals_at_page_limit_and_replays_only_once(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    seed(db, 9)
    db.autoflush = False  # Match the API session during the final consistency check.
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    expected = compare_validation_gaps(DAY, baseline, db)
    db.rollback()
    key = gap_reports.register(db, DAY, baseline)['id']
    first = gap_reports.advance(db, key, expected_step=0)
    assert first['step'] == 1 and first['state'] == 'pending' and _summarized_pages(db) == [0]
    second = gap_reports.advance(db, key, expected_step=1, max_pages=2)
    assert second['step'] == 2 and second['state'] == 'pending'
    assert gap_reports.advance(db, key, expected_step=1, max_pages=2) == second
    assert _summarized_pages(db) == [0, 1, 2]
    sealed = gap_reports.advance(db, key, expected_step=2, max_pages=2)
    assert sealed['step'] == 3 and sealed['state'] == 'complete' and sealed['report'] == expected
    assert gap_reports.advance(db, key, expected_step=2, max_pages=2) == sealed
    assert not gap_reports.acknowledge(db, key, 2)['acknowledged']
    assert gap_reports.acknowledge(db, key, 3)['acknowledged']


@pytest.mark.parametrize('with_calendar', [True, False])
def test_batch_reuses_sources_and_matches_single_pages(workflow_db, monkeypatch, with_calendar):
    from unittest.mock import Mock
    from sqlalchemy import select
    from ai_stock_sentinel.daily_radar import forward_validation, gap_report_sources, gap_reports, readiness
    from ai_stock_sentinel.db.models import RadarGapReportPage as Page
    from radar_calendar_support import calendar
    from test_radar_calendar_evidence import prepared_run

    db = workflow_db
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 1)
    for i in range(10):
        run = add_run(db, SIGNAL + timedelta(days=i + 2 * (i // 5)), count=2)
        add_candidate(db, run, '2317.TW')
        row = add_candidate(db, run, '2330.TW', status='shadow' if i % 2 else 'selected')
        if i % 2:
            row.shadow_cohort = 'comparable'
    # Keep the final source audit in a separate request from the measured batch.
    add_candidate(db, add_run(db, SIGNAL + timedelta(days=14)), '2454.TW')
    if with_calendar:
        db.add(prepared_run(DAY, {'validation-calendar': calendar(SIGNAL, DAY).payload()}))
    db.commit()
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    expected = compare_validation_gaps(DAY, baseline, db)
    db.rollback()

    def pages(key):
        rows = db.execute(select(Page.signal_date, Page.page_number, Page.candidate_ids, Page.revision, Page.summary)
                          .where(Page.report_id == key).order_by(Page.signal_date, Page.page_number)).all()
        db.rollback()
        return rows

    # Distinct registrations share the same empty baseline and underlying candidates.
    single = gap_reports.register(db, DAY, baseline, applicable=False)
    for _ in range(len(pages(single['id'])) + 1):
        single = gap_reports.advance(db, single['id'], expected_step=single['step'])
    assert single['report'] == expected
    reference = pages(single['id'])
    key = gap_reports.register(db, DAY, baseline)['id']
    load_calendar = Mock(wraps=gap_report_sources.load_calendar)
    load_origins = Mock(wraps=gap_report_sources.load_observation_origins)
    candidates = []
    read_candidates = readiness.forward_validation_candidates_from_runs

    def capture_candidates(*args, **kwargs):
        rows = read_candidates(*args, **kwargs)
        candidates.extend(rows)
        return rows

    with monkeypatch.context() as patch:
        for module in (gap_report_sources, gap_reports, readiness):
            patch.setattr(module, 'load_calendar', load_calendar)
        for module in (gap_report_sources, forward_validation):
            patch.setattr(module, 'load_observation_origins', load_origins)
        patch.setattr(readiness, 'forward_validation_candidates_from_runs', capture_candidates)
        batch = gap_reports.advance(db, key, expected_step=0, max_pages=20)
    assert batch['state'] == 'pending'
    load_calendar.assert_called_once_with(db, start_date=SIGNAL, as_of_date=DAY)
    load_origins.assert_called_once()
    assert load_origins.call_args.kwargs == {'market': 'TW', 'through_date': DAY}
    assert len(candidates) == 20
    assert [c['daily_selected_pool_count'] for c in candidates] == [2, 2, 1, 1] * 5
    shadows = [c for c in candidates if c['selection_status'] == 'shadow']
    assert len(shadows) == 5 and all(c['observation_origin'] is None for c in shadows)
    assert all(c['observation_origin']['first_seen_date'] == str(SIGNAL)
               for c in candidates if c['selection_status'] == 'selected')
    assert pages(key)[:20] == reference[:20]
    sealed = gap_reports.advance(db, key, expected_step=batch['step'], max_pages=20)
    assert sealed['report'] == single['report']
    assert pages(key) == reference


@pytest.mark.parametrize('seconds', [None, 0.25])
@pytest.mark.parametrize('slow_stage', ['calendar', 'count'])
def test_batch_time_limit_stops_before_next_page_or_seal(db, monkeypatch, seconds, slow_stage):
    from ai_stock_sentinel.daily_radar import gap_report_sources, gap_reports
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    seed(db, 4)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    key = gap_reports.register(db, DAY, baseline)['id']
    now = [0.0]
    module, name = ((gap_report_sources, 'load_calendar') if slow_stage == 'calendar'
                    else (gap_reports, '_count_inventory'))
    original = getattr(module, name)

    def slow_page(*args, **kwargs):
        result = original(*args, **kwargs)
        now[0] += 8.0 if seconds is None else seconds
        return result

    monkeypatch.setattr(gap_reports, 'monotonic', lambda: now[0])
    monkeypatch.setattr(module, name, slow_page)
    for step in range(2):
        ref = gap_reports.advance(db, key, expected_step=step, max_pages=20, max_seconds=seconds)
        assert ref['state'] == 'pending' and ref['step'] == step + 1
        assert _summarized_pages(db) == list(range(step + 1))
    sealed = gap_reports.advance(db, key, expected_step=2, max_pages=20)
    assert sealed['report'] == compare_validation_gaps(DAY, baseline, db)


def test_batch_stops_on_membership_rebuild(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    seed(db, 6)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    key = gap_reports.register(db, DAY, baseline)['id']
    replacing = add_run(db, SIGNAL, count=1)
    add_candidate(db, replacing, '2317.TW')
    db.commit()
    rebuilt = gap_reports.advance(db, key, expected_step=0, max_pages=20)
    assert rebuilt['state'] == 'pending' and rebuilt['step'] == 1 and not _summarized_pages(db)
    sealed = gap_reports.advance(db, key, expected_step=1, max_pages=20)
    assert sealed['report'] == compare_validation_gaps(DAY, baseline, db)


@pytest.fixture(params=['sqlite', 'postgres'])
def workflow_db(request):
    if request.param == 'sqlite':
        yield request.getfixturevalue('db')
    else:
        from sqlalchemy.orm import Session
        from ai_stock_sentinel.db.models import Base
        engine = request.getfixturevalue('pg_engine')
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session


def _workflow_client(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import jobs_router, readiness_router
    from ai_stock_sentinel.db.session import get_db
    monkeypatch.setenv('DAILY_RADAR_INTERNAL_TOKEN', 'fixture')
    monkeypatch.setenv('DAILY_RADAR_DURABLE_EXECUTION_ENABLED', 'true')
    monkeypatch.setenv('DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED', 'true')
    monkeypatch.delenv('RADAR_GAP_REPORT_PAGES', raising=False)
    app = FastAPI()
    app.include_router(jobs_router.router)
    app.include_router(readiness_router.router)
    def connection():
        with Session(db.get_bind(), autoflush=False) as reader:
            yield reader
    app.dependency_overrides[get_db] = connection
    return TestClient(app, headers={'Authorization': 'Bearer fixture'})


def _resume_at_work_limit(client, output_dir):
    from run_daily_radar_jobs import run

    advances = {}

    def read(url, token, **kwargs):
        return client.get(url).raise_for_status().json()

    def write(url, token, payload, **kwargs):
        if '/jobs/' in url and '/advance' in url:
            # Leave work outstanding on the last request, using the real job_status.
            return read(url.split('/advance')[0], token)
        response = client.post(url, json=payload).raise_for_status().json()
        if '/gap-reports/' in url and '/advance?' in url:
            assert 'defer_if_runnable=true' in url
            advances[response['id']] = response
        return response

    result = run(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                 max_work=1, output_dir=output_dir, read=read, write=write)
    assert not result['errors'] and result['stop_reason'] == 'work_limit'
    assert result['jobs'][0]['runnable_now'] is True
    return result, advances


@pytest.mark.parametrize('candidate_count', [0, 1])
def test_resume_seals_report_with_only_closing_audit_left(workflow_db, monkeypatch, tmp_path, candidate_count):
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.daily_radar.work_queue import utcnow
    from ai_stock_sentinel.db.models import RadarJob

    db = workflow_db
    seed(db, candidate_count)
    db.add(RadarJob(job_key='audit', run_date=DAY, market='TW', lanes=['signal_close'],
                    next_attempt_at=utcnow(), scope={'scheduler_owner': 'validation',
                                                    'closing_audit': {'processed_candidates': 0}}))
    db.commit()
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    key = gap_reports.register(db, DAY, baseline)['id']
    with _workflow_client(db, monkeypatch) as client:
        result, advances = _resume_at_work_limit(client, tmp_path)
    assert result['jobs'][0]['closing_audit'] == {'processed_candidates': 0}
    assert advances.keys() == {key} and advances[key]['state'] == 'complete'
    assert (tmp_path / f'readiness-{key}.json').is_file()
    alerts = result['gap_reports'][key]['alerts']
    if candidate_count:
        assert alerts['signal_close']['new'] > 0 and result['status'] == 'failed'
    else:
        assert all(alert['new'] == 0 for alert in alerts.values())
        assert result['status'] == 'recorded_or_advanced'


def test_resume_rotates_ten_deferred_window_reports_to_deliver_eleventh(workflow_db, monkeypatch, tmp_path):
    from ai_stock_sentinel.daily_radar import gap_reports, jobs
    from ai_stock_sentinel.daily_radar.work_queue import ensure_work, utcnow
    from ai_stock_sentinel.db.models import RadarJob

    db = workflow_db
    seed(db, 0)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY - timedelta(days=10), hashes=[])
    due = utcnow() - timedelta(days=1)
    blocked = set()
    for offset in range(1, 11):
        day = DAY - timedelta(days=offset)
        key = gap_reports.register(db, day, baseline)['id']
        blocked.add(key)
        job = RadarJob(job_key=f'window-{offset}', run_date=day, market='TW', lanes=['signal_close'],
                       next_attempt_at=due, scope={'scheduler_owner': 'validation'})
        db.add(job)
        db.flush()
        window = ensure_work(db, identity={'offset': offset}, stage='window', lane='signal_close',
                             run_date=day, scope={}, input_revision='a' * 64, retry_at=due)
        jobs.member(db, job, window)
        db.commit()
    ready = gap_reports.register(db, DAY, baseline)['id']
    with _workflow_client(db, monkeypatch) as client:
        first, advances = _resume_at_work_limit(client, tmp_path / 'first')
        assert first['status'] == 'recorded_or_advanced'
        assert advances.keys() == blocked and all(ref['deferred'] for ref in advances.values())
        assert all(saved['deferred'] and 'alerts' not in saved for saved in first['gap_reports'].values())
        assert not list((tmp_path / 'first').glob('readiness-*.json'))
        pending = gap_reports.pending(db, limit=11)
        assert pending[0]['id'] == ready and {ref['id'] for ref in pending[1:]} == blocked
        second, _ = _resume_at_work_limit(client, tmp_path / 'second')
        assert second['status'] == 'recorded_or_advanced'
        assert second['gap_reports'][ready]['state'] == 'complete'
        assert (tmp_path / 'second' / f'readiness-{ready}.json').is_file()


def test_resume_defers_report_outside_twenty_due_jobs_until_window_settles(workflow_db, monkeypatch, tmp_path):
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import RadarJob
    from run_daily_radar_jobs import run
    from test_daily_radar_validation_read import add_result
    from test_radar_window_replanning import DAY as day, NOW, active, setup

    db = workflow_db
    candidate, job = setup(db)
    window, = active(db, job)
    job.next_attempt_at = NOW
    for i in range(1, 21):
        db.add(RadarJob(job_key=f'earlier-{i}', run_date=day - timedelta(days=i), market='TW',
                        lanes=['signal_close'], state='pending', next_attempt_at=NOW - timedelta(minutes=1),
                        scope={'scheduler_owner': 'validation', 'window_planning': {'state': 'planning'}}))
    research = add_result(db, candidate, version=gap_reports.RESEARCH_VALIDATION_VERSION, diagnostic=False)
    research.outcome = research.outcome | {'return_basis': 'next_open', 'price_basis': 'unadjusted_price'}
    db.commit()
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=day, hashes=[])
    ref = gap_reports.register(db, day, baseline)
    with _workflow_client(db, monkeypatch) as client:
        def read(url, token, **kwargs):
            return client.get(url).raise_for_status().json() | {'parallel_window_advance': False}
        def write(url, token, payload, **kwargs):
            if '/jobs/' in url and '/advance' in url:
                return {'requested_run_date': first_day, 'effective_run_date': first_day}
            return client.post(url, json=payload).raise_for_status().json()
        first_day = str(day - timedelta(days=20))
        options = dict(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                       read=read, write=write, max_work=1)
        first = run(**options, output_dir=tmp_path / 'first')
        assert len(first['job_refs']) == 20 and str(day) not in {j['run_date'] for j in first['job_refs']}
        assert first['status'] == 'recorded_or_advanced' and not first['errors']
        saved = first['gap_reports'][ref['id']]
        assert saved['deferred'] and saved['step'] == 0 and 'alerts' not in saved
        assert not list((tmp_path / 'first').glob('readiness-*.json'))
        assert gap_reports.pending(db) == [ref] and not _summarized_pages(db)
        window.state, job.state, job.next_attempt_at = 'ready', 'ready', None
        add_result(db, candidate)
        db.commit()
        second = run(**options, output_dir=tmp_path / 'second')
        saved = second['gap_reports'][ref['id']]
        assert second['status'] == 'recorded_or_advanced' and saved['state'] == 'complete'
        assert saved['alerts']['signal_close']['new'] == 0
        assert (tmp_path / 'second' / f"readiness-{ref['id']}.json").is_file()


def test_resume_rechecks_cooldown_lease_and_planning_without_deferring_background_audits(db):
    from ai_stock_sentinel.daily_radar import jobs
    from test_radar_window_replanning import DAY as day, NOW, active, setup

    _, job = setup(db, owner='validation')
    work, = active(db, job)
    later = NOW + timedelta(minutes=1)
    job.scope = {'scheduler_owner': 'validation', 'closing_audit': {'processed_candidates': 2},
                 'window_result_audit': {'state': 'planning'}, 'inherit_cursor': None}
    work.state, work.retry_at = 'waiting_provider', later
    db.flush()
    assert not jobs.has_pending_validation_calendar(db, day)
    assert not jobs.has_runnable_validation_work(db, day, NOW)
    assert jobs.has_runnable_validation_work(db, day, later)
    work.not_before = later + timedelta(seconds=1)
    db.flush()
    assert not jobs.has_runnable_validation_work(db, day, later)
    work.not_before = NOW
    work.state, work.lease_token, work.lease_expires_at = 'running', 'lease', later
    db.flush()
    assert not jobs.has_runnable_validation_work(db, day, NOW)
    assert jobs.has_runnable_validation_work(db, day, later)
    work.state, work.lease_token, work.lease_expires_at = 'ready', None, None
    db.flush()
    assert not jobs.has_runnable_validation_work(db, day, later)
    for scope in ({'window_planning': {'state': 'planning'}}, {'inherit_cursor': 0}):
        job.scope = scope
        db.flush()
        assert jobs.has_runnable_validation_work(db, day, NOW)
        assert not jobs.has_runnable_validation_work(db, day - timedelta(days=1), NOW)


def _calendar_job(db, day, state='waiting_provider'):
    from sqlalchemy import select
    from ai_stock_sentinel.daily_radar import jobs
    from ai_stock_sentinel.daily_radar.work_queue import utcnow
    from ai_stock_sentinel.db.models import RadarWorkItem

    job = jobs.create_job(db, run_date=day, lanes=['signal_close', 'next_open'], owner='validation')
    work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'calendar', RadarWorkItem.run_date == day))
    work.state = state
    work.retry_at = utcnow() + timedelta(hours=1) if state in ('pending', 'waiting_provider') else None
    if state == 'running':
        work.lease_token, work.lease_expires_at = 'lease', utcnow() + timedelta(hours=1)
    if state == 'needs_review':
        work.reason = 'calendar_evidence_conflict'
    db.commit()
    return job, work


@pytest.mark.parametrize('state', ['pending', 'waiting_provider', 'running'])
def test_resume_defers_only_matching_pending_step_while_calendar_is_unavailable(db, state):
    from ai_stock_sentinel.daily_radar import gap_reports, jobs
    from ai_stock_sentinel.daily_radar.work_queue import utcnow

    _calendar_job(db, DAY, state)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    assert not jobs.has_runnable_validation_work(db, DAY, utcnow())
    assert gap_reports.advance(db, ref['id'], expected_step=ref['step'], defer_if_runnable=True) == (
        ref | {'deferred': True})
    assert gap_reports.advance(db, ref['id'], expected_step=ref['step'] + 1, defer_if_runnable=True) == ref
    assert jobs.has_pending_validation_calendar(db, DAY)
    assert not jobs.has_pending_validation_calendar(db, DAY - timedelta(days=1))


@pytest.mark.parametrize('excluded', ['inactive', 'optional', 'split', 'ready', 'closed', 'publication'])
def test_only_open_validation_jobs_with_required_calendar_work_can_defer(db, excluded):
    from ai_stock_sentinel.daily_radar import jobs
    from ai_stock_sentinel.db.models import RadarJobWork

    job, work = _calendar_job(db, DAY)
    link = db.get(RadarJobWork, (job.id, work.id))
    if excluded == 'inactive':
        link.active = False
    elif excluded == 'optional':
        link.required = False
    elif excluded == 'split':
        job.scope = {**job.scope, 'successors': {'validation': 2}}
    elif excluded == 'publication':
        job.scope, job.lanes = {'scheduler_owner': 'radar'}, ['publication']
    else:
        job.state = excluded
    db.flush()
    assert not jobs.has_pending_validation_calendar(db, DAY)


@pytest.mark.parametrize('state', ['needs_review', 'failed_internal', 'orphan'])
def test_resume_keeps_non_retryable_missing_calendar_errors_visible(db, state):
    from ai_stock_sentinel.daily_radar import gap_reports, jobs
    from run_daily_radar_jobs import comparison_alert

    if state != 'orphan':
        _calendar_job(db, DAY, state)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    assert not jobs.has_pending_validation_calendar(db, DAY)
    sealed = gap_reports.advance(db, ref['id'], expected_step=ref['step'], defer_if_runnable=True)
    assert sealed['state'] == 'complete' and 'deferred' not in sealed
    assert gap_reports.resume_reports(db) == [sealed]
    assert gap_reports.advance(db, ref['id'], expected_step=sealed['step'], defer_if_runnable=True) == sealed
    with pytest.raises(ValueError, match='incomplete_validation_gap_comparison'):
        comparison_alert(sealed['report']['validation']['signal_close'], True)


def test_resume_scans_past_waiting_calendar_reports_and_keeps_delivery_snapshots(workflow_db):
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import RadarGapReport

    db = workflow_db
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    for offset in range(3):
        day = DAY + timedelta(days=offset)
        _calendar_job(db, day)
        ref = gap_reports.register(db, day, baseline)
        sealed = gap_reports.advance(db, ref['id'], expected_step=0)
        assert 'deferred' not in gap_reports.advance(db, ref['id'], expected_step=sealed['step'],
                                                     defer_if_runnable=True)
    row = db.get(RadarGapReport, ref['id'])
    snapshot = gap_reports.receipt(gap_reports._preserve_delivery(db, row, row.last_change))
    db.commit()
    other = gap_reports.register(db, DAY + timedelta(days=3), baseline)
    assert gap_reports.resume_reports(db, limit=2) == [snapshot, other]
    assert gap_reports.resume_reports(db, limit=1) == [snapshot]


def test_resume_reopens_when_report_day_is_covered_before_full_planning_range(db):
    from ai_stock_sentinel.daily_radar import gap_reports, jobs
    from radar_calendar_support import calendar
    from test_radar_calendar_evidence import prepared_run

    _calendar_job(db, DAY)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    sealed = gap_reports.advance(db, ref['id'], expected_step=0)
    assert not gap_reports.resume_reports(db)
    db.add(prepared_run(DAY, {'validation-calendar': calendar(DAY, DAY).payload()}))
    db.commit()
    assert jobs.has_pending_validation_calendar(db, DAY)
    assert gap_reports.resume_reports(db, limit=1) == [sealed]
    assert sealed in gap_reports.resume_reports(db)
    reopened = gap_reports.advance(db, ref['id'], expected_step=sealed['step'], defer_if_runnable=True)
    assert reopened['state'] == 'pending' and reopened['step'] > sealed['step'] and 'deferred' not in reopened


@pytest.mark.parametrize('short_calendar', [False, True], ids=['missing', 'short'])
def test_dated_missing_calendar_fails_once_then_resume_delivers_both_versions(
        workflow_db, monkeypatch, tmp_path, short_calendar):
    import json
    from sqlalchemy import select
    from ai_stock_sentinel.daily_radar import gap_reports, jobs
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar
    from ai_stock_sentinel.daily_radar.work_queue import aware, utcnow
    from ai_stock_sentinel.db.models import RadarGapReport, RadarWorkItem
    from radar_calendar_support import calendar
    from radar_gap_driver import acknowledge_uploaded
    from run_daily_radar_jobs import run
    from test_radar_calendar_evidence import prepared_run, provider

    db = workflow_db
    provider(monkeypatch, {})  # TWSE has not published the requested months.
    signal = DAY - timedelta(days=100 if short_calendar else 1)
    # Keep the other report's proof outside the historical candidate's range.
    earlier = signal - timedelta(days=1) if short_calendar else signal
    add_candidate(db, add_run(db, signal))
    db.add(prepared_run(earlier, {'validation-calendar': calendar(earlier - timedelta(days=364), earlier).payload()}))
    if short_calendar:
        short = calendar(DAY - timedelta(days=30), DAY, closed=[DAY])
        db.add(prepared_run(DAY, {'validation-calendar': short.payload()}))
    db.commit()
    known = tmp_path / 'known.json'
    known.write_text(json.dumps({'version': 'radar-known-validation-gaps-v1', 'as_of_date': str(earlier), 'gaps': []}))
    with _workflow_client(db, monkeypatch) as client:
        def read(url, token, **kwargs):
            return client.get(url).raise_for_status().json()

        def write(url, token, payload, **kwargs):
            return client.post(url, json=payload).raise_for_status().json()

        options = dict(endpoint='https://fixture', token='fixture', owner='validation', max_work=1,
                       read=read, write=write)
        dated = tmp_path / 'dated'
        result = run(**options, run_date=str(DAY), require_lanes=('signal_close', 'next_open'),
                     known_validation_gaps=known, output_dir=dated)
        work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'calendar'))
        assert (work.state, work.reason) == ('waiting_provider', 'official_trading_calendar_unavailable')
        assert aware(work.retry_at) > utcnow()
        assert result['status'] == 'failed' and result['readiness_deadline_passed'] is False
        key, = result['gap_reports']
        saved = json.loads((dated / 'jobs.json').read_text())['gap_reports'][key]
        original = json.loads((dated / f'readiness-{key}.json').read_text())
        assert saved['error']['code'] == 'incomplete_validation_gap_comparison'
        assert all(lane['calendar_ready'] is False for lane in original['validation'].values())
        assert original['validation']['signal_close']['unknown_maturity_count'] > 0
        sealed = db.get(RadarGapReport, key)
        assert saved['state'] == sealed.state == 'complete' and saved['step'] == sealed.step > 0
        assert saved['baseline_digest'] == original['baseline_digest']
        assert jobs.has_pending_validation_calendar(db, DAY)
        if short_calendar:
            assert load_calendar(db, start_date=DAY, as_of_date=DAY) == short
            assert load_calendar(db, start_date=signal, as_of_date=DAY) is None
        db.rollback()
        acknowledge_uploaded('https://fixture', 'fixture', dated, write=write)

        baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=earlier, hashes=[])
        other = gap_reports.register(db, earlier, baseline)
        waiting = run(**options, resume=True, output_dir=tmp_path / 'waiting')
        assert waiting['status'] == 'recorded_or_advanced' and waiting['errors'] == []
        assert set(waiting['gap_reports']) == {other['id']}
        assert waiting['gap_reports'][other['id']]['state'] == 'complete'
        assert not (tmp_path / 'waiting' / f'readiness-{key}.json').exists()
        acknowledge_uploaded('https://fixture', 'fixture', tmp_path / 'waiting', write=write)

        again = run(**options, resume=True, output_dir=tmp_path / 'waiting-again')
        assert again['status'] == 'recorded_or_advanced' and again['errors'] == []
        assert again['gap_reports'] == {}

        full = calendar(DAY - timedelta(days=364), DAY, closed=[DAY])
        if short_calendar:
            # Prepared evidence still wins the same-through tie for DAY alone.
            work.state, work.result = 'ready', {'calendar': full.payload()}
            work.retry_at, work.reason = None, None
        else:
            db.add(prepared_run(DAY, {'validation-calendar': full.payload()}))
        db.commit()
        assert not jobs.has_pending_validation_calendar(db, DAY)
        if short_calendar:
            assert load_calendar(db, start_date=DAY, as_of_date=DAY) == short
            assert load_calendar(db, start_date=signal, as_of_date=DAY) == full
        db.rollback()
        recovered = tmp_path / 'recovered'
        resumed = run(**options, resume=True, output_dir=recovered)
        current = resumed['gap_reports'][key]
        assert current['state'] == 'complete' and current['step'] > saved['step']
        assert 'calendar' in current['last_change']['sources']
        assert set(current['alerts']) == {'signal_close', 'next_open'}
        fresh = json.loads((recovered / f'readiness-{key}.json').read_text())
        assert all(lane['calendar_ready'] and lane['unknown_maturity_count'] == 0
                   for lane in fresh['validation'].values())
        snapshot, = set(resumed['gap_reports']) - {key}
        assert resumed['gap_reports'][snapshot]['delivery_snapshot'] is True
        assert [(e['report_id'], e['code']) for e in resumed['errors']] == [
            (snapshot, 'incomplete_validation_gap_comparison')]
        assert json.loads((recovered / f'readiness-{snapshot}.json').read_text()) == original
        acknowledge_uploaded('https://fixture', 'fixture', recovered, write=write)
        assert db.get(RadarGapReport, snapshot).state == 'delivered'
        assert db.get(RadarGapReport, key).state == 'reported'
        db.rollback()
        assert not gap_reports.resume_reports(db)


def test_batch_api_and_driver_keep_dated_deadline_strict(workflow_db, monkeypatch, tmp_path):
    import json
    from ai_stock_sentinel.daily_radar import gap_reports
    from run_daily_radar_jobs import run

    seed(workflow_db, 6)
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    day = str(DAY)
    baseline = tmp_path / 'known.json'
    baseline.write_text(json.dumps({'version': 'radar-known-validation-gaps-v1', 'as_of_date': day, 'gaps': []}))
    now, advances = [0], []
    with _workflow_client(workflow_db, monkeypatch) as client:
        def read(url, token, **kwargs):
            return client.get(url).raise_for_status().json()
        def write(url, token, payload, **kwargs):
            if '/jobs/' in url:
                now[0] += 20
                return {'requested_run_date': day, 'effective_run_date': day, 'runnable_now': True}
            if '/advance?' in url:
                advances.append(url)
            return client.post(url, json=payload).raise_for_status().json()
        options = dict(endpoint='https://fixture', token='fixture', owner='validation', run_date=day,
                       read=read, write=write, clock=lambda: now[0], max_work=1,
                       require_lanes=('signal_close', 'next_open'), known_validation_gaps=baseline)
        assert client.get('/internal/daily-radar/capabilities').json()['gap_report_batch_advance'] is True
        short = run(**options, max_seconds=60, output_dir=tmp_path / 'short')
        assert short['status'] == 'failed' and short['errors'][-1]['code'] == 'gap_report_pending'
        key, = short['gap_reports']
        path = f'/internal/daily-radar/gap-reports/{key}/advance?step=0'
        for invalid in (0, 51):
            assert client.post(f'{path}&max_pages={invalid}').status_code == 422
        deferred = client.post(path + '&defer_if_runnable=true').raise_for_status().json()
        assert deferred['deferred'] and deferred['state'] == 'pending' and deferred['step'] == 0
        full = run(**options, max_seconds=300, output_dir=tmp_path / 'full')
        assert advances == ['https://fixture' + path + '&max_pages=20']
        assert full['status'] == 'failed' and full['readiness_deadline_passed'] is False
        assert full['errors'] == [] and full['validation_alerts']['signal_close']['new'] > 0
        assert full['gap_reports'][key]['state'] == 'complete'


def test_workflow_deadline_persists_and_next_resume_publishes_report(workflow_db, monkeypatch, tmp_path):
    db = workflow_db
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import gap_reports, readiness_router, jobs_router
    from ai_stock_sentinel.db.session import get_db
    from run_daily_radar_jobs import run

    seed(db, 6)
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    monkeypatch.setenv('DAILY_RADAR_INTERNAL_TOKEN', 'fixture')
    app = FastAPI()
    app.include_router(readiness_router.router)
    app.include_router(jobs_router.router)
    monkeypatch.setattr(jobs_router, 'require_enabled', lambda db: None)
    def connection():
        with Session(db.get_bind()) as reader:
            yield reader
    app.dependency_overrides[get_db] = connection
    day = str(DAY)
    baseline = tmp_path / 'known.json'
    baseline.write_text(json.dumps({'version':'radar-known-validation-gaps-v1','as_of_date':day,'gaps':[]}))
    now = [0.0]
    interrupt_registration = [True]
    with TestClient(app) as client:
        def http(method, url, **kwargs):
            path = url.removeprefix('https://fixture')
            response = client.request(method, path, headers={'Authorization':'Bearer fixture'}, **kwargs)
            response.raise_for_status()
            return response.json()
        def read(url, token, **kwargs):
            if url.endswith('/capabilities'):
                return {'enabled':True, 'version':'radar-durable-v1', 'scoped_resume':True, 'gap_report_delivery_v1':True}
            return http('GET', url)
        def write(url, token, payload, **kwargs):
            if '/jobs/resume?' in url:
                return {'jobs':[]}
            if '/jobs/' in url:
                return {'job_id':1, 'requested_run_date':day, 'effective_run_date':day}
            if url.endswith('/jobs?owner=validation'):
                receipt = http('POST', url, json=payload)
                assert receipt['gap_report']['id']
                if interrupt_registration[0]:
                    interrupt_registration[0] = False
                    raise TimeoutError('simulated lost registration response')
                return receipt
            if '/advance?' in url:
                now[0] += 55
            return http('POST', url, json=payload)
        options = dict(endpoint='https://fixture', token='fixture', owner='validation',
                       read=read, write=write, clock=lambda: now[0])
        import pytest
        from sqlalchemy import select
        from ai_stock_sentinel.db.models import RadarJob
        with pytest.raises(TimeoutError):
            run(**options, run_date=day, require_lanes=('signal_close','next_open'),
                known_validation_gaps=baseline, output_dir=tmp_path/'interrupted')
        with Session(db.get_bind()) as reader:
            assert reader.scalar(select(RadarJob).where(RadarJob.run_date == DAY)) is not None
            committed = gap_reports.pending(reader)
            assert len(committed) == 1 and committed[0]['step'] == 0
        first_resume = run(**options, resume=True, max_seconds=60, output_dir=tmp_path/'first-resume')
        assert next(iter(first_resume['gap_reports'].values()))['step'] == 1
        deadline = run(**options, run_date=day, max_seconds=105, require_lanes=('signal_close','next_open'),
                       known_validation_gaps=baseline, output_dir=tmp_path/'dated')
        assert deadline['status'] == 'failed' and deadline['errors'][-1]['code'] == 'gap_report_pending'
        saved = next(iter(deadline['gap_reports'].values()))
        assert saved['state'] == 'pending' and saved['step'] > 0
        resumed = run(**options, resume=True, max_seconds=500, output_dir=tmp_path/'resume')
        complete = next(iter(resumed['gap_reports'].values()))
        assert complete['step'] > saved['step'] and complete['state'] == 'complete'
        assert complete['alerts']['signal_close']['new'] > 0
        assert resumed['status'] == 'failed'  # a completed report surfaced genuine new gaps
        assert list((tmp_path/'resume').glob('readiness-*.json'))
        from radar_gap_driver import acknowledge_uploaded
        # A lost runner after local output but before artifact upload must redeliver.
        repeated = run(**options, resume=True, output_dir=tmp_path/'later')
        assert repeated['status'] == 'failed' and repeated['gap_reports']
        acknowledge_uploaded('https://fixture', 'fixture', tmp_path/'later', write=write)
        assert not run(**options, resume=True, output_dir=tmp_path/'acked')['gap_reports']


def test_paged_known_gaps_and_sample_order_survive_canonical_replacement(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.radar_gap_contract import digest, validation_gap_key
    monkeypatch.setattr(gap_reports, 'PAGE_SIZE', 2)
    seed(db, 5)
    empty = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    previous = compare_validation_gaps(DAY, empty, db)
    known = [digest(validation_gap_key(v['gaps'][0])) for v in previous['validation'].values()]
    db.rollback()
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=known)
    ref = gap_reports.register(db, DAY, baseline)
    ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    replacing = add_run(db, SIGNAL, count=1)
    add_candidate(db, replacing, '2317.TW')
    db.commit()
    ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    # Revert the temporary canonical selection after a page was observed.
    replacing.status = 'failed'
    db.commit()
    for _ in range(12):
        ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
        if ref['state'] == 'complete':
            break
    assert ref['state'] == 'complete'
    assert ref['report'] == compare_validation_gaps(DAY, baseline, db)
    for lane in ref['report']['validation'].values():
        assert lane['comparison']['known'] == 1 and len(lane['gaps']) == 5


def test_resume_rechecks_unacknowledged_report_after_other_work_settles(db):
    from ai_stock_sentinel.daily_radar import gap_reports
    seed(db, 3)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    while ref['state'] == 'pending':
        ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    # A resume can discover this sealed receipt before its window worker mutates inputs.
    notified = gap_reports.pending(db)[0]
    newer = add_run(db, SIGNAL + timedelta(days=1), count=1)
    add_candidate(db, newer, '2317.TW')
    db.commit()
    refreshed = gap_reports.advance(db, notified['id'], expected_step=notified['step'])
    assert refreshed['state'] == 'pending' and refreshed['step'] > notified['step']
    while refreshed['state'] == 'pending':
        refreshed = gap_reports.advance(db, refreshed['id'], expected_step=refreshed['step'])
    assert refreshed['report'] == compare_validation_gaps(DAY, baseline, db)


def test_policy_upgrade_restarts_only_incompatible_report(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    seed(db, 3)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    old = gap_reports.register(db, DAY, baseline)
    gap_reports.advance(db, old['id'], expected_step=0)
    monkeypatch.setattr(gap_reports, 'REPORT_POLICY_VERSION', gap_reports.REPORT_POLICY_VERSION + 1)
    refs = gap_reports.resume_reports(db)
    assert len(refs) == 1 and refs[0]['id'] != old['id']
    new = refs[0]
    while new['state'] == 'pending':
        new = gap_reports.advance(db, new['id'], expected_step=new['step'])
    assert new['report'] == compare_validation_gaps(DAY, baseline, db)
    assert [r['id'] for r in gap_reports.pending(db)] == [new['id']]


def test_report_lock_timeout_preserves_checkpoint(pg_engine):
    import pytest
    from fastapi import HTTPException
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import Base, RadarGapReport
    Base.metadata.create_all(pg_engine)
    with Session(pg_engine) as db, Session(pg_engine) as locker:
        seed(db, 2)
        ref = gap_reports.register(db, DAY, ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[]))
        locker.scalar(select(RadarGapReport).where(RadarGapReport.id == ref['id']).with_for_update())
        locker.connection().exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '5s'")
        with pytest.raises(HTTPException) as error:
            gap_reports.advance(db, ref['id'], expected_step=0)
        assert error.value.status_code == 503
        locker.rollback()
        assert gap_reports.advance(db, ref['id'], expected_step=0)['step'] == 1


def test_report_errors_do_not_hide_following_dates_and_dated_lane_is_respected(tmp_path):
    from radar_gap_driver import run_reports
    from run_daily_radar_jobs import comparison_alert
    def ref(i):
        day = f'2026-11-{i:02}'
        lane = dict(ready=True, calendar_ready=True, unresolved_count=0, comparison={'known':0,'new':0})
        return dict(id=f'{i:064x}', baseline_digest='a'*64, step=1, state='complete',
                    baseline_applicable=True, run_date=day, report=dict(version=COMPARISON_VERSION,
                    market='TW', scope='validation', baseline_digest='a'*64, requested_run_date=day,
                    effective_run_date=day, validation={'signal_close':lane,'next_open':dict(lane)}))
    older, newer = ref(1), ref(2)
    older['report']['validation']['signal_close']['calendar_ready'] = False
    newer['report']['validation']['next_open'].update(ready=False, comparison={'known':0,'new':1},unresolved_count=1)
    errors, saved = [], []
    def call(fn, path, *args, **kwargs):
        return older if older['id'] in path else newer
    args = dict(call=call, write=None, until=100, clock=lambda:0, out=tmp_path, token='token',
                compare=comparison_alert, save=lambda r,a:saved.append((r['id'],a)),
                on_error=lambda r,e:errors.append((r['id'],str(e))))
    found = run_reports(refs=[older,newer], **args)
    assert set(found)=={newer['id']} and errors==[(older['id'],'incomplete_validation_gap_comparison')]
    assert saved[-1][1]['next_open']['new']==1
    run_reports(refs=[newer], lanes=['signal_close'], **args)
    assert saved[-1][1]=={'signal_close':{'known':0,'new':0}}


def test_unacknowledged_snapshot_survives_a_policy_change(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    seed(db, 2)
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    ref = gap_reports.register(db, DAY, baseline)
    while ref['state'] != 'complete':
        ref = gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    assert ref['report']['validation']['signal_close']['comparison']['new'] > 0
    monkeypatch.setattr(gap_reports,'REPORT_POLICY_VERSION',gap_reports.REPORT_POLICY_VERSION + 1)
    refs = gap_reports.resume_reports(db)
    archived = next(r for r in refs if r['state']=='complete')
    assert archived['report'] == ref['report'] and any(r['state']=='pending' for r in refs)
    assert gap_reports.advance(db, archived['id'], expected_step=archived['step'])['report'] == ref['report']
    gap_reports.acknowledge(db, ref['id'], ref['step'])
    assert archived['id'] not in {r['id'] for r in gap_reports.pending(db)}


def test_failed_attempts_rotate_while_unattempted_dates_keep_their_place(db, monkeypatch):
    import pytest
    from ai_stock_sentinel.daily_radar import gap_reports
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    for offset in range(4):
        gap_reports.register(db, DAY+timedelta(days=offset), baseline)
    refs = gap_reports.resume_reports(db)
    def timeout(*args):
        raise TimeoutError
    monkeypatch.setattr(gap_reports, '_advance', timeout)
    for ref in refs[:3]:
        with pytest.raises(TimeoutError):
            gap_reports.advance(db, ref['id'], expected_step=ref['step'])
    assert gap_reports.resume_reports(db)[0]['id'] == refs[3]['id']


def test_live_readers_cannot_replace_a_peer_policy_at_the_same_generation(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import RadarGapReport
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION,as_of_date=DAY,hashes=[])
    old=gap_reports.register(db, DAY, baseline)
    monkeypatch.setattr(gap_reports,'FORWARD_VALIDATION_VERSION','different-release')
    assert not gap_reports.resume_reports(db)
    row=db.get(RadarGapReport,old['id'])
    assert row.state=='pending'
    row.baseline={**row.baseline,'policy':['legacy-forward','legacy-research',[5,10]]}
    db.commit()
    new,=gap_reports.resume_reports(db)
    assert new['id']!=old['id']


def test_dated_job_contention_rolls_back_gap_intent(pg_engine, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar import jobs_router, gap_reports
    from ai_stock_sentinel.daily_radar.jobs import lock_date
    from ai_stock_sentinel.daily_radar.schemas import JobRequest
    from ai_stock_sentinel.db.models import Base, RadarJob, RadarGapReport
    Base.metadata.create_all(pg_engine)
    monkeypatch.setattr(jobs_router,'require_enabled',lambda db: None)
    request = JobRequest(run_date=DAY, lanes=['signal_close','next_open'],
        gap_baseline=ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[]))
    with Session(pg_engine) as locker, Session(pg_engine) as db:
        lock_date(locker, DAY)
        locker.connection().exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '5s'")
        with pytest.raises(HTTPException) as locked:
            jobs_router.register_job(request, db, 'validation')
        assert locked.value.status_code == 503
        locker.rollback()
        assert db.scalar(select(func.count()).select_from(RadarJob)) == 0
        assert db.scalar(select(func.count()).select_from(RadarGapReport)) == 0
        db.rollback()
        result = jobs_router.register_job(request, db, 'validation')
        assert result['effective_run_date'] == str(DAY) and result['gap_report']['state'] == 'pending'
        assert gap_reports.pending(db)[0]['id'] == result['gap_report']['id']


def test_runner_with_older_pagination_contract_can_still_resume(tmp_path):
    from run_daily_radar_jobs import run
    def read(url, token, **kwargs):
        assert url.endswith('/capabilities')
        return dict(version='radar-durable-v1',enabled=True,scoped_resume=True,gap_report_pages=True)
    def write(url, token, payload, **kwargs):
        assert url.endswith('/jobs/resume?owner=validation')
        return {'jobs':[]}
    result=run(endpoint='https://fixture', token='fixture', resume=True, owner='validation',
               read=read, write=write, output_dir=tmp_path)
    assert result['status']=='recorded_or_advanced'


def test_delivered_snapshot_replay_keeps_original_result_and_change_metadata(db):
    from sqlalchemy import update
    from ai_stock_sentinel.daily_radar import gap_reports
    from ai_stock_sentinel.db.models import DailyRadarCandidate, RadarJob
    _, candidates = seed(db, 3)
    cid = candidates[0].id
    db.add(RadarJob(job_key='planning', run_date=DAY, market='TW', lanes=['next_open'],
                    scope={'window_planning': {'state': 'planning'}}))
    db.commit()
    baseline = ValidationGapBaseline(version=COMPARISON_VERSION, as_of_date=DAY, hashes=[])
    sealed = gap_reports.register(db, DAY, baseline)
    def resume(ref):
        return gap_reports.advance(db, ref['id'], expected_step=ref['step'], defer_if_runnable=True)
    assert resume(sealed) == sealed | {'deferred': True}
    while sealed['state'] == 'pending':
        sealed = gap_reports.advance(db, sealed['id'], expected_step=sealed['step'])
    assert resume(sealed) == sealed
    db.execute(update(DailyRadarCandidate).where(DailyRadarCandidate.id == cid).values(observation_score=1))
    db.commit()
    assert gap_reports.advance(db, sealed['id'], expected_step=sealed['step'])['state']=='pending'
    frozen = next(r for r in gap_reports.pending(db) if r.get('delivery_snapshot'))
    db.rollback()
    assert frozen.get('last_change') == sealed.get('last_change')
    assert resume(frozen) == frozen
    assert gap_reports.acknowledge(db, frozen['id'], frozen['step'])['acknowledged']
    replay = gap_reports.advance(db, frozen['id'], expected_step=frozen['step'])
    assert replay == frozen and replay['report'] == sealed['report']
    assert resume(frozen) == frozen
    assert frozen['id'] not in {r['id'] for r in gap_reports.pending(db)}


def test_old_instance_cannot_revive_a_superseded_generation(db, monkeypatch):
    from fastapi import HTTPException
    from ai_stock_sentinel.daily_radar import gap_reports
    baseline=ValidationGapBaseline(version=COMPARISON_VERSION,as_of_date=DAY,hashes=[])
    old = gap_reports.register(db, DAY, baseline)
    with monkeypatch.context() as changed:
        changed.setattr(gap_reports,'REPORT_POLICY_VERSION',gap_reports.REPORT_POLICY_VERSION + 1)
        new,=gap_reports.resume_reports(db)
    with pytest.raises(HTTPException) as stale:
        gap_reports.register(db, DAY, baseline)
    assert stale.value.status_code == 409
    assert [r['id'] for r in gap_reports.pending(db)] == [new['id']] and new['id'] != old['id']


def test_registration_saves_finished_rescan_for_advance(db, monkeypatch):
    from sqlalchemy import update
    from ai_stock_sentinel.daily_radar import jobs, jobs_router, closing_audit
    from ai_stock_sentinel.daily_radar.schemas import JobRequest
    from ai_stock_sentinel.db.models import RadarWorkItem
    monkeypatch.setattr(jobs_router,'require_enabled',lambda db: None)
    monkeypatch.setattr(jobs,'plan_windows',lambda *a,**kw:False)
    jobs.create_job(db,run_date=DAY,lanes=['signal_close','next_open'],owner='validation')
    db.execute(update(RadarWorkItem).where(RadarWorkItem.stage=='calendar').values(state='ready'))
    db.commit()
    def finish_rescan(db, job, scope, **kwargs):
        scope.update(window_plan='fixture', window_planning={'complete':True, 'revision':'fixture'})
        return True
    monkeypatch.setattr(jobs,'plan_windows',finish_rescan)
    def unexpected(*args):
        pytest.fail('registration started a closing audit after committing its intent')
    monkeypatch.setattr(closing_audit,'advance_closing_job',unexpected)
    request = JobRequest(run_date=DAY, lanes=['signal_close','next_open'],
        gap_baseline=ValidationGapBaseline(version=COMPARISON_VERSION,as_of_date=DAY,hashes=[]))
    response = jobs_router.register_job(request,db,'validation')
    assert response['closing_audit'] == {'processed_candidates':0} and response['runnable_now']
