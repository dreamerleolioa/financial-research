"""Advance due jobs with one general request and one window request in flight."""
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from multiprocessing import get_context
from time import monotonic, sleep
from urllib.error import HTTPError

from daily_radar_http import TRANSIENT_HTTP_BACKOFF_SECONDS, TRANSIENT_HTTP_STATUSES, post, request_deadline


class AdvanceRequestError(Exception):
    """Only send serializable diagnostics from the network process."""


def _advance(write, url, token, seconds, deadline):
    timeout = min(seconds, deadline - monotonic())
    if timeout <= 0:
        raise TimeoutError('radar_driver_budget_exhausted')
    try:
        if write is post:
            with request_deadline(timeout):
                return write(url, token, {}, timeout=timeout)
        return write(url, token, {}, timeout=timeout)
    except HTTPError as exc:
        exc.close()
        raise AdvanceRequestError(type(exc).__name__, exc.code) from None
    except AdvanceRequestError:
        raise
    except Exception as exc:
        raise AdvanceRequestError(type(exc).__name__, None) from None


def advance_windows(jobs, *, endpoint, token, write, limit, deadline, seconds, clock, record, submitted,
                    released=None, owner=None, window_batch=False, prior_requests=0):
    pool = (ProcessPoolExecutor(max_workers=2, mp_context=get_context('spawn'))
            if write is post else ThreadPoolExecutor(max_workers=2))
    due = deque(jobs)
    unvisited = {job['job_id'] for job in jobs}
    unvisited_dates = {job['run_date'] for job in jobs}
    running = {}
    retrying = {}
    paused = set()
    transferring = set()
    closing = set()
    busy_normal = {}
    latest = {}
    lease_observations = {}
    sent = 0
    served = Counter()
    served_by_date = Counter()
    mixed = {job.get('service_class') for job in jobs} == {'validation', 'audit'}
    normal_turns = Counter()

    def pick(candidates, *, normal=False):
        turn = (prior_requests + sent) % 4
        if mixed and normal:
            # Only normal requests advance audits. Reserve every fourth such
            # turn before selecting unvisited dates so history cannot monopolize
            # the first pass. Rotate dates independently within each class.
            preferred = 'audit' if (prior_requests + normal_turns.total()) % 4 == 3 else 'validation'
            candidates = [job for job in candidates if job['service_class'] == preferred] or candidates
            turn = normal_turns[candidates[0]['service_class']] % 4
        if normal:
            first_visits = [job for job in candidates if job['job_id'] in unvisited]
            new_dates = [job for job in first_visits if job['run_date'] in unvisited_dates]
            candidates = new_dates or first_visits or candidates
        # Choose among runnable dates. Legacy jobs sharing a date split its turns.
        dates = {job['run_date'] for job in candidates}
        if turn in (0, 2):
            day = max(dates)
        elif turn == 1:
            day = min(dates)
        else:
            day = min(dates, key=lambda d: (served_by_date[d], d))
        return min((job for job in candidates if job['run_date'] == day),
                   key=lambda job: served[job['job_id']])
    probe_at = None
    timed_out = False

    def dispatch(job, slot, retries_used=0, call_deadline=None):
        nonlocal sent, probe_at
        if call_deadline is None:
            call_deadline = min(deadline, clock() + seconds)
        path = f"/jobs/{job['job_id']}/advance"
        if slot == 'window':
            path += '?window_only=true'
        if owner:
            path += ('&' if slot == 'window' else '?') + 'owner=' + owner
        if window_batch and owner == 'validation' and seconds >= 120:
            path += '&max_windows=8'
        sent += 1
        served[job['job_id']] += 1
        served_by_date[job['run_date']] += 1
        submitted(job, slot)
        remaining = min(seconds, call_deadline - clock())
        worker_deadline = monotonic() + remaining
        future = pool.submit(_advance, write, endpoint + path, token, remaining, worker_deadline)
        running[future] = (job, slot, retries_used, call_deadline)
        if slot == 'normal':
            if mixed:
                normal_turns[job['service_class']] += 1
            probe_at = clock() + .25

    def enqueue(job):
        if job not in due:
            due.append(job)

    def failed(job, slot, exc):
        record(job, slot, None, exc)
        if slot == 'window':
            paused.add(job['job_id'])

    try:
        while due or running or retrying or busy_normal:
            for key, (retry_at, job, slot, retries_used, call_deadline, exc) in list(retrying.items()):
                now = clock()
                if sent >= limit or now >= call_deadline:
                    failed(job, slot, exc)
                elif now >= retry_at:
                    dispatch(job, slot, retries_used, call_deadline)
                else:
                    continue
                del retrying[key]

            slots = {slot: job for job, slot, _, _ in running.values()}
            reserved = {slot for _, slot in retrying}
            can_start = deadline - clock() >= seconds and sent < limit
            if can_start and due and 'normal' not in slots and 'normal' not in reserved:
                if window_batch or mixed:
                    job = pick(due, normal=True)
                else:
                    unvisited_due = [job for job in due if job['job_id'] in unvisited]
                    job = unvisited_due[0] if unvisited_due else due[0]
                due.remove(job)
                dispatch(job, 'normal')
                slots['normal'] = job
                unvisited.discard(job['job_id'])
                unvisited_dates.discard(job['run_date'])
            normal = slots.get('normal')
            delay = None
            if can_start and 'window' not in slots and 'window' not in reserved and (normal is not None or busy_normal):
                # Each date first gets enough budget for a general advance.
                eligible = [job for job in due if job['job_id'] not in paused | transferring]
                if normal is not None and normal['job_id'] not in paused | transferring:
                    eligible.append(normal)
                eligible.extend(job for key, job in busy_normal.items() if key not in paused | transferring)
                if mixed:
                    eligible = [job for job in eligible if job['service_class'] == 'validation']
                if eligible and limit - sent > len(unvisited):
                    delay = max(0, probe_at - clock()) if normal is not None else 0
                    if not delay:
                        dispatch(pick(eligible) if window_batch else eligible[0], 'window')
                        delay = None
            if not running and not retrying:
                break
            now = clock()
            remaining = deadline - now
            if remaining <= 0:
                timed_out = True
                for _, job, slot, _, _, exc in retrying.values():
                    failed(job, slot, exc)
                for job, slot, _, _ in running.values():
                    record(job, slot, None, TimeoutError('radar_driver_budget_exhausted'))
                    enqueue(job)
                break
            timeout = remaining if delay is None else min(remaining, delay)
            if retrying:
                next_retry = min(retry[0] for retry in retrying.values())
                timeout = min(timeout, max(0, next_retry - now))
            if not running:
                sleep(timeout)
                continue
            done, _ = wait(running, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                job, slot, retries_used, call_deadline = running.pop(future)
                key = job['job_id']
                try:
                    status = future.result()
                    if any(status.get(k) != job['run_date'] for k in ('requested_run_date', 'effective_run_date')):
                        raise ValueError('radar_job_date_mismatch')
                except Exception as exc:
                    if (isinstance(exc, AdvanceRequestError) and exc.args[0] == 'HTTPError'
                            and exc.args[1] in TRANSIENT_HTTP_STATUSES and sent < limit
                            and retries_used < len(TRANSIENT_HTTP_BACKOFF_SECONDS)):
                        retry_at = clock() + TRANSIENT_HTTP_BACKOFF_SECONDS[retries_used]
                        if retry_at < call_deadline:
                            if released is not None:
                                released(job, slot)
                            retrying[key, slot] = (retry_at, job, slot, retries_used + 1, call_deadline, exc)
                            continue
                    failed(job, slot, exc)
                    continue
                record(job, slot, status, None)
                previous = latest.get(key)
                if previous is None or status.get('observed_at', '') >= previous.get('observed_at', ''):
                    latest[key] = status
                observed = status.get('normal_observed_at', status.get('observed_at', ''))
                occupied = status.get('normal_slot_busy', status.get('advance_slot_busy') if slot == 'normal' else None)
                # SQLite may timestamp two reads within one millisecond. Let
                # a release win a tie so a delayed busy response cannot end work.
                observation = (observed, not occupied)
                previous_lease = lease_observations.get(key)
                if occupied is not None and (previous_lease is None or observation > previous_lease):
                    lease_observations[key] = observation
                    if occupied:
                        busy_normal[key] = job
                        if job in due:
                            due.remove(job)
                    elif not occupied:
                        busy_normal.pop(key, None)
                if slot == 'normal':
                    if status.get('closing_audit') and status.get('runnable_now'):
                        closing.add(key)
                    else:
                        closing.discard(key)
                if slot == 'normal' and status.get('handoff_advanced'):
                    if status.get('handoff_pending'):
                        transferring.add(key)
                    else:
                        transferring.discard(key)
                effective = latest[key]
                if status.get('advanced_count') or status.get('handoff_advanced'):
                    if job in due:
                        due.remove(job)
                    if slot == 'normal':
                        paused.discard(key)
                elif slot == 'window' and (status.get('blocked_by_handoff') or status.get('handoff_pending')):
                    # This empty result only describes the transfer page. A
                    # general request may have finished the handoff since then.
                    probe_at = clock() + .25
                elif slot == 'window':
                    paused.add(key)
                normal_active = (key, 'normal') in retrying or any(
                    other_slot == 'normal' and other == job for other, other_slot, _, _ in running.values())
                # Window-only responses carry the previous reconciliation's completion flag.
                verified_complete = slot == 'normal' and effective is status and status.get('intent_complete')
                needs_normal = key in closing or key in unvisited or (effective.get('advanced_count') and not verified_complete)
                if key in transferring and not normal_active:
                    # Paging copies queue membership and can run beside a live lease.
                    enqueue(job)
                elif (key not in busy_normal and not normal_active
                        and (effective.get('runnable_now') or needs_normal)):
                    enqueue(job)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    remaining_jobs = list(due) + list(busy_normal.values())
    return remaining_jobs, timed_out or bool(remaining_jobs and deadline - clock() < seconds)
