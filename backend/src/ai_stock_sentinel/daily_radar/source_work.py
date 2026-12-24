"""Share source request ownership/backoff without holding DB connections over HTTP."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from time import sleep
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ai_stock_sentinel.db.models import RadarWorkItem
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.work_queue import (
    aware, claim_work, database_now, ensure_work, fence, finish_work, retry_delay,
)

SOURCE_LEASE_SECONDS = 120
SOURCE_WAIT_POLLS, SOURCE_WAIT_SECONDS = 4, 0.5


class SourceDependencyBusy(ValueError):
    def __init__(self, keys, retry_at):
        super().__init__("research_source_dependency_waiting")
        self.keys, self.retry_at = keys, retry_at
        self.retryable = True


def _provider_group(request):
    if request.get('operation') in {'background-chip-context', 'avwap-history'}:
        return 'provider-chain-finmind'
    host = urlsplit(request["url"]).hostname if "url" in request else "query1.finance.yahoo.com"
    return "yahoo" if host.endswith(".yahoo.com") else "twse" if host.endswith(".twse.com.tw") else "tpex"


def provider_gate_identity(request):
    return {"kind": "provider_gate", "provider": _provider_group(request)}


def _retry_after(exc, now):
    headers = getattr(getattr(exc, "response", None), "headers", None) or getattr(exc, "headers", None) or {}
    value = getattr(exc, "retry_after", None) or headers.get("Retry-After")
    if value is None:
        return 0
    try:
        seconds = int(value)
    except (ValueError, TypeError):
        try:
            seconds = ceil((parsedate_to_datetime(str(value)).astimezone(timezone.utc) - now).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, seconds)


def _provider_backoff(exc, now):
    """Only an explicit provider-wide limit closes the shared gate."""
    from yfinance.exceptions import YFRateLimitError
    status = (getattr(getattr(exc, 'response', None), 'status_code', None) or getattr(exc, 'http_status', None)
              or getattr(exc, 'code', None))
    return status == 429 or isinstance(exc, YFRateLimitError) or _retry_after(exc, now) > 0


def _reserve(store, request, *, reuse=True):
    request_hash = fingerprint(request)
    with Session(store.bind, expire_on_commit=False) as db, db.begin():
        now = database_now(db)
        identity = provider_gate_identity(request)
        provider = {"provider": identity["provider"]}
        gate = ensure_work(db, identity=identity, stage="provider-gate", lane="source", run_date=None,
            scope=provider, input_revision=fingerprint(provider), state="ready", retry_at=now)
        source = ensure_work(db, identity={"kind": "source_capture", "request_hash": request_hash},
            stage="source-capture", lane="source", run_date=None, scope={"request": request},
            input_revision=request_hash, retry_at=now, dependencies=[gate.work_key])
        watch = [gate.work_key, source.work_key]
        # Reserve and finish both acquire the gate before the individual source.
        locked_gate = db.scalar(select(RadarWorkItem).where(RadarWorkItem.id == gate.id)
            .with_for_update(read=True, skip_locked=True).execution_options(populate_existing=True))
        if locked_gate is None:
            return None, watch, now + timedelta(seconds=10), watch
        if gate.state in {"waiting_provider", "running"}:
            deadline = gate.lease_expires_at if gate.state == "running" else gate.retry_at
            if deadline is not None and aware(deadline) > now:
                return None, watch, aware(deadline), None

        locked_source = db.scalar(select(RadarWorkItem).where(RadarWorkItem.id == source.id)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
        if locked_source is None:
            return None, [source.work_key], now + timedelta(seconds=10), watch
        if source.state == "ready" and (not reuse or (source.retry_at is not None and aware(source.retry_at) <= now)):
            # Only a ready source uses retry_at as its cache expiry. A forced fetch is due now.
            source.state, source.retry_at = "pending", now
            db.flush()
        claim = claim_work(db, work_id=source.id, lease_seconds=SOURCE_LEASE_SECONDS)
        if claim is None:
            deadline = source.lease_expires_at if source.state == "running" else source.retry_at
            retry_at = aware(deadline) if deadline else now + timedelta(minutes=1)
            return None, [source.work_key], retry_at, watch if source.state == "running" else None
        return (gate.id, claim), [], None, None


def _active_backoff(store, watch):
    with Session(store.bind) as db:
        waits = dict(db.execute(select(RadarWorkItem.work_key, RadarWorkItem.retry_at).where(
            RadarWorkItem.work_key.in_(watch), RadarWorkItem.state == "waiting_provider",
            RadarWorkItem.retry_at > database_now(db))).all())
    for key in watch:  # A provider gate takes precedence over the individual source.
        if key in waits:
            return (watch if key == watch[0] else [key]), aware(waits[key])


def _lock_expired_gate(db, gate_id, now):
    return db.scalar(select(RadarWorkItem).where(RadarWorkItem.id == gate_id, RadarWorkItem.state != "ready",
        or_(RadarWorkItem.retry_at.is_(None), RadarWorkItem.retry_at <= now),
        or_(RadarWorkItem.state != "running", RadarWorkItem.lease_expires_at <= now))
        .with_for_update(skip_locked=True))


def _reopen_gate(gate, now):
    if gate is not None:
        gate.state, gate.reason, gate.retry_at = "ready", None, now
        gate.lease_token = gate.lease_expires_at = None
        gate.updated_at = now


def capture_source(store, *, request, fetch, reuse=True):
    reservation, keys, retry_at, watch = _reserve(store, request, reuse=reuse)
    if reservation is None:
        # Recheck immediately, then wait only on contention, outside any DB session.
        polls = SOURCE_WAIT_POLLS if reuse and watch else 0
        for attempt in range(polls + 1):
            if attempt:
                sleep(SOURCE_WAIT_SECONDS)
            if reuse and (cached := store._lookup(request)) is not None:
                return cached
            if polls and (backoff := _active_backoff(store, watch)):
                keys, retry_at = backoff
                break
        store.dependencies.update({key: retry_at.isoformat() for key in keys})
        raise SourceDependencyBusy(keys, retry_at)
    gate_id, source_claim = reservation
    try:
        payload = fetch()
        store.encode_payload(payload)
    except Exception as exc:
        with Session(store.bind) as db, db.begin():
            now = database_now(db)
            provider_backoff = _provider_backoff(exc, now)
            gate = (db.scalar(select(RadarWorkItem).where(RadarWorkItem.id == gate_id).with_for_update())
                    if provider_backoff else _lock_expired_gate(db, gate_id, now))
            row = fence(db, source_claim)
            now = database_now(db)
            consecutive_failures = int((row.result or {}).get("consecutive_failures", 0)) + 1
            delay = retry_delay(consecutive_failures, retry_after=_retry_after(exc, now))
            try:
                retry_at = now + timedelta(seconds=delay)
            except OverflowError:
                # Leave room for database/session timezone conversion.
                retry_at = datetime(9999, 12, 30, tzinfo=timezone.utc)
            waits = {row.work_key: retry_at.isoformat()}
            if provider_backoff:
                gate.state, gate.reason = "waiting_provider", type(exc).__name__
                gate.retry_at = max(aware(gate.retry_at), retry_at) if gate.retry_at else retry_at
                gate.lease_token = gate.lease_expires_at = None
                gate.updated_at = now
                waits[gate.work_key] = gate.retry_at.isoformat()
            else:
                _reopen_gate(gate, now)
            finish_work(db, source_claim, state="waiting_provider", reason=type(exc).__name__,
                        result={"consecutive_failures": consecutive_failures}, retry_at=retry_at)
        store.dependencies.update(waits)
        raise
    with Session(store.bind) as db, db.begin():
        now = database_now(db)
        gate = _lock_expired_gate(db, gate_id, now)
        fence(db, source_claim)
        _reopen_gate(gate, now)
        result = store.record(request, payload, db=db)
        finish_work(db, source_claim, state="ready", result={"source": result[1], "consecutive_failures": 0},
                    retry_at=aware(datetime.fromisoformat(result[1]["expires_at"])))
    store.remember(result)
    return result
