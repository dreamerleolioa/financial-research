from io import BytesIO
import json
import pickle
from threading import Event
from time import monotonic, sleep
from urllib.error import HTTPError, URLError

import pytest

from run_daily_radar_jobs import run

DATES = {'7': '2026-11-15', '8': '2026-11-16', '9': '2026-11-17'}


def exercise(tmp_path, write, *, limit, job_ids=('7',), clock=monotonic):
    def read(url, token, **kwargs):
        if url.endswith('/capabilities'):
            return {'enabled': True, 'version': 'radar-durable-v1', 'parallel_window_advance': True}
        return {'jobs': [{'job_id': key, 'run_date': DATES[key]} for key in job_ids]}
    return run(endpoint='https://radar.invalid', token='', output_dir=tmp_path, resume=True,
               max_work=limit, max_seconds=5, read=read, write=write, clock=clock)


def status(path, **fields):
    day = DATES[path.split('/')[-2]]
    return {'requested_run_date': day, 'effective_run_date': day, 'advanced_count': 0, **fields}


def test_initial_advances_get_budget_before_parallel_probes(tmp_path):
    paths = []
    def write(url, token, payload, **kwargs):
        paths.append(url)
        if '/7/' in url and '?' not in url:
            sleep(.4)
        return status(url)
    exercise(tmp_path, write, limit=3, job_ids=('7', '8', '9'))
    assert [path.split('/')[-2] for path in paths] == ['7', '8', '9']
    assert all('?' not in path for path in paths)


def test_validation_gets_three_normal_turns_per_audit_even_with_unvisited_history():
    from radar_window_driver import advance_windows

    jobs = [{'job_id': n, 'run_date': f'2026-11-{n:02d}',
             'service_class': 'validation' if n == 10 else 'audit'} for n in range(1, 11)]
    visits = []

    def write(url, *args, **kwargs):
        day = jobs[int(url.split('/')[-2]) - 1]['run_date']
        return {'requested_run_date': day, 'effective_run_date': day, 'runnable_now': True}

    advance_windows(jobs, endpoint='https://test.invalid', token='', write=write, limit=12,
                    deadline=monotonic()+1200, seconds=180, clock=monotonic, record=lambda *args: None,
                    submitted=lambda job, slot: visits.append(job['job_id']), owner='validation', window_batch=True)
    assert len(visits) == 12
    assert all(visits[i:i+4].count(10) == 3 for i in range(0, 12, 4))
    assert len(set(visits) - {10}) == 3


def test_parallel_probe_uses_validation_during_an_audit_turn():
    from radar_window_driver import advance_windows

    jobs = [{'job_id': key, 'run_date': DATES[key], 'service_class': category}
            for key, category in (('7', 'validation'), ('9', 'audit'))]
    observed = Event()
    visits, errors = [], []

    def write(url, *args, **kwargs):
        if 'window_only' in url:
            observed.set()
        elif '/9/' in url:
            assert observed.wait(3)
        return status(url)

    advance_windows(jobs, endpoint='https://test.invalid', token='', write=write, limit=3,
                    deadline=monotonic()+1200, seconds=180, clock=monotonic,
                    record=lambda job, slot, result, error: errors.append(error) if error else None,
                    submitted=lambda job, slot: visits.append((job['job_id'], slot)),
                    owner='validation', window_batch=True, prior_requests=3)
    assert not errors
    assert visits == [('9', 'normal'), ('7', 'window'), ('7', 'normal')]


def test_late_response_does_not_hide_internal_failure(tmp_path):
    secondary = Event()
    def write(url, token, payload, **kwargs):
        if '?' in url:
            secondary.set()
            return status(url, observed_at='2026-11-18T09:04:15+00:00',
                          lanes={'signal_close': {'states': {'failed_internal': 1}}})
        assert secondary.wait(2)
        sleep(.1)
        return status(url, observed_at='2026-11-18T09:04:14+00:00',
                      lanes={'signal_close': {'states': {'running': 1}}})
    result = exercise(tmp_path, write, limit=2)
    assert result['status'] == 'failed'
    assert result['jobs'][0]['lanes']['signal_close']['states'] == {'failed_internal': 1}


def test_busy_lease_and_failed_probe_do_not_repeatedly_consume_budget(tmp_path):
    paths = []
    def write(url, token, payload, **kwargs):
        paths.append(url)
        if '?' in url:
            raise TimeoutError()
        sleep(.35)
        return status(url, runnable_now=True, advance_slot_busy=True)
    exercise(tmp_path, write, limit=6)
    assert len(paths) == 2


def test_newer_window_response_preserves_followup_after_old_normal_response(tmp_path):
    secondary = Event()
    general_count = 0
    def write(url, token, payload, **kwargs):
        nonlocal general_count
        if '?' in url:
            secondary.set()
            return status(url, runnable_now=True, observed_at='2026-11-18T09:04:15+00:00')
        general_count += 1
        if general_count == 1:
            assert secondary.wait(2)
            sleep(.1)
            return status(url, observed_at='2026-11-18T09:04:14+00:00')
        return status(url, observed_at='2026-11-18T09:04:16+00:00')
    result = exercise(tmp_path, write, limit=10)
    assert general_count == 2
    assert result['advanced_requests'] == 3


def test_failed_advance_spends_budget_and_is_journaled_before_post(tmp_path):
    import json
    def read(url, token, **kwargs):
        if url.endswith('/capabilities'):
            return {'enabled': True, 'version': 'radar-durable-v1'}
        return {'jobs': [{'job_id': key, 'run_date': DATES[key]} for key in DATES]}
    def write(url, token, payload, **kwargs):
        checkpoint = json.loads((tmp_path / 'jobs.json').read_text())
        assert checkpoint['advanced_requests'] == 1
        assert checkpoint['in_flight'][0]['request_number'] == 1
        raise TimeoutError()
    result = run(endpoint='https://radar.invalid', token='', output_dir=tmp_path, resume=True,
                 max_work=1, max_seconds=5, read=read, write=write)
    assert result['advanced_requests'] == 1
    assert result['status'] == 'failed'
    assert len(result['errors']) == 1 and result['errors'][0]['error_type'] == 'TimeoutError'


def test_same_checkpoint_resume_accounts_for_an_interrupted_post(tmp_path):
    import json
    (tmp_path / 'jobs.json').write_text(json.dumps({
        'status': 'in_progress', 'advanced_requests': 2, 'settled_windows': 7,
        'in_flight': [{'job_id': '7', 'slot': 'normal', 'request_number': 2}],
    }))
    paths = []
    def write(url, token, payload, **kwargs):
        paths.append(url)
        return status(url, settled_windows=3)
    result = exercise(tmp_path, write, limit=3, job_ids=('7', '8'))
    assert len(paths) == 1
    assert result['advanced_requests'] == 3
    assert result['settled_windows'] == 10
    assert result['interrupted_requests'][0]['request_number'] == 2


def test_interrupted_resume_does_not_erase_recorded_failure(tmp_path):
    import json
    (tmp_path / 'jobs.json').write_text(json.dumps({
        'status': 'in_progress', 'advanced_requests': 1,
        'errors': [{'job_id': '7', 'error_type': 'TimeoutError'}],
    }))
    def no_remaining_budget(*args, **kwargs):
        raise AssertionError('interrupted invocation has spent the request budget')
    result = exercise(tmp_path, no_remaining_budget, limit=1)
    assert result['advanced_requests'] == 1
    assert result['status'] == 'failed'
    assert result['errors'][0]['error_type'] == 'TimeoutError'


def test_delayed_busy_read_does_not_override_release_at_same_sqlite_timestamp(tmp_path):
    released = Event()
    attempts = []
    stamp = '2026-11-18T09:04:14.501000+00:00'
    def write(url, token, payload, **kwargs):
        if '?' in url:
            released.set()
            return status(url, normal_observed_at=stamp, normal_slot_busy=False, runnable_now=True)
        attempts.append(url)
        if len(attempts) == 1:
            assert released.wait(2)
            sleep(.1)
            return status(url, normal_observed_at=stamp, advance_slot_busy=True, runnable_now=True)
        return status(url, normal_observed_at='2026-11-18T09:04:14.502000+00:00', normal_slot_busy=False)
    exercise(tmp_path, write, limit=6)
    assert len(attempts) == 2


def test_empty_probe_during_handoff_can_commit_during_next_general_timeout(tmp_path):
    empty, committed = Event(), Event()
    general = 0
    def write(url, token, payload, **kwargs):
        nonlocal general
        if '?' in url:
            if general == 1:
                empty.set()
                return status(url, handoff_pending=True, runnable_now=True)
            committed.set()
            return status(url, advanced_count=1)
        general += 1
        if general == 1:
            assert empty.wait(1.5)
            sleep(.08)
            return status(url, handoff_advanced=True, runnable_now=True)
        assert committed.wait(1.5)
        return status(url)
    result = exercise(tmp_path, write, limit=4)
    assert committed.is_set() and result['errors'] == []


def test_busy_inherited_lease_allows_pages_and_then_independent_window(tmp_path):
    calls=[]
    def write(url,*args,**kwargs):
        if '?' in url:
            calls.append('window')
            return status(url,advanced_count=int(calls.count('window')==1),normal_slot_busy=True)
        calls.append('page')
        more = calls.count('page') < 3
        return status(url,handoff_advanced=True,handoff_pending=more,runnable_now=True,
                      normal_slot_busy=True,advance_slot_busy=True)
    exercise(tmp_path,write,limit=6)
    assert calls[:4]==['page','page','page','window']


def test_stale_empty_probe_after_final_page_cannot_pause_ready_windows(tmp_path):
    first_probe, second_normal, committed=Event(),Event(),Event()
    pages,probes=0,0
    def write(url,*args,**kwargs):
        nonlocal pages,probes
        if '?' in url:
            probes+=1
            if probes==1:
                first_probe.set()
                assert second_normal.wait(1.5)
                return status(url,blocked_by_handoff=True,handoff_pending=False,runnable_now=True)
            committed.set()
            return status(url,advanced_count=1)
        pages+=1
        if pages==1:
            assert first_probe.wait(1.5)
            return status(url,handoff_advanced=True,handoff_pending=False,runnable_now=True)
        second_normal.set()
        assert committed.wait(1.5)
        return status(url)
    result=exercise(tmp_path,write,limit=4)
    assert committed.is_set() and result['errors']==[]


class UnreadableBody(BytesIO):
    def read(self, *args):
        pytest.fail('HTTP error body was read')


@pytest.mark.parametrize('statuses', [(502,), (503, 504)])
def test_parallel_advance_recovers_from_transient_http(tmp_path, statuses):
    streams = []
    timeouts = []

    def write(url, token, payload, *, timeout):
        assert all(stream.closed for stream in streams)
        timeouts.append(timeout)
        if len(streams) < len(statuses):
            code = statuses[len(streams)]
            streams.append(UnreadableBody(b'private body'))
            raise HTTPError(url, code, 'temporary', {}, streams[-1])
        return status(url)

    result = exercise(tmp_path, write, limit=len(statuses) + 1)
    assert result['status'] == 'recorded_or_advanced' and result['errors'] == []
    assert result['advanced_requests'] == len(statuses) + 1
    assert len(timeouts) == len(statuses) + 1
    assert all(0 < later < earlier for earlier, later in zip(timeouts, timeouts[1:]))


def test_parallel_advance_exhausts_transient_http_retries(tmp_path):
    from radar_window_driver import AdvanceRequestError, _advance

    streams = []

    def fail(url, *args, **kwargs):
        assert all(stream.closed for stream in streams)
        streams.append(UnreadableBody(b'private body'))
        raise HTTPError(url, 502, 'private reason', {}, streams[-1])

    def worker(url, token, payload, *, timeout):
        with pytest.raises(AdvanceRequestError) as caught:
            _advance(fail, url, token, timeout, monotonic() + timeout)
        serialized = pickle.dumps(caught.value)
        assert b'private' not in serialized
        raise pickle.loads(serialized)

    result = exercise(tmp_path, worker, limit=4)
    assert len(streams) == 3 and all(stream.closed for stream in streams)
    assert result['advanced_requests'] == 3
    assert result['status'] == 'failed'
    error, = result['errors']
    assert (error['error_type'], error['http_status']) == ('HTTPError', 502)
    assert 'private' not in (tmp_path / 'jobs.json').read_text()


@pytest.mark.parametrize('failure', [409, 422, 500, TimeoutError(), URLError('connection')])
def test_parallel_advance_does_not_retry_other_errors(tmp_path, failure):
    calls = []

    def write(url, *args, **kwargs):
        calls.append(url)
        if isinstance(failure, int):
            raise HTTPError(url, failure, 'private', {}, UnreadableBody())
        raise failure

    result = exercise(tmp_path, write, limit=3)
    assert len(calls) == 1 and result['status'] == 'failed'
    error, = result['errors']
    if isinstance(failure, int):
        assert (error['error_type'], error['http_status']) == ('HTTPError', failure)
    else:
        assert error['error_type'] == type(failure).__name__


def test_http_failure_records_status_without_transferring_response_stream(tmp_path):
    import pickle
    from urllib.error import HTTPError
    from radar_window_driver import _advance
    from time import monotonic
    def fail(*args, **kwargs):
        raise HTTPError('https://example.invalid', 503, 'private body', {}, open(__file__, 'rb'))
    def invoke(url, *args, **kwargs):
        return _advance(fail, url, 'token', 10, monotonic() + 10)
    result = exercise(tmp_path, invoke, limit=1)
    error, = result['errors']
    assert error['error_type'] == 'HTTPError' and error['http_status'] == 503
    assert error['slot'] == 'normal'
    assert 'private' not in str(error)
    try:
        invoke('https://example.invalid')
    except Exception as exc:
        assert type(pickle.loads(pickle.dumps(exc))) is type(exc)


@pytest.mark.parametrize('limit', [150, 1])
def test_parallel_advance_counts_transient_attempts_against_work_limit(tmp_path, limit):
    checkpoints = []
    def write(url, *args, **kwargs):
        checkpoints.append(json.loads((tmp_path / 'jobs.json').read_text())['advanced_requests'])
        if len(checkpoints) == 1:
            raise HTTPError(url, 502, 'temporary', {}, UnreadableBody())
        return status(url, runnable_now=True)

    result = exercise(tmp_path, write, limit=limit)
    assert checkpoints == list(range(1, limit + 1))
    assert result['advanced_requests'] == limit
    if limit == 1:
        assert result['status'] == 'failed'
        error, = result['errors']
        assert error['http_status'] == 502
    else:
        assert result['status'] == 'recorded_or_advanced'
        assert result['errors'] == [] and result['stop_reason'] == 'work_limit'


def test_normal_advance_spends_last_request_during_window_backoff(tmp_path, monkeypatch):
    import radar_window_driver

    window_released = Event()
    advance_windows = radar_window_driver.advance_windows
    def observe_release(*args, released, **kwargs):
        def release(job, slot):
            released(job, slot)
            checkpoint = json.loads((tmp_path / 'jobs.json').read_text())
            assert slot == 'window' and checkpoint['advanced_requests'] == 2
            assert [request['slot'] for request in checkpoint['in_flight']] == ['normal']
            window_released.set()
        return advance_windows(*args, released=release, **kwargs)
    monkeypatch.setattr(radar_window_driver, 'advance_windows', observe_release)

    calls = []
    def write(url, *args, **kwargs):
        slot = 'window' if 'window_only' in url else 'normal'
        calls.append(slot)
        if slot == 'window':
            raise HTTPError(url, 502, 'temporary', {}, UnreadableBody())
        if len(calls) == 1:
            assert window_released.wait(2)
            return status(url, runnable_now=True)
        return status(url)

    result = exercise(tmp_path, write, limit=3)
    assert calls == ['normal', 'window', 'normal']
    assert result['advanced_requests'] == 3 and result['status'] == 'failed'
    error, = result['errors']
    assert (error['slot'], error['http_status']) == ('window', 502)


def test_parallel_backoff_past_call_deadline_preserves_original_error(tmp_path, monkeypatch):
    now = 0
    def oversleep(delay):
        nonlocal now
        assert delay == .25
        checkpoint = json.loads((tmp_path / 'jobs.json').read_text())
        assert checkpoint['advanced_requests'] == 1 and checkpoint['in_flight'] == []
        now = 3  # Past the 2.5-second call deadline, still inside the five-second run.
    monkeypatch.setattr('radar_window_driver.sleep', oversleep)

    calls = []
    def write(url, *args, **kwargs):
        calls.append(url)
        raise HTTPError(url, 504, 'temporary', {}, UnreadableBody())

    result = exercise(tmp_path, write, limit=2, clock=lambda: now)
    assert result['advanced_requests'] == len(calls) == 1
    assert result['status'] == 'failed'
    error, = result['errors']
    assert error['http_status'] == 504


def test_newer_idle_window_observation_keeps_normal_closing_page_runnable(tmp_path):
    window = Event()
    normal = []
    def write(url, token, payload, **kwargs):
        if '?' in url:
            window.set()
            return status(url, runnable_now=False, observed_at='2026-11-18T09:04:15+00:00')
        normal.append(url)
        if len(normal) == 1:
            assert window.wait(2)
            sleep(.05)
            return status(url, runnable_now=True, closing_audit={'processed_candidates': 200},
                          observed_at='2026-11-18T09:04:14+00:00')
        return status(url, runnable_now=False, intent_complete=True, observed_at='2026-11-18T09:04:16+00:00')
    exercise(tmp_path, write, limit=4)
    assert len(normal) == 2
