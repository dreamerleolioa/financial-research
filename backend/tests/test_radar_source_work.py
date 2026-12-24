from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from urllib.error import HTTPError

import pytest
from sqlalchemy import select, func, update
from sqlalchemy.orm import Session

from test_radar_jobs import db as sqlite_db
from test_radar_job_postgres import pg_engine
from test_radar_work_postgres import setup_queue
from ai_stock_sentinel.daily_radar import source_work
from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore
from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
from ai_stock_sentinel.daily_radar.work_queue import LostLease, aware, database_now
from ai_stock_sentinel.db.models import RadarSourceSnapshot, RadarWorkItem


def enable(monkeypatch):
    monkeypatch.setenv('DAILY_RADAR_DURABLE_EXECUTION_ENABLED', 'true')


@pytest.fixture(params=['postgresql', 'sqlite'])
def source_engine(request):
    if request.param == 'sqlite':
        return request.getfixturevalue('sqlite_db').get_bind()
    engine = request.getfixturevalue('pg_engine')
    setup_queue(engine)
    return engine


def test_different_requests_on_same_provider_run_concurrently_without_gate_contention(source_engine, monkeypatch):
    enable(monkeypatch)
    entered, release = Event(), Event()
    common = dict(provider='twse', url='https://www.twse.com.tw/report')
    delays = []
    monkeypatch.setattr(source_work, 'sleep', delays.append)

    def fetch_first():
        assert source_engine.pool.checkedout() == 0
        entered.set()
        assert release.wait(timeout=10)
        return {'price': 100}

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(SourceSnapshotStore(source_engine).capture, **common,
                            params={'symbol': '2330.TW'}, fetch=fetch_first)
        try:
            assert entered.wait(timeout=10)
            second = SourceSnapshotStore(source_engine).capture(**common, params={'symbol': '6505.TW'},
                                                               fetch=lambda: {'price': 50})
            assert second[0] == {'price': 50}
            contender = SourceSnapshotStore(source_engine)
            for reuse in (False, True):
                with pytest.raises(SourceDependencyBusy) as busy:
                    contender.capture(**common, params={'symbol': '2330.TW'}, reuse=reuse,
                                      fetch=lambda: pytest.fail('duplicate fetch'))
                assert delays == ([0.5] * 4 if reuse else [])
            with Session(source_engine) as db:
                source = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'source-capture',
                                                               RadarWorkItem.state == 'running')).one()
                assert busy.value.keys == [source.work_key]
                assert busy.value.retry_at == aware(source.lease_expires_at)
                assert contender.dependencies == {source.work_key: busy.value.retry_at.isoformat()}
        finally:
            release.set()
        assert first.result(timeout=10)[0] == {'price': 100}

    with Session(source_engine) as db:
        snapshots = db.scalars(select(RadarSourceSnapshot)).all()
        assert len(snapshots) == 2
        assert {s.request['params']['symbol']: s.payload for s in snapshots} == {
            '2330.TW': {'price': 100}, '6505.TW': {'price': 50}}
        gate = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'provider-gate')).one()
        assert gate.state == 'ready' and gate.attempt_count == 0


def test_historical_source_work_expires_with_snapshot(source_engine, monkeypatch):
    enable(monkeypatch)
    with Session(source_engine) as db:
        now = database_now(db)
    store = SourceSnapshotStore(source_engine, clock=lambda: now)
    _, proof = store.capture(provider='twse', url='https://www.twse.com.tw/exchangeReport/STOCK_DAY',
                             params={'date': '20200101'}, fetch=lambda: {'price': 100})
    with Session(source_engine) as db:
        source = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'source-capture')).one()
        snapshot = db.get(RadarSourceSnapshot, proof['snapshot_id'])
        assert snapshot.expires_at - snapshot.captured_at == timedelta(hours=6)
        assert aware(source.retry_at) == aware(snapshot.expires_at) == datetime.fromisoformat(proof['expires_at'])


@pytest.mark.parametrize('outcome', ['success', 'timeout', 'rate_limit'])
def test_running_source_rechecks_without_connection_and_observes_backoff(source_engine, monkeypatch, outcome):
    enable(monkeypatch)
    entered, release = Event(), Event()
    request = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    delays = []

    def fetch():
        entered.set()
        assert release.wait(10)
        if outcome == 'timeout':
            raise TimeoutError('one request')
        if outcome == 'rate_limit':
            raise HTTPError(request['url'], 429, 'limited', {'Retry-After': '900'}, None)
        return {'price': 100}

    def wait_for_owner(seconds):
        assert source_engine.pool.checkedout() == 0
        delays.append(seconds)
        if len(delays) == 2:
            release.set()
            error = future.exception(timeout=10)
            if outcome == 'success':
                assert error is None
            else:
                assert isinstance(error, TimeoutError if outcome == 'timeout' else HTTPError)

    monkeypatch.setattr(source_work, 'sleep', wait_for_owner)
    contender = SourceSnapshotStore(source_engine)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(SourceSnapshotStore(source_engine).capture, **request, fetch=fetch)
        try:
            assert entered.wait(10)
            if outcome == 'success':
                result = contender.capture(**request, fetch=lambda: pytest.fail('duplicate fetch'))
                assert result == future.result(timeout=10)
                assert contender.seen == {result[1]['request_hash']: result[1]}
                assert not contender.dependencies and contender.captured_count == 0
            else:
                # The first attempt observes the transition. The next must not sleep at all.
                for _ in range(2):
                    with pytest.raises(SourceDependencyBusy) as busy:
                        contender.capture(**request, fetch=lambda: pytest.fail('retry during backoff'))
                    with Session(source_engine) as db:
                        rows = db.scalars(select(RadarWorkItem).where(RadarWorkItem.state == 'waiting_provider')
                                          .order_by(RadarWorkItem.stage)).all()
                        assert len(rows) == (2 if outcome == 'rate_limit' else 1)
                        assert busy.value.keys == [row.work_key for row in rows]
                        assert busy.value.retry_at == aware(rows[0].retry_at)
                        assert contender.dependencies == {r.work_key: aware(r.retry_at).isoformat() for r in rows}
            assert delays == [0.5, 0.5]
        finally:
            release.set()


def test_source_capture_backoff_resets_after_success_despite_high_attempt_count(source_engine, monkeypatch):
    enable(monkeypatch)
    from ai_stock_sentinel.daily_radar import source_work, work_queue
    with Session(source_engine) as db:
        now = database_now(db)
    monkeypatch.setattr(source_work, 'database_now', lambda db: now)
    monkeypatch.setattr(work_queue, 'database_now', lambda db, override=None: override or now)
    store = SourceSnapshotStore(source_engine, clock=lambda: now)
    common = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    source_query = select(RadarWorkItem).where(RadarWorkItem.stage == 'source-capture')

    def succeed():
        nonlocal now
        store.capture(**common, fetch=lambda: {'price': 100})
        now += store.ttl

    def fail():
        raise TimeoutError('one request')

    def check_failure(count, seconds):
        nonlocal now
        with pytest.raises(TimeoutError):
            store.capture(**common, fetch=fail)
        with Session(source_engine) as db:
            source = db.scalars(source_query).one()
            delay = (aware(source.retry_at) - aware(source.updated_at)).total_seconds()
            assert delay == pytest.approx(seconds, abs=1)
            assert source.result == {'consecutive_failures': count}
            now = aware(source.retry_at)

    for _ in range(10):
        succeed()
    with Session(source_engine) as db:
        assert db.scalars(source_query).one().attempt_count == 10
    check_failure(1, 60)
    check_failure(2, 120)
    succeed()
    with Session(source_engine) as db:
        assert db.scalars(source_query).one().result['consecutive_failures'] == 0
    check_failure(1, 60)


def test_live_legacy_gate_lease_blocks_until_expiry(source_engine, monkeypatch):
    enable(monkeypatch)
    common = dict(provider='twse', url='https://www.twse.com.tw/report')
    store = SourceSnapshotStore(source_engine)
    store.capture(**common, params={'symbol': '2330.TW'}, fetch=lambda: {'price': 100})
    gate_query = select(RadarWorkItem).where(RadarWorkItem.stage == 'provider-gate')
    with Session(source_engine) as db, db.begin():
        gate = db.scalars(gate_query).one()
        expires = database_now(db) + timedelta(minutes=2)
        gate.state, gate.lease_token, gate.lease_expires_at = 'running', 'legacy', expires
    with pytest.raises(SourceDependencyBusy) as busy:
        store.capture(**common, params={'symbol': '6505.TW'}, fetch=lambda: pytest.fail('legacy lease ignored'))
    with Session(source_engine) as db, db.begin():
        gate = db.scalars(gate_query).one()
        source = db.scalars(select(RadarWorkItem).where(
            RadarWorkItem.stage == 'source-capture',
            RadarWorkItem.scope['request']['params']['symbol'].as_string() == '6505.TW')).one()
        assert busy.value.keys == [gate.work_key, source.work_key]
        assert busy.value.retry_at == expires
        gate.lease_expires_at = database_now(db) - timedelta(seconds=1)
    store.capture(**common, params={'symbol': '6505.TW'}, fetch=lambda: {'price': 50})
    with Session(source_engine) as db:
        gate = db.scalars(gate_query).one()
        assert gate.state == 'ready' and gate.lease_token is None and gate.lease_expires_at is None


def test_expired_source_failure_cannot_close_provider_gate(source_engine, monkeypatch):
    enable(monkeypatch)
    common = dict(provider='twse', url='https://www.twse.com.tw/report', params={})

    def stale_fetch():
        with Session(source_engine) as db, db.begin():
            db.execute(update(RadarWorkItem).where(RadarWorkItem.stage == 'source-capture').values(
                lease_expires_at=database_now(db) - timedelta(seconds=1)))
        raise HTTPError(common['url'], 429, 'limited', {'Retry-After': '900'}, None)

    with pytest.raises(LostLease):
        SourceSnapshotStore(source_engine).capture(**common, fetch=stale_fetch)
    with Session(source_engine) as db:
        gate = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'provider-gate')).one()
        assert gate.state == 'ready' and gate.reason is None
        assert aware(gate.retry_at) <= database_now(db)


@pytest.mark.parametrize('late_result', ['success', 'timeout', 'shorter_limit'])
def test_inflight_result_preserves_longer_provider_cooldown(source_engine, monkeypatch, late_result):
    enable(monkeypatch)
    url = 'https://www.twse.com.tw/report'
    gate_query = select(RadarWorkItem).where(RadarWorkItem.stage == 'provider-gate')

    def capture(symbol, fetch):
        return SourceSnapshotStore(source_engine).capture(provider='twse', url=url,
                                                          params={'symbol': symbol}, fetch=fetch)

    def long_limit():
        raise HTTPError(url, 429, 'limited', {'Retry-After': '900'}, None)

    def late_fetch():
        nonlocal cooldown
        with pytest.raises(HTTPError):
            capture('6505.TW', long_limit)
        with Session(source_engine) as db:
            gate = db.scalars(gate_query).one()
            cooldown = aware(gate.retry_at)
            assert gate.state == 'waiting_provider'
        if late_result == 'timeout':
            raise TimeoutError('one request')
        if late_result == 'shorter_limit':
            raise HTTPError(url, 429, 'limited', {'Retry-After': '60'}, None)
        return {'price': 100}

    cooldown = None
    if late_result == 'success':
        assert capture('2330.TW', late_fetch)[0] == {'price': 100}
    else:
        with pytest.raises(TimeoutError if late_result == 'timeout' else HTTPError):
            capture('2330.TW', late_fetch)
    with pytest.raises(SourceDependencyBusy) as busy:
        capture('1101.TW', lambda: pytest.fail('cooldown ignored'))
    with Session(source_engine) as db:
        gate = db.scalars(gate_query).one()
        assert gate.state == 'waiting_provider'
        source = db.scalars(select(RadarWorkItem).where(
            RadarWorkItem.stage == 'source-capture',
            RadarWorkItem.scope['request']['params']['symbol'].as_string() == '1101.TW')).one()
        assert busy.value.keys == [gate.work_key, source.work_key]
        assert busy.value.retry_at == aware(gate.retry_at) == cooldown


def test_shared_source_has_one_fetch_and_no_checked_out_connection(pg_engine, monkeypatch):
    setup_queue(pg_engine); enable(monkeypatch)
    entered, release = Event(), Event()
    def fetch():
        assert pg_engine.pool.checkedout() == 0
        entered.set()
        assert release.wait(timeout=10)
        return {'price': 100}
    kwargs = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lambda: SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=fetch))
        assert entered.wait(timeout=10)
        try:
            with pytest.raises(SourceDependencyBusy):
                SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=lambda: pytest.fail('duplicate fetch'))
        finally:
            release.set()
        first = future.result(timeout=10)
    again = SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=lambda: pytest.fail('cached fetch'))
    assert first == again


@pytest.mark.parametrize('stage', ['source-capture', 'provider-gate'])
def test_skipped_source_lock_reuses_snapshot_after_commit(source_engine, monkeypatch, stage):
    enable(monkeypatch)
    request = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    owner = SourceSnapshotStore(source_engine)
    owner.capture(**request, fetch=lambda: {'price': 100})
    entered, release = Event(), Event()

    if source_engine.dialect.name == 'sqlite':
        # SQLite ignores FOR UPDATE. Simulate only the skipped re-read of the locked row.
        scalar = Session.scalar

        def skip_locked(db, statement, *args, **kwargs):
            row = scalar(db, statement, *args, **kwargs)
            if (isinstance(row, RadarWorkItem) and row.stage == stage
                    and statement.get_execution_options().get('populate_existing')):
                return None
            return row

        monkeypatch.setattr(Session, 'scalar', skip_locked)

    def wait_for_commit(seconds):
        assert seconds == 0.5
        assert source_engine.pool.checkedout() == 1  # Only the lock owner.
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(source_work, 'sleep', wait_for_commit)
    with ThreadPoolExecutor(1) as pool, Session(source_engine) as db:
        db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == stage).with_for_update())
        original = db.scalars(select(RadarSourceSnapshot)).one()
        now = aware(original.expires_at)
        contender = SourceSnapshotStore(source_engine, clock=lambda: now)
        future = pool.submit(contender.capture, **request, fetch=lambda: pytest.fail('duplicate fetch'))
        try:
            assert entered.wait(10)
            owner.clock = lambda: now
            result = owner.record(original.request, {'price': 101}, db=db)
            db.commit()
        finally:
            release.set()
        assert future.result(timeout=10) == result
        assert not contender.dependencies


def test_429_honors_retry_after_and_does_not_become_empty_data(pg_engine, monkeypatch):
    setup_queue(pg_engine); enable(monkeypatch)
    kwargs = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    def fail():
        raise HTTPError(kwargs['url'], 429, 'rate limited', {'Retry-After': '900'}, None)
    with pytest.raises(HTTPError):
        SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=fail)
    with Session(pg_engine) as db:
        now = database_now(db)
        rows = list(db.scalars(select(RadarWorkItem)))
        assert all(row.state == 'waiting_provider' for row in rows)
        assert all(row.retry_at >= now + timedelta(seconds=895) for row in rows)
        assert db.scalar(select(func.count()).select_from(RadarSourceSnapshot)) == 0
    with pytest.raises(SourceDependencyBusy):
        SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=lambda: pytest.fail('cooldown ignored'))


def test_empty_forward_symbol_preserves_snapshots_and_flushed_caller_write(pg_engine, monkeypatch):
    from datetime import date
    from ai_stock_sentinel.calibration.price_provider import ForwardPriceUnavailableError
    from ai_stock_sentinel.daily_radar.durable_providers import CachedForwardPrices
    from ai_stock_sentinel.db.models import DailyRadarRun
    setup_queue(pg_engine); enable(monkeypatch)
    day = date(2026, 11, 11)
    calls = []

    class Prices:
        def fetch(self, symbols, **kwargs):
            calls.extend(symbols)
            return {s: [{'date': str(day), 'close': 100}] for s in symbols if s != '8183.TWO'}

    with Session(pg_engine) as caller:
        row = DailyRadarRun(run_date=day, market='TW', status='completed')
        caller.add(row); caller.flush()
        run_id = row.id
        assert not (caller.new or caller.dirty)
        provider = CachedForwardPrices(caller, store=SourceSnapshotStore(pg_engine), provider=Prices())
        with pytest.raises(ForwardPriceUnavailableError) as error:
            provider.fetch(['1101.TW', '8183.TWO', '9904.TW'], start_date=day, end_date=day)
        assert error.value.symbols == ('8183.TWO',)
        # Radar resumes the remaining symbols; prior captures are read, never
        # fetched again or rolled back with the caller's flushed domain write.
        result = provider.fetch(['1101.TW', '9904.TW'], start_date=day, end_date=day)
        assert set(result) == {'1101.TW', '9904.TW'}
        caller.commit()
    assert calls == ['1101.TW', '8183.TWO', '9904.TW']
    with Session(pg_engine) as db:
        assert db.get(DailyRadarRun, run_id) is not None
        snapshots = list(db.scalars(select(RadarSourceSnapshot)))
        assert {row.request['params']['symbol'] for row in snapshots} == {'1101.TW', '9904.TW'}
        assert len(snapshots) == 2
        source = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'source-capture',
            RadarWorkItem.scope['request']['params']['symbol'].astext == '8183.TWO'))
        assert source.state == 'waiting_provider'
        gates = list(db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'provider-gate')))
        assert len(gates) == 1
        assert gates[0].state == 'ready'


def test_expired_source_response_cannot_replace_the_new_capture(pg_engine, monkeypatch):
    setup_queue(pg_engine); enable(monkeypatch)
    entered, release = Event(), Event()
    kwargs = dict(provider='twse', url='https://www.twse.com.tw/report', params={})
    def old_fetch():
        entered.set()
        assert release.wait(timeout=10)
        return {'price': 100}
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(lambda: SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=old_fetch))
        assert entered.wait(timeout=10)
        with Session(pg_engine) as db, db.begin():
            past = database_now(db) - timedelta(seconds=1)
            db.execute(update(RadarWorkItem).where(RadarWorkItem.state == 'running').values(lease_expires_at=past))
        new = SourceSnapshotStore(pg_engine).capture(**kwargs, fetch=lambda: {'price': 101})
        release.set()
        with pytest.raises(LostLease):
            old.result(timeout=10)
    with Session(pg_engine) as db:
        assert db.scalar(select(func.count()).select_from(RadarSourceSnapshot)) == 1
        assert db.get(RadarSourceSnapshot, new[1]['snapshot_id']).payload == {'price': 101}


def test_legacy_snapshot_acceptance_creates_a_source_lock_before_new_capture(pg_engine,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from threading import Event
    from ai_stock_sentinel.daily_radar.work_executor import fence_sources
    from ai_stock_sentinel.daily_radar import source_work
    from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_radar_evidence_postgres import prepare
    prepare(pg_engine,full=True)
    old=SourceSnapshotStore(pg_engine)
    params={'symbol':'2330.TW','start_date':'2026-06-01','end_date':'2026-06-08','auto_adjust':False,'actions':True}
    request=old._sdk_request('research-unadjusted-history',params)
    old.record(request,{'rows':[{'date':'2026-06-01','close':100}]})
    key=fingerprint({'kind':'source_capture','request_hash':fingerprint(request)})
    with Session(pg_engine) as db:
        assert db.scalar(select(RadarWorkItem).where(RadarWorkItem.work_key==key)) is None
        fence_sources(db,old)
        assert db.scalar(select(RadarWorkItem).where(RadarWorkItem.work_key==key)) is not None
        monkeypatch.setenv('DAILY_RADAR_DURABLE_EXECUTION_ENABLED','true')
        entered=Event();real=source_work.ensure_work
        def ensure(*args,**kwargs):
            if kwargs['identity'].get('kind')=='source_capture':entered.set()
            return real(*args,**kwargs)
        monkeypatch.setattr(source_work,'ensure_work',ensure)
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(lambda:SourceSnapshotStore(pg_engine).capture_sdk(operation='research-unadjusted-history',params=params,
                fetch=lambda:{'rows':[{'date':'2026-06-01','close':101}]},reuse=False))
            assert entered.wait(5)
            with pytest.raises(TimeoutError):future.result(timeout=.1)
            db.commit()
            _,proof=future.result(timeout=10)
            assert proof['snapshot_sha256']!=next(iter(old.seen.values()))['snapshot_sha256']
