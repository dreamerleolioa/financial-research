import json
import argparse
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from run_daily_radar_jobs import run


DAY = '2026-11-16'


@pytest.mark.parametrize('require_lanes', [(), ('publication',), ('signal_close', 'next_open')])
def test_work_budget_stops_before_partial_request_and_preserves_progress(tmp_path, require_lanes):
    now, advances, requests = [0], [], []
    identity = {'job_id': 2, 'requested_run_date': DAY, 'effective_run_date': DAY}

    def read(url, token, **kw):
        requests.append(url)
        if url.endswith('/capabilities'):
            return {'enabled': True, 'version': 'radar-durable-v1'}
        assert kw['timeout'] == 180
        now[0] += 136
        return identity | {'scoring': {'ready': True}, 'publication': {
            'status': 'completed', 'output_complete': True,
            'input_manifest': {'matches_current_inputs': True}},
            'validation': {lane: {'ready': True} for lane in ('signal_close', 'next_open')}}

    def write(url, token, payload, **kw):
        if url.endswith('/jobs'):
            if require_lanes:
                assert payload['lanes'] == list(require_lanes)
            return identity
        advances.append(kw['timeout'])
        assert kw['timeout'] == 180
        now[0] += 173
        return identity | {'advanced_count': 1, 'runnable_now': True}

    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
                 run_date=DAY, max_seconds=400, clock=lambda: now[0], read=read, write=write,
                 require_lanes=require_lanes)
    assert len(advances) == 2
    assert result['status'] == 'recorded_or_advanced'
    assert result['budget_exhausted'] is True
    assert result['advanced_requests'] == 2
    assert json.loads((tmp_path / 'jobs.json').read_text())['advanced_requests'] == 2
    if require_lanes:
        assert requests[-1].endswith('&scope=publication') == (require_lanes == ('publication',))
        assert result['readiness_deadline_passed'] is True


def test_deadline_budget_can_complete_more_than_one_thousand_windows(tmp_path):
    identity = {'job_id': 2, 'requested_run_date': DAY, 'effective_run_date': DAY}
    completed = [0]
    def read(url, token, **kwargs):
        if url.endswith('/capabilities'):
            return {'enabled': True, 'version': 'radar-durable-v1'}
        return identity | {'validation': {lane: {'ready': completed[0] == 1088}
            for lane in ('signal_close', 'next_open')}}
    def write(url, token, payload, **kwargs):
        if url.endswith('/jobs'):
            assert payload['lanes'] == ['signal_close', 'next_open']
            return identity
        completed[0] += 1
        return identity | {'advanced_count': int(completed[0] < 1088)}
    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
        run_date=DAY, max_work=2000, max_seconds=1200, require_lanes=('signal_close','next_open'),
        read=read, write=write)
    assert result['status'] == 'recorded_or_advanced'
    assert result['advanced_requests'] == 1088
    assert result['readiness_deadline_passed'] is True


def test_failed_audit_keeps_advance_evidence_and_sanitized_error(tmp_path):
    identity = {'job_id': 2, 'requested_run_date': DAY, 'effective_run_date': DAY}
    def read(url, token, **kw):
        if url.endswith('/capabilities'):
            return {'enabled': True, 'version': 'radar-durable-v1'}
        assert json.loads((tmp_path / 'jobs.json').read_text())['advanced_requests'] == 1
        raise TimeoutError('secret provider body')
    def write(url, *args, **kw):
        return identity | {'advanced_count': 0}
    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
                 run_date=DAY, require_lanes=('publication',), read=read, write=write)
    assert result['status'] == 'failed'
    assert result['advanced_requests'] == 1
    assert result['errors'][-1] == {'phase': 'readiness', 'error_type': 'TimeoutError'}
    assert 'provider body' not in (tmp_path / 'jobs.json').read_text()


def test_registration_is_checkpointed_when_no_work_request_fits(tmp_path):
    now = [0]
    def read(*args, **kwargs):
        now[0] += 20
        return {'enabled': True, 'version': 'radar-durable-v1'}
    def write(url, *args, **kwargs):
        assert url.endswith('/jobs')
        now[0] += 20
        return {'job_id': 7, 'requested_run_date': DAY, 'effective_run_date': DAY}
    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path,
                 run_date=DAY, max_seconds=60, clock=lambda: now[0], read=read, write=write)
    assert result['advanced_requests'] == 0
    assert result['stop_reason'] == 'time_budget'
    saved = json.loads((tmp_path / 'jobs.json').read_text())
    assert saved['job_refs'] == [{'job_id': 7, 'run_date': DAY}]


def _durable_workflow(owner):
    filename = 'daily-radar-validation.yml' if owner == 'validation' else 'daily-radar.yml'
    workflow = yaml.load((Path(__file__).parents[2]/'.github/workflows'/filename).read_text(), Loader=yaml.BaseLoader)
    job = workflow['jobs']['durable-' + owner]
    registration = next(item for item in job['steps'] if item.get('name') == 'Register intent or resume stored dates')
    return workflow, job, registration


def test_validation_workflow_checks_market_for_durable_schedules():
    workflow, _, registration = _durable_workflow('validation')
    context = workflow['jobs']['resolve-run-context']
    assert context['uses'] == './.github/workflows/daily-radar-context.yml'
    assert context['if'] == "github.event_name != 'schedule' || endsWith(github.event.schedule, ' 1-5')"
    assert context['with']['check_market'] == (
        "${{ vars.DAILY_RADAR_RELIABILITY_ENABLED != 'true' || github.event_name == 'schedule' }}"
    )
    assert registration['env']['DAILY_RADAR_MARKET_OPEN'] == '${{ needs.resolve-run-context.outputs.market_open }}'


@pytest.mark.parametrize('owner,schedule,step,market_open,lanes,limit,seconds,resume', [
    ('radar', '7,37 * * * *', '', None, None, 150, 1200, True),
    ('radar', '37 9 * * 1-5', '', None, None, 150, 1200, False),
    ('radar', '37 13 * * 1-5', '', None, 'publication', 2000, 1200, False),
    ('radar', '37 16 * * 1-5', '', None, 'publication', 2000, 1200, False),
    ('radar', '7 23 * * 1-5', '', None, 'publication', 2000, 1200, False),
    ('validation', '22 0-17,19-23 * * *', '', None, None, 300, 1200, True),
    ('validation', '52 8,9,22 * * 0,6', '', None, None, 300, 1200, True),
    ('validation', '22 18 * * 1-5', '', None, 'signal_close,next_open', 2000, 1500, False),
    ('validation', '52 22 * * 1-5', '', None, 'signal_close,next_open', 2000, 1500, False),
    ('validation', '22 18 * * 1-5', '', 'true', 'signal_close,next_open', 2000, 1500, False),
    ('validation', '52 22 * * 1-5', '', 'true', 'signal_close,next_open', 2000, 1500, False),
    ('validation', '22 18 * * 1-5', '', 'false', None, 300, 1200, True),
    ('validation', '52 22 * * 1-5', '', 'false', None, 300, 1200, True),
    ('validation', '', 'run-forward-validation', None, 'signal_close,next_open', 2000, 1500, False),
    ('validation', '', 'run-forward-validation', 'false', 'signal_close,next_open', 2000, 1500, False),
])
def test_actual_workflow_assigns_capacity(tmp_path, owner, schedule, step, market_open, lanes, limit, seconds, resume):
    workflow, job, registration = _durable_workflow(owner)
    if schedule:
        assert {'cron': schedule} in workflow['on']['schedule']
    assert job['timeout-minutes'] == ('30' if owner == 'validation' else '25')
    stub = tmp_path/'python'
    stub.write_text(f'#!{sys.executable}\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
    stub.chmod(0o755)
    env = dict(PATH=str(tmp_path)+os.pathsep+os.environ['PATH'], RUNNER_TEMP=str(tmp_path),
               DAILY_RADAR_SCHEDULE=schedule, DAILY_RADAR_STEP=step, DAILY_RADAR_RUN_DATE=DAY)
    if market_open is not None:
        env['DAILY_RADAR_MARKET_OPEN'] = market_open
    result = subprocess.run(['bash', '-c', registration['run']], capture_output=True, text=True, check=True, env=env)
    arguments = json.loads(result.stdout)
    assert arguments[0] == '.github/scripts/run_daily_radar_jobs.py'
    parser = argparse.ArgumentParser()
    parser.add_argument('--owner')
    parser.add_argument('--run-date')
    parser.add_argument('--known-validation-gaps')
    parser.add_argument('--max-work', type=int)
    parser.add_argument('--max-seconds', type=int)
    parser.add_argument('--require-lanes')
    parser.add_argument('--resume', action='store_true')
    args, _ = parser.parse_known_args(arguments[1:])
    assert args.max_work == limit
    assert args.max_seconds == seconds
    assert args.owner == owner
    assert args.require_lanes == lanes
    assert args.resume == resume
    assert args.run_date == (None if resume else DAY)
    assert args.known_validation_gaps == (
        '.github/data/daily-radar-known-validation-gaps.json' if owner == 'validation' and not resume else None)


def test_dated_validation_reserves_last_300_seconds_for_gap_pages(tmp_path, monkeypatch):
    from ai_stock_sentinel.radar_gap_contract import COMPARISON_VERSION, baseline_digest

    monkeypatch.setenv('RADAR_GAP_REPORT_PAGES', 'true')
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps({'version': 'radar-known-validation-gaps-v1', 'as_of_date': DAY, 'gaps': []}))
    identity = dict(job_id=7, requested_run_date=DAY, effective_run_date=DAY)
    ref = dict(id='a' * 64, run_date=DAY, baseline_digest=baseline_digest(DAY, []),
               baseline_applicable=True, state='pending', step=0)
    now, pages = 0, []

    def read(*args, **kwargs):
        return dict(version='radar-durable-v1', enabled=True, scoped_resume=True, gap_report_delivery_v1=True)

    def write(url, *args, **kwargs):
        nonlocal now
        if url.endswith('/jobs?owner=validation'):
            return identity | {'gap_report': ref}
        if '/jobs/7/advance' in url:
            # A full 180-second request fits at 1,020 seconds but no longer at 1,021.
            now += 170 if now < 1020 else 1
            return identity | {'advanced_count': 1, 'runnable_now': True}
        pages.append(now)
        now += 90
        if len(pages) < 5:
            return ref | {'step': len(pages)}
        lane = dict(ready=True, calendar_ready=True, unresolved_count=0, comparison={'known': 0, 'new': 0})
        report = dict(identity, version=COMPARISON_VERSION, market='TW', scope='validation',
                      baseline_digest=ref['baseline_digest'], validation={'signal_close': lane, 'next_open': lane})
        return ref | {'step': 5, 'state': 'complete', 'report': report}

    result = run(endpoint='https://example.test', token='secret', output_dir=tmp_path, owner='validation',
                 run_date=DAY, max_work=2000, max_seconds=1500, require_lanes=('signal_close', 'next_open'),
                 known_validation_gaps=baseline, read=read, write=write, clock=lambda: now)
    assert result['advanced_requests'] == 7
    assert pages == [1021, 1111, 1201, 1291, 1381]
    assert result['readiness_deadline_passed'] is True


def test_radar_can_finish_copying_memberships_with_occupied_general_lease(tmp_path):
    calls=[]
    def read(url,*args,**kwargs):
        return {'enabled':True,'version':'radar-durable-v1','scoped_resume':True,'parallel_window_advance':True}
    def write(url,*args,**kwargs):
        if '/resume?' in url:
            return {'jobs':[{'job_id':7,'run_date':DAY}]}
        calls.append(url)
        return {'requested_run_date':DAY,'effective_run_date':DAY,'advanced_count':0,
                'handoff_advanced':True,'handoff_pending':len(calls)<3,'runnable_now':True,
                'advance_slot_busy':True}
    result=run(endpoint='https://local.invalid',token='',output_dir=tmp_path,owner='radar',
               resume=True,max_work=6,read=read,write=write)
    assert len(calls)==3 and result['errors']==[] and result['stop_reason']=='idle'
