"""Drive and checkpoint versioned comparison reports without changing window outcomes."""
from collections import deque
from datetime import date
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError

from ai_stock_sentinel.radar_gap_contract import COMPARISON_VERSION, baseline_digest, digest
from daily_radar_http import diagnostic_json, post, request_deadline, retry_transient_http


def validate_ref(ref):
    if (not re.fullmatch('[0-9a-f]{64}', ref.get('id', ''))
            or not re.fullmatch('[0-9a-f]{64}', ref.get('baseline_digest', ''))
            or type(ref.get('step')) is not int or ref['step'] < 0
            or type(ref.get('baseline_applicable')) is not bool
            or ref.get('state') not in ('pending', 'complete')
            or date.fromisoformat(ref['run_date']).isoformat() != ref['run_date']):
        raise ValueError('invalid_validation_gap_comparison')
    return ref


def dated_baseline(day, known):
    applicable = known['as_of_date'] <= day
    as_of = min(known['as_of_date'], day)
    hashes = sorted(digest(key) for key in known['keys']) if applicable else []
    return {'gap_baseline': {'version': COMPARISON_VERSION, 'as_of_date': as_of, 'hashes': hashes},
            'baseline_applicable': applicable}


def dated_receipt(registered, intent):
    ref = validate_ref(registered['gap_report'])
    baseline = intent['gap_baseline']
    if (ref['run_date'] != intent['run_date']
            or ref['baseline_digest'] != baseline_digest(baseline['as_of_date'], baseline['hashes'])
            or ref['baseline_applicable'] != intent['baseline_applicable']):
        raise ValueError('invalid_validation_gap_comparison')
    return ref


def _step(original, call, write, until, max_pages=1, defer_if_runnable=False):
    path = f"/gap-reports/{original['id']}/advance?step={original['step']}"
    if max_pages > 1:
        path += f'&max_pages={max_pages}'
    if defer_if_runnable:
        path += '&defer_if_runnable=true'
    ref = validate_ref(call(write, path, {}, until=until, request_limit=90))
    if any(ref[k] != original[k] for k in ('id', 'run_date', 'baseline_digest', 'baseline_applicable')):
        raise ValueError('invalid_validation_gap_comparison')
    if ref.get('deferred') is True:
        if not defer_if_runnable or ref['state'] != 'pending' or ref['step'] != original['step']:
            raise ValueError('invalid_validation_gap_comparison')
    elif ref['step'] < original['step'] or (ref['step'] == original['step'] and ref['state'] != 'complete'):
        raise ValueError('invalid_validation_gap_comparison')
    return ref


def run_reports(*, refs, call, write, until, clock, out, token, compare, save, on_error,
                lanes=('signal_close','next_open'), max_steps=2000, max_pages=1, deferred_dates=(),
                defer_if_runnable=False):
    pending = deque(refs)
    completed = {}
    while pending and max_steps and until - clock() >= 45:
        original = pending.popleft()
        current = original
        max_steps -= 1
        try:
            ref = _step(validate_ref(original), call, write, until, max_pages, defer_if_runnable)
            current = ref
            if ref['state'] == 'pending':
                save(ref, None)
                # A complete receipt may reopen when its inputs changed during validation.
                if ref.get('deferred') is not True and ref['run_date'] not in deferred_dates:
                    pending.append(ref)
                continue
            report = ref['report']
            if (report.get('version') != COMPARISON_VERSION or report.get('market') != 'TW'
                    or report.get('scope') != 'validation' or report.get('baseline_digest') != ref['baseline_digest']
                    or any(report.get(k) != ref['run_date'] for k in ('requested_run_date','effective_run_date'))):
                raise ValueError('invalid_validation_gap_comparison')
            (out / ('readiness-' + ref['id'] + '.json')).write_text(diagnostic_json(report, token))
            alerts = {lane: compare(report['validation'][lane], ref['baseline_applicable']) for lane in lanes}
            save(ref, alerts)
            completed[ref['id']] = report
        except Exception as exc:
            on_error(current, exc)
    return completed


def acknowledge_uploaded(endpoint, token, directory, *, write=post):
    # The workflow calls this only after a successful artifact upload. Incomplete
    # runs and partial-lane reports must still be visible to a later resume.
    path = Path(directory) / 'jobs.json'
    if not path.exists():
        return
    checkpoint = json.loads(path.read_text())
    if checkpoint.get('status') not in ('failed', 'recorded_or_advanced'):
        return
    for key, ref in checkpoint.get('gap_reports', {}).items():
        delivered = set(ref.get('alerts', {})) == {'signal_close', 'next_open'}
        # An immutable receipt may record insufficient calendar evidence. Preserve
        # that failed diagnostic in the upload without poisoning future runs.
        delivered |= ref.get('delivery_snapshot') is True and ref.get('error', {}).get('code') == 'incomplete_validation_gap_comparison'
        if (ref.get('state') == 'complete' and delivered
                and re.fullmatch('[0-9a-f]{64}', key)
                and (path.parent / ('readiness-' + key + '.json')).is_file()):
            url = endpoint.rstrip('/') + '/internal/daily-radar/gap-reports/' + key + '/ack?step=' + str(ref['step'])
            def attempt(timeout):
                with request_deadline(timeout):
                    return write(url, token, {}, timeout=timeout)
            try:
                retry_transient_http(attempt, deadline=time.monotonic() + 15, request_limit=15)
            except HTTPError as exc:
                exc.close()
                raise
