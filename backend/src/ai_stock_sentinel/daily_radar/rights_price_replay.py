"""Reopen eligible corporate-action reviews while respecting recorded price dependencies."""
from calendar import monthrange
from datetime import date

from sqlalchemy import select

from ai_stock_sentinel.calibration import official_corporate_actions as actions
from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.calibration.research_prices import INDEX_URL, STOCK_URL, TPEX, TPEX_STOCK_PATH
from ai_stock_sentinel.db.models import RadarSourceSnapshot, RadarWorkItem
from ai_stock_sentinel.daily_radar.rights_terms import read_terms, supported_cash_issue_window
from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore, fingerprint
from ai_stock_sentinel.daily_radar.source_work import provider_gate_identity
from ai_stock_sentinel.daily_radar.work_queue import aware


def _recorded_cash_issue(db, result, symbol, signal, target):
    proofs = {p['request_hash']: p for p in result.get('source_observations', [])}

    def capture(provider, url, params):
        key = fingerprint({'provider': provider, 'url': url, 'params': params, 'parser_version': PARSER_VERSION})
        proof = proofs.get(key) or {}
        snapshot = db.get(RadarSourceSnapshot, proof['snapshot_id']) if proof.get('snapshot_id') else None
        if snapshot is None or snapshot.request_hash != key or snapshot.payload_hash != proof.get('snapshot_sha256'):
            raise ValueError('rights_report_not_in_review')
        return SourceSnapshotStore._read(snapshot)

    def twse_report(path, params):
        return capture('twse', twse.TWSE + path, params)

    def tpex_report(path, params):
        return capture('tpex', TPEX + path, params)

    def terms_for(event):
        day = date.fromisoformat(event['effective_date'])
        if symbol.endswith('.TW'):
            return read_terms(symbol, day, {'權/息': event['notice']}, None, twse_report)
        # The original collector requested each exchange report by window-clipped month.
        period = (max(signal, day.replace(day=1)), min(target, day.replace(day=monthrange(day.year, day.month)[1])))
        rows, receipt = actions._tpex_events(tpex_report, actions.TPEX_DISTRIBUTIONS, period,
            symbol.split('.')[0], '除權息日期', '代號', ['權/息'])
        matching = [r for d, r in rows if d == day and r['權/息'] == event['notice']]
        if len(matching) == 1:
            return read_terms(symbol, day, matching[0], receipt, None)

    try:
        return any(supported_cash_issue_window(
            row['outcome'].get('official_event_review', {}).get('events'), str(signal), str(target), terms_for,
        ) for row in result.get('after', []))
    except (ValueError, KeyError, TypeError):
        return False


MIXED_ISSUE_POLICY = "twse-mixed-paid-issue-v1"


def _mixed_issue_replay_due(db, scope, result):
    if (scope.get("mixed_issue_policy") == MIXED_ISSUE_POLICY or result.get("mixed_issue_policy") == MIXED_ISSUE_POLICY
            or not scope.get("symbol", "").endswith(".TW") or not result.get("source_observations")):
        return False
    signal, target = scope.get("signal_date"), scope.get("expected_target_date")
    for row in result.get("after", []):
        events = (row.get("outcome", {}).get("official_event_review") or {}).get("events") or []
        inside = [e for e in events if signal < e.get("effective_date", "") <= target]
        if not any(e.get("family") == "rights" and e.get("notice") == "權息" for e in inside):
            continue
        if any(e.get("start_date", e.get("effective_date", "")) <= target < e.get("effective_date", "") for e in events):
            continue
        if len({e["effective_date"] for e in inside}) != len(inside):
            continue
        if all(e.get("family") == "rights" and (e.get("notice") == "權息" or
               (e.get("notice") in {"息", "除息"} and isinstance(e.get("cash_dividend"), (int, float))
                and e["cash_dividend"] > 0)) for e in inside):
            return True
        if _recorded_cash_issue(db, result | {"after": [row]}, scope["symbol"], date.fromisoformat(signal), date.fromisoformat(target)):
            return True
    return False


def _price_retry_at(db, waits, symbol, signal, target, now):
    if not waits:
        return None
    first_month, last_month = signal.strftime('%Y%m'), target.strftime('%Y%m')
    captures = db.scalars(select(RadarWorkItem).where(
        RadarWorkItem.stage == 'source-capture', RadarWorkItem.work_key.in_(waits)))
    retry_times = []
    gates = set()
    for capture in captures:
        request = capture.scope['request']
        url, params = request.get('url'), request['params']
        month = params.get('date', '').replace('/', '')[:6]
        if not first_month <= month <= last_month:
            continue
        if (url == INDEX_URL or (url == STOCK_URL and symbol == f"{params.get('stockNo')}.TW")
                or (url == TPEX + TPEX_STOCK_PATH and symbol == f"{params.get('code')}.TWO")):
            # The broker checks the exact snapshot before reserving either row.
            # Its expiry and the capture's fetch deadline can differ.
            cached = SourceSnapshotStore.current_snapshot(db, request, now)
            if cached is not None:
                retry_times.append(now)
                continue
            deadline = capture.lease_expires_at if capture.state == "running" else capture.retry_at
            retry_times.append(aware(deadline) if deadline else now)
            # Older captures can predate the persisted gate dependency.
            gates.add(fingerprint(provider_gate_identity(request)))
    if not retry_times:
        return None
    # A cache miss is still subject to a live provider-wide cooldown.
    if gates:
        for gate in db.scalars(select(RadarWorkItem).where(RadarWorkItem.work_key.in_(gates),
                RadarWorkItem.stage == 'provider-gate', RadarWorkItem.state.in_(('running', 'waiting_provider')))):
            deadline = gate.lease_expires_at if gate.state == 'running' else gate.retry_at
            if deadline is not None:
                retry_times.append(aware(deadline))
    return max(now, *retry_times)


def reopen_reviewed_action(db, window, now):
    scope, result = window.scope, window.result or {}
    if not all(scope.get(k) for k in ('symbol', 'signal_date', 'expected_target_date')):
        return
    waits = result.get('source_dependencies') or {}
    mixed_issue = _mixed_issue_replay_due(db, scope, result)
    price_wait = window.lane == 'signal_close' and bool(waits) and not scope.get('rights_price_wait_replayed')
    if not mixed_issue and not price_wait:
        return
    symbol = scope['symbol']
    signal, target = map(date.fromisoformat, (scope['signal_date'], scope['expected_target_date']))
    retry_at = _price_retry_at(db, waits, symbol, signal, target, now)
    if not mixed_issue and (retry_at is None or not _recorded_cash_issue(db, result, symbol, signal, target)):
        return

    # Decide the retry time before taking one lock. A busy review stays parked.
    unconsumed = (RadarWorkItem.scope['mixed_issue_policy'].as_string().is_distinct_from(MIXED_ISSUE_POLICY)
                  if mixed_issue else RadarWorkItem.scope['rights_price_wait_replayed'].as_boolean().is_(None))
    locked = db.scalar(select(RadarWorkItem).where(
        RadarWorkItem.id == window.id, RadarWorkItem.state == 'needs_review',
        RadarWorkItem.reason == 'official_corporate_action_in_window',
        RadarWorkItem.attempt_count == window.attempt_count, unconsumed,
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if locked is None:
        return
    locked.scope = locked.scope | {'mixed_issue_policy': MIXED_ISSUE_POLICY}
    if retry_at is None:
        locked.state, locked.reason, locked.retry_at = 'pending', None, now
    else:
        locked.scope = locked.scope | {'rights_price_wait_replayed': True}
        locked.state, locked.reason, locked.retry_at = 'waiting_provider', 'validation_price_source_unavailable', retry_at
