from io import BytesIO
import json
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from run_daily_radar_jobs import run


@pytest.mark.parametrize(('deadline', 'request_limit'), [(10, 1), (1, 10)])
@pytest.mark.parametrize('elapsed', [0.75, 0.875])
def test_transient_http_skips_backoff_when_budget_cannot_fit(deadline, request_limit, elapsed):
    from daily_radar_http import retry_transient_http

    now = 0
    failure = HTTPError('https://example.test', 502, 'temporary', {}, BytesIO())
    def attempt(timeout):
        nonlocal now
        assert timeout == 1
        now += elapsed
        raise failure

    sleep = Mock()
    with pytest.raises(HTTPError) as caught:
        retry_transient_http(attempt, deadline=deadline, request_limit=request_limit,
                             clock=lambda: now, sleep=sleep)
    assert caught.value is failure
    sleep.assert_not_called()
    failure.close()


def test_transient_http_oversleep_preserves_original_status():
    from daily_radar_http import retry_transient_http

    now = 0
    stream = BytesIO()
    failure = HTTPError('https://example.test', 504, 'temporary', {}, stream)
    attempt = Mock(side_effect=failure)
    def oversleep(delay):
        nonlocal now
        assert stream.closed and delay == 0.25
        now = 1

    on_retry = Mock()
    with pytest.raises(HTTPError) as caught:
        retry_transient_http(attempt, deadline=1, request_limit=10, clock=lambda: now, sleep=oversleep,
                             on_retry=on_retry)
    assert caught.value is failure
    attempt.assert_called_once_with(1)
    on_retry.assert_not_called()


def test_transient_http_denied_retry_leaves_error_open_for_caller():
    from daily_radar_http import retry_transient_http

    failure = HTTPError('https://example.test', 502, 'temporary', {}, BytesIO())
    sleep, on_retry = Mock(), Mock()
    with pytest.raises(HTTPError) as caught:
        retry_transient_http(Mock(side_effect=failure), deadline=10, request_limit=10, clock=lambda: 0,
                             can_retry=lambda: False, on_retry=on_retry, sleep=sleep)
    assert caught.value is failure and not failure.closed
    sleep.assert_not_called()
    on_retry.assert_not_called()
    failure.close()


def test_transient_http_exhausted_initial_budget_skips_request():
    from daily_radar_http import retry_transient_http

    attempt = Mock()
    with pytest.raises(TimeoutError, match='radar_driver_budget_exhausted'):
        retry_transient_http(attempt, deadline=5, request_limit=15, clock=lambda: 5)
    attempt.assert_not_called()


def test_sequential_call_retries_transient_http(tmp_path):
    stream = BytesIO()
    read = Mock(side_effect=[
        HTTPError('https://example.test', 502, 'temporary', {}, stream),
        {'enabled': True, 'version': 'radar-durable-v1'}, {'jobs': []},
    ])
    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
                 resume=True, read=read)
    first, retry, pending = read.call_args_list
    assert first.args == retry.args and first.args[0].endswith('/capabilities')
    assert pending.args != retry.args and stream.closed
    assert result['status'] == 'recorded_or_advanced' and result['errors'] == []


def uploaded_report(tmp_path):
    key = 'a' * 64
    report = {'state': 'complete', 'step': 3, 'alerts': {'signal_close': {}, 'next_open': {}}}
    (tmp_path / 'jobs.json').write_text(json.dumps({'status': 'recorded_or_advanced', 'gap_reports': {key: report}}))
    (tmp_path / f'readiness-{key}.json').write_text('{}')
    return key


def _gap_receipt(number, day, *, complete=False):
    from ai_stock_sentinel.radar_gap_contract import COMPARISON_VERSION
    ref = dict(id=f'{number:064x}', run_date=day, baseline_digest='a' * 64, baseline_applicable=True,
               step=1, state='pending')
    if complete:
        lane = dict(ready=False, calendar_ready=True, unresolved_count=1, comparison={'known': 0, 'new': 1})
        ref.update(step=2, state='complete', report=dict(version=COMPARISON_VERSION, market='TW',
            scope='validation', baseline_digest=ref['baseline_digest'], requested_run_date=day,
            effective_run_date=day, validation={'signal_close': lane, 'next_open': lane}))
    return ref


@pytest.mark.parametrize('remaining', ['unvisited', 'interrupted', 'parallel', 'summary_only'])
def test_resume_defers_unfinished_validation_until_idle(tmp_path, remaining):
    from radar_gap_driver import acknowledge_uploaded
    day = '2026-11-16'
    now, requests = [0], []
    pending = _gap_receipt(1, day)
    jobs = [{'job_id': 7, 'run_date': day}]
    if remaining == 'interrupted':
        (tmp_path / 'jobs.json').write_text(json.dumps({
            'status': 'in_progress', 'owner': 'validation', 'advanced_requests': 1,
            'jobs': [dict(job_id=7, run_date=day, state='ready', runnable_now=False)],
        }))
    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True,
                    parallel_window_advance=remaining != 'summary_only')
    def write(url, *args, **kwargs):
        if '/jobs/resume?' in url:
            return {'jobs': jobs}
        if url.endswith('/gap-reports/resume'):
            if remaining == 'unvisited' and jobs:
                now[0] += 55  # Less than 150 seconds left for work, still ample report budget.
            return {'reports': [pending]}
        if '/jobs/7/advance' in url:
            now[0] += 120
            return dict(job_id=7, requested_run_date=day, effective_run_date=day, state='pending',
                        runnable_now=True, advance_slot_busy=remaining == 'summary_only')
        requests.append(url)
        return _gap_receipt(1, day, complete=True)
    options = dict(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                   read=read, write=write, clock=lambda: now[0], max_work=1, max_seconds=300, output_dir=tmp_path)
    first = run(**options)
    if remaining in ('unvisited', 'parallel'):
        assert first['budget_exhausted'] is True
    if remaining == 'interrupted':
        assert first['stop_reason'] == 'work_limit'
    saved = first['gap_reports'][pending['id']]
    assert first['status'] == 'recorded_or_advanced' and first['errors'] == []
    assert saved['state'] == 'pending' and saved['step'] == 1 and saved['deferred'] is True
    acknowledge_uploaded('https://fixture', 'fixture', tmp_path, write=write)
    assert not requests and not list(tmp_path.glob('readiness-*.json'))
    jobs.clear()
    second = run(**options)
    assert len(requests) == 1 and requests[0].endswith('/advance?step=1')
    assert second['status'] == 'failed' and second['errors'] == []
    assert second['gap_reports'][pending['id']]['alerts']['signal_close']['new'] == 1
    assert (tmp_path / f"readiness-{pending['id']}.json").is_file()
    acknowledge_uploaded('https://fixture', 'fixture', tmp_path, write=write)
    assert len(requests) == 2 and requests[-1].endswith('/ack?step=2')


@pytest.mark.parametrize('advanced_before_cooldown', [0, 1])
def test_resume_defer_is_date_specific_and_keeps_sealed_receipts(tmp_path, advanced_before_cooldown):
    day, cooling = '2026-11-16', '2026-11-13'
    pending = _gap_receipt(1, day)
    sealed = _gap_receipt(2, day, complete=True)
    snapshot = _gap_receipt(3, day, complete=True) | {'delivery_snapshot': True}
    other = _gap_receipt(4, cooling)
    reopened = _gap_receipt(5, day, complete=True)
    refs = [pending, sealed, snapshot, other, reopened]
    calls = []
    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True)
    def write(url, *args, **kwargs):
        if '/jobs/resume?' in url:
            return {'jobs': [{'job_id': 7, 'run_date': day}, {'job_id': 8, 'run_date': cooling}]}
        if url.endswith('/gap-reports/resume'):
            return {'reports': refs}
        if '/jobs/' in url:
            active = '/jobs/7/' in url
            date = day if active else cooling
            return dict(requested_run_date=date, effective_run_date=date, runnable_now=active,
                        advanced_count=0 if active else advanced_before_cooldown,
                        state='pending', lanes={} if active else {'next_open': {'states': {'waiting_provider': 1}}})
        ref = next(r for r in refs if r['id'] in url)
        calls.append(ref['id'])
        if ref == reopened:
            # A sealed report can be invalidated by windows that settled after /resume.
            return _gap_receipt(5, day) | {'step': 3}
        return _gap_receipt(4, cooling, complete=True) if ref == other else ref
    result = run(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                 read=read, write=write, max_work=2, output_dir=tmp_path)
    assert calls == [sealed['id'], snapshot['id'], other['id'], reopened['id']]
    assert result['status'] == 'failed' and not result['errors']
    for ref in (pending, reopened):
        assert result['gap_reports'][ref['id']]['deferred'] is True
        assert not (tmp_path / f"readiness-{ref['id']}.json").exists()
    for ref in (sealed, snapshot, other):
        assert result['gap_reports'][ref['id']]['alerts']['next_open']['new'] == 1
        assert (tmp_path / f"readiness-{ref['id']}.json").is_file()


@pytest.mark.parametrize('batch,change,valid', [
    (True, {'deferred': True}, True),
    (False, {'deferred': True}, False),
    (True, {}, False),
    (True, {'deferred': True, 'step': 2}, False),
    (True, {'deferred': True, 'state': 'complete'}, False),
    (True, {'deferred': True, 'baseline_digest': 'b' * 64}, False),
])
def test_resume_accepts_only_negotiated_matching_deferral_after_cooldown(tmp_path, batch, change, valid):
    day = '2026-11-16'
    pending = _gap_receipt(1, day)
    calls = []
    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True,
                    gap_report_batch_advance=batch)
    def write(url, *args, **kwargs):
        if '/jobs/resume?' in url:
            return {'jobs': [{'job_id': 7, 'run_date': day}]}
        if url.endswith('/gap-reports/resume'):
            return {'reports': [pending]}
        if '/jobs/7/advance' in url:
            return dict(requested_run_date=day, effective_run_date=day, state='pending', runnable_now=False)
        calls.append(url)
        return pending | change
    result = run(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                 read=read, write=write, output_dir=tmp_path)
    url, = calls
    assert url.endswith('/advance?step=1' + ('&max_pages=20&defer_if_runnable=true' if batch else ''))
    assert not list(tmp_path.glob('readiness-*.json'))
    if valid:
        saved = result['gap_reports'][pending['id']]
        assert result['status'] == 'recorded_or_advanced' and not result['errors']
        assert saved['deferred'] and saved['step'] == 1 and 'alerts' not in saved
    else:
        assert result['status'] == 'failed' and result['errors'][0]['code'] == 'invalid_validation_gap_comparison'
        saved = result['gap_reports'][pending['id']]
        assert all(saved[k] == pending[k] for k in ('step', 'state', 'baseline_digest'))


def test_report_error_checkpoints_latest_valid_receipt_and_acknowledges_snapshot(tmp_path):
    from radar_gap_driver import acknowledge_uploaded

    day = '2026-11-16'
    pending = _gap_receipt(1, day)
    complete = _gap_receipt(1, day, complete=True)
    complete.update(delivery_snapshot=True, last_change={'signal_date': day, 'sources': ['calendar'], 'invalidations': 1})
    complete['report']['validation']['next_open']['calendar_ready'] = False
    acknowledgements = []

    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True,
                    gap_report_batch_advance=True)

    def write(url, *args, **kwargs):
        if '/jobs/resume?' in url:
            return {'jobs': []}
        if url.endswith('/gap-reports/resume'):
            return {'reports': [pending]}
        if '/ack?' in url:
            acknowledgements.append(url)
            return {'acknowledged': True}
        assert '/advance?step=1' in url
        return complete

    result = run(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                 read=read, write=write, output_dir=tmp_path)
    assert result['status'] == 'failed'
    key = pending['id']
    saved = json.loads((tmp_path / 'jobs.json').read_text())['gap_reports'][key]
    assert saved['error']['code'] == 'incomplete_validation_gap_comparison'
    assert all(saved[k] == complete[k] for k in ('step', 'state', 'baseline_digest', 'last_change', 'delivery_snapshot'))
    assert json.loads((tmp_path / f'readiness-{key}.json').read_text()) == complete['report']
    acknowledge_uploaded('https://fixture', 'fixture', tmp_path, write=write)
    assert acknowledgements == [f'https://fixture/internal/daily-radar/gap-reports/{key}/ack?step=2']


def test_resume_validates_deferred_receipt_before_recording_success(tmp_path):
    day = '2026-11-16'
    invalid = _gap_receipt(1, day) | {'baseline_digest': 'invalid'}
    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True)
    def write(url, *args, **kwargs):
        if '/jobs/resume?' in url:
            return {'jobs': [{'job_id': 7, 'run_date': day}]}
        if url.endswith('/gap-reports/resume'):
            return {'reports': [invalid]}
        assert '/jobs/7/advance' in url
        return dict(requested_run_date=day, effective_run_date=day, runnable_now=True)
    result = run(endpoint='https://fixture', token='fixture', owner='validation', resume=True,
                 read=read, write=write, max_work=1, output_dir=tmp_path)
    assert result['status'] == 'failed'
    assert result['errors'][0]['code'] == 'invalid_validation_gap_comparison'
    assert not list(tmp_path.glob('readiness-*.json'))


def test_acknowledge_uploaded_retries_transient_http(tmp_path):
    from radar_gap_driver import acknowledge_uploaded

    key = uploaded_report(tmp_path)
    stream = BytesIO()
    write = Mock(side_effect=[HTTPError('https://example.test', 502, 'temporary', {}, stream), {}])
    acknowledge_uploaded('https://example.test', 'secret', tmp_path, write=write)
    first, retry = write.call_args_list
    assert first.args == retry.args == (f'https://example.test/internal/daily-radar/gap-reports/{key}/ack?step=3',
                                       'secret', {})
    assert stream.closed and 0 < retry.kwargs['timeout'] < first.kwargs['timeout'] <= 15


def test_acknowledge_uploaded_closes_all_exhausted_503_streams(tmp_path):
    from radar_gap_driver import acknowledge_uploaded

    uploaded_report(tmp_path)
    streams = [BytesIO(b'private') for _ in range(3)]
    for stream in streams:
        stream.read = Mock(wraps=stream.read)
    errors = [HTTPError('https://example.test', 503, 'temporary', {}, stream) for stream in streams]
    write = Mock(side_effect=errors)
    with pytest.raises(HTTPError) as caught:
        acknowledge_uploaded('https://example.test', 'secret', tmp_path, write=write)
    assert caught.value is errors[-1] and caught.value.code == 503
    assert write.call_count == 3
    for stream in streams:
        assert stream.closed
        stream.read.assert_not_called()


@pytest.mark.parametrize('limit', [150, 1])
def test_sequential_advance_counts_transient_attempts_against_work_limit(tmp_path, limit):
    day = '2026-11-06'
    read = Mock(side_effect=[{'enabled': True, 'version': 'radar-durable-v1'},
                             {'jobs': [{'job_id': 7, 'run_date': day}]}])
    checkpoints = []
    def write(url, *args, **kwargs):
        assert url.endswith('/jobs/7/advance')
        checkpoints.append(json.loads((tmp_path / 'jobs.json').read_text())['advanced_requests'])
        if len(checkpoints) == 1:
            raise HTTPError(url, 502, 'temporary', {}, BytesIO())
        return {'requested_run_date': day, 'effective_run_date': day, 'runnable_now': True}

    result = run(endpoint='https://example.test', token='', output_dir=tmp_path, resume=True,
                 max_work=limit, read=read, write=write)
    assert checkpoints == list(range(1, limit + 1))
    assert result['advanced_requests'] == limit
    if limit == 1:
        assert result['status'] == 'failed'
        error, = result['errors']
        assert error['http_status'] == 502
    else:
        assert result['status'] == 'recorded_or_advanced'
        assert result['errors'] == [] and result['stop_reason'] == 'work_limit'


def test_resume_uses_stored_dates_and_stops_without_progress(tmp_path):
    def read(url,token,**kw):
        return {'enabled':True,'version':'radar-durable-v1'} if url.endswith('capabilities') else {'jobs':[{'job_id':7,'run_date':'2026-11-06'}]}
    def write(url,token,payload,**kw):
        assert url.endswith('/7/advance') and payload=={}
        return {'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06','advanced_count':0,'data_ready':False}
    result=run(endpoint='https://example.test',token='secret',output_dir=tmp_path,resume=True,read=read,write=write)
    assert result['advanced_requests']==1 and result['status']=='recorded_or_advanced'
    assert (tmp_path/'jobs.json').is_file()


def test_accepted_intent_does_not_pass_deadline(tmp_path):
    def read(url,token,**kw):
        if url.endswith('capabilities'):return {'enabled':True,'version':'radar-durable-v1'}
        return {'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06','publication':{},'validation':{}}
    def write(url,token,payload,**kw):
        return {'job_id':7,'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06','advanced_count':0}
    result=run(endpoint='https://example.test',token='secret',output_dir=tmp_path,run_date='2026-11-06',require_lanes=['publication'],read=read,write=write)
    assert result['status']=='failed' and not result['readiness_deadline_passed']


def test_disabled_capability_and_wrong_date_fail_closed(tmp_path):
    with pytest.raises(ValueError,match='not_ready'):
        run(endpoint='https://example.test',token='',output_dir=tmp_path,resume=True,read=lambda *a,**k:{'enabled':False})
    with pytest.raises(ValueError,match='date_mismatch'):
        run(endpoint='https://example.test',token='',output_dir=tmp_path,run_date='2026-11-06',
            read=lambda *a,**k:{'enabled':True,'version':'radar-durable-v1'},write=lambda *a,**k:{'effective_run_date':'2026-11-07'})


def test_closed_publication_is_independent_of_unfinished_validation(tmp_path):
    def read(url,token,**kw):
        if url.endswith('capabilities'):return {'enabled':True,'version':'radar-durable-v1'}
        return {'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06','publication':{},'validation':{}}
    def write(url,token,payload,**kw):
        return {'job_id':7,'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06','advanced_count':0,
                'state':'pending','publication':{'state':'closed'}}
    kwargs=dict(endpoint='https://example.test',token='secret',output_dir=tmp_path,run_date='2026-11-06',read=read,write=write)
    assert run(**kwargs,require_lanes=['publication'])['status']=='recorded_or_advanced'
    assert run(**kwargs,require_lanes=['publication','next_open'])['status']=='failed'


def test_audit_requeue_continues_even_without_a_completed_work_unit(tmp_path):
    advances=[]
    def read(url,token,**kw):return {'enabled':True,'version':'radar-durable-v1'}
    def write(url,token,payload,**kw):
        result={'job_id':7,'requested_run_date':'2026-11-06','effective_run_date':'2026-11-06'}
        if url.endswith('/jobs'):return result
        advances.append(url)
        return result|{'advanced_count':0,'runnable_now':len(advances)==1}
    result=run(endpoint='https://example.test',token='secret',output_dir=tmp_path,run_date='2026-11-06',read=read,write=write)
    assert len(advances)==2 and result['advanced_requests']==2


def test_registered_history_stays_in_readiness_without_repeating_alert(tmp_path):
    import json

    gap = {
        'candidate_id': 9, 'candidate_revision': 'candidate-revision',
        'calendar_revision': 'calendar-revision', 'return_basis': 'signal_close',
        'validation_version': 'daily-radar-forward-validation-v2', 'window_days': 5,
        'expected_target_date': '2026-06-10', 'state': 'missing_diagnostic',
        'reason': 'observation_diagnostic_incomplete', 'next_action': 'repair_diagnostic',
        'gap_revision': 'saved-diagnostic-revision',
    }
    baseline = tmp_path / 'known.json'
    baseline.write_text(json.dumps({'version': 'radar-known-validation-gaps-v1',
        'as_of_date': '2026-11-12', 'gaps': [gap]}))

    def scheduled(day, gaps, *, truncated=False):
        def read(url, token, **kw):
            if url.endswith('capabilities'):
                return {'enabled': True, 'version': 'radar-durable-v1'}
            return {'requested_run_date': day, 'effective_run_date': day, 'data_ready': False,
                    'validation': {'signal_close': {'ready': False, 'calendar_ready': True,
                        'unresolved_count': len(gaps), 'gaps_truncated': truncated, 'gaps': gaps}}}

        def write(url, token, payload, **kw):
            return {'job_id': 7, 'requested_run_date': day, 'effective_run_date': day, 'advanced_count': 0}

        return run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
                   run_date=day, require_lanes=['signal_close'], read=read, write=write,
                   known_validation_gaps=baseline)

    for day in ('2026-11-12', '2026-11-13'):
        result = scheduled(day, [gap])
        assert result['status'] == 'recorded_or_advanced'
        assert result['readiness_deadline_passed'] is False
        assert result['validation_alerts']['signal_close'] == {'known': 1, 'new': 0}
    assert scheduled('2026-11-13', [gap, gap | {'window_days': 10}])['status'] == 'failed'
    assert scheduled('2026-11-13', [gap | {'calendar_revision': 'changed'}])['status'] == 'failed'
    assert scheduled('2026-11-13', [gap | {'gap_revision': 'different-evidence'}])['status'] == 'failed'
    assert scheduled('2026-11-13', [gap], truncated=True)['status'] == 'failed'
    assert scheduled('2026-11-11', [gap])['status'] == 'failed'


@pytest.mark.parametrize('schedule, step, expected_lanes, use_baseline', [
    ('15 18 * * 1-5', '', 'signal_close,next_open', True),
    ('0 23 * * 1-5', '', 'publication', False),
    ('30 16 * * 1-5', '', 'publication', False),
    ('*/30 * * * *', '', None, False),
    ('15 0-17,19-23 * * *', '', None, False),
    ('45 22 * * 1-5', '', 'signal_close,next_open', True),
    ('', 'run-forward-validation', 'signal_close,next_open', True),
    ('', 'run-scoring', 'publication', False),
    ('', 'repair-avwap-and-rescore', 'publication', False),
])
def test_durable_workflow_passes_reviewed_baseline_at_validation_deadlines(
        tmp_path, schedule, step, expected_lanes, use_baseline):
    import json
    import os
    from pathlib import Path
    import subprocess

    import yaml

    from run_daily_radar_jobs import validation_gap_key

    root = Path(__file__).parents[2]
    owner = 'validation' if use_baseline or schedule == '15 0-17,19-23 * * *' else 'radar'
    filename = 'daily-radar-validation.yml' if owner == 'validation' else 'daily-radar.yml'
    workflow = yaml.load((root / '.github/workflows' / filename).read_text(), Loader=yaml.BaseLoader)
    if schedule:
        assert {'cron': schedule} in workflow['on']['schedule']
    commands = next(step['run'] for step in workflow['jobs']['durable-' + owner]['steps'] if 'run' in step)
    stub = tmp_path / 'python'
    stub.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
    stub.chmod(0o700)
    env = os.environ | {
        'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'RUNNER_TEMP': str(tmp_path),
        'DAILY_RADAR_SCHEDULE': schedule, 'DAILY_RADAR_STEP': step, 'DAILY_RADAR_RUN_DATE': '2026-11-12',
    }
    output = subprocess.run(['bash', '-c', commands], check=True, cwd=root, env=env,
                            text=True, capture_output=True).stdout.splitlines()
    assert output[0] == '.github/scripts/run_daily_radar_jobs.py'
    assert output[output.index('--owner') + 1] == owner
    assert ('--recheck-publication' in output) == (step in ('run-scoring', 'repair-avwap-and-rescore'))
    if expected_lanes:
        assert output[output.index('--require-lanes') + 1] == expected_lanes
    else:
        assert '--resume' in output and '--require-lanes' not in output
    assert ('--known-validation-gaps' in output) is use_baseline
    if use_baseline:
        baseline = json.loads((root / output[output.index('--known-validation-gaps') + 1]).read_text())
        assert baseline['version'] == 'radar-known-validation-gaps-v1'
        assert baseline['gaps'] and len({validation_gap_key(g) for g in baseline['gaps']}) == len(baseline['gaps'])


@pytest.mark.parametrize('change', ['date', 'version', 'digest', 'calendar', 'ratio', 'missing', 'boolean', 'negative'])
def test_compact_alert_rejects_unverified_summary(tmp_path, change):
    import json
    from ai_stock_sentinel.radar_gap_contract import COMPARISON_VERSION, baseline_digest

    day = '2026-11-18'
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps({'version': 'radar-known-validation-gaps-v1', 'as_of_date': day, 'gaps': []}))
    receipt = {'requested_run_date': day, 'effective_run_date': day, 'job_id': 37}

    def read(url, token, **kwargs):
        assert url.endswith('/capabilities')
        return {'version': 'radar-durable-v1', 'enabled': True, 'validation_gap_comparison': True}

    def write(url, token, payload, **kwargs):
        if '/jobs' in url:
            return receipt
        lane = {'ready': True, 'calendar_ready': True, 'unresolved_count': 0, 'comparison': {'known': 0, 'new': 0}}
        report = receipt | {'market': 'TW', 'scope': 'validation', 'version': COMPARISON_VERSION,
                            'baseline_digest': baseline_digest(day, []), 'validation': {'next_open': lane}}
        if change in ('date', 'version', 'digest'):
            report[{'date': 'effective_run_date', 'version': 'version', 'digest': 'baseline_digest'}[change]] = 'wrong'
        elif change == 'missing':
            report['validation'].clear()
        elif change == 'calendar':
            lane['calendar_ready'] = False
        elif change == 'ratio':
            lane['unresolved_count'] = 42
        else:
            lane['comparison']['new'] = False if change == 'boolean' else -1
        return report

    result = run(endpoint='https://test.invalid', token='secret', output_dir=tmp_path, run_date=day,
                 require_lanes=['next_open'], read=read, write=write, known_validation_gaps=baseline)
    assert result['status'] == 'failed' and result['readiness_deadline_passed'] is False


def test_readiness_http_error_never_reads_body_after_request_deadline():
    from io import BytesIO
    from urllib.error import HTTPError
    from run_daily_radar_jobs import readiness_error

    class UnreadableBody(BytesIO):
        def read(self, *args):
            pytest.fail('error body read after the HTTP deadline')

    for status in (409, 422):
        exc = HTTPError('https://example.test', status, 'secret', {}, UnreadableBody())
        assert readiness_error(exc) == {'phase': 'readiness', 'error_type': 'HTTPError', 'http_status': status}
