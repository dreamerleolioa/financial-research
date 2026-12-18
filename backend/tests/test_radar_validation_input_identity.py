from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ai_stock_sentinel.daily_radar import jobs, validation_execution, validation_inputs
from ai_stock_sentinel.daily_radar.forward_validation import (
    FORWARD_VALIDATION_VERSION, forward_validation_candidates_from_runs,
    persisted_forward_validation_outcomes,
)
from ai_stock_sentinel.daily_radar.history_repair import result_snapshot
from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_EVIDENCE, VERSION as PRICE_VERSION, verify_price_lock
from ai_stock_sentinel.daily_radar.readiness import (
    classify_window, inventory_items, recovery_action, validation_candidate_revision, validation_inventory,
)
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.validation_inputs import UNVERIFIED, bind_validation_input, validation_inputs_match
from ai_stock_sentinel.daily_radar.validation_read import read_observation_validation
from ai_stock_sentinel.daily_radar.window_identity import identity
from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
from ai_stock_sentinel.daily_radar.work_queue import LostLease, claim_work, finish_work
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult, DailyRadarPreparedRun, RadarWorkItem
from radar_calendar_support import calendar
from test_radar_jobs import db
from test_radar_window_replanning import setup, active, DAY, NOW
from test_daily_radar_validation_read import add_candidate, add_result, add_run


def proof(candidate):
    return {'version': 'radar-validation-input-v1',
            'candidate_revision': validation_candidate_revision(candidate)}


def signal_proof(candidate):
    core = {k: v for k, v in candidate.items() if k != 'observation_origin'}
    return proof(candidate) | {'core_revision': validation_candidate_revision(core),
                               'observation_origin': dict(candidate['observation_origin'])}


def saved(db, *, verified=True):
    candidate, job = setup(db)
    add_result(db, candidate)
    row = db.scalar(select(DailyRadarForwardValidationResult))
    snapshot = forward_validation_candidates_from_runs(db, market='TW', end_date=DAY)[0]
    if verified:
        row.outcome = dict(row.outcome) | {'validation_input': proof(snapshot)}
    else:
        row.outcome = {k: v for k, v in row.outcome.items() if k != 'validation_input'}
    db.commit()
    jobs.reconcile_job(db, job.id, now=NOW+timedelta(minutes=51), audit=True)
    return candidate, job, row


def test_changed_inputs_do_not_certify_a_new_work_with_an_old_result(db):
    candidate, job, row = saved(db)
    assert active(db, job) == []
    old = db.scalar(select(RadarWorkItem.id).where(RadarWorkItem.stage == 'window'))
    candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 110}}
    db.commit()
    jobs.reconcile_job(db, job.id, now=NOW+timedelta(minutes=52), audit=True)
    current = active(db, job)[0]
    assert current.id != old
    assert current.state == 'needs_review'
    assert current.reason == 'validation_input_unverified'
    assert validation_inventory(db, as_of_date=DAY)['signal_close']['ready'] is False
    assert job.scope['intent_complete'] is False
    assert row.status == 'validated' and row.outcome['forward_return_pct'] == 2


def test_legacy_return_without_input_proof_is_not_ready_or_public_performance(db):
    _, job, row = saved(db, verified=False)
    assert active(db, job)[0].state == 'needs_review'
    report = read_observation_validation(db, market='TW', as_of_date=DAY, lookback_days=365)
    group = report.cohorts[0].windows['5']['all_selected']
    assert group.coverage_complete is False
    assert group.evaluated_observation_count == 0
    assert row.status == 'validated' and 'validation_input' not in row.outcome


def test_matching_input_proof_is_ready_and_display_changes_keep_identity(db):
    candidate, job, _ = saved(db)
    old = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'window'))
    assert active(db, job) == [] and old.state == 'ready'
    candidate.name = '顯示名稱修正'
    db.commit(); jobs.reconcile_job(db, job.id, now=NOW+timedelta(minutes=52), audit=True)
    assert active(db, job) == []
    assert db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == 'window')).all() == [old]
    assert validation_inventory(db, as_of_date=DAY)['signal_close']['ready'] is True


@pytest.mark.parametrize('version', [FORWARD_VALIDATION_VERSION, 'daily-radar-next-open-price-v2'])
def test_persisted_read_rejects_mismatched_input_proof_for_both_bases(db, version):
    candidate, _, row = saved(db)
    row.validation_version = version
    row.outcome = dict(row.outcome) | {'validation_input': {'version': 'radar-validation-input-v1', 'candidate_revision': '0'*64}}
    db.commit()
    candidates = forward_validation_candidates_from_runs(db, market='TW', end_date=DAY)
    result = persisted_forward_validation_outcomes(db, candidates, windows=[5], as_of_date=DAY, validation_version=version)[0]
    assert result['status'] == 'skipped'
    assert result['skip_reason'] == 'validation_input_unverified'
    assert row.status == 'validated'


@pytest.mark.parametrize('basis', ['signal_close', 'next_open'])
def test_both_evaluators_bind_all_five_complete_windows(basis):
    from ai_stock_sentinel.daily_radar.forward_validation import build_forward_validation_report
    from ai_stock_sentinel.daily_radar.research_validation import evaluate_research_window
    from test_daily_radar_research_validation import price
    candidate = {'candidate_id': 1, 'symbol': '2330.TW', 'record_date': '2026-06-01',
        'data_dates': {'ohlcv': '2026-06-01'}, 'input_snapshot': {'ohlcv': {'close': 100}}}
    days = [date(2026, 6, 1)+timedelta(days=i) for i in range(95)
        if (date(2026, 6, 1)+timedelta(days=i)).weekday() < 5]
    prices = [price(str(d), open_=100+i, close=100+i) for i,d in enumerate(days)]
    if basis == 'signal_close':
        rows = build_forward_validation_report([candidate], price_series_by_symbol={'2330.TW': prices},
            benchmark_prices=prices, market='TW', sample_source='unit', as_of_date=days[-1],
            windows=[5,10,20,40,60], trading_calendar=days).outcomes
    else:
        rows = [evaluate_research_window(candidate, price_series=prices, benchmark_prices=prices,
            window_days=w, as_of_date=days[-1], benchmark_symbol='TAIEX', trading_calendar=days)
            for w in (5,10,20,40,60)]
    assert {r['window_days'] for r in rows} == {5,10,20,40,60}
    expected = proof(candidate)
    expected['core_revision'] = validation_candidate_revision(candidate)  # No origin on this fixture.
    assert all(r['status'] == 'validated' and r['outcome']['validation_input'] == expected for r in rows)
    assert all(r['outcome']['validation_window'] == identity(days[0], days[1:1+r['window_days']], basis) for r in rows)


def test_writer_keeps_collected_revision_and_never_stamps_current_inputs(db):
    from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    candidate, _ = setup(db)
    evaluated = forward_validation_candidates_from_runs(db, market='TW', end_date=DAY)[0]
    result = bind_validation_input(evaluated, {'candidate_id': candidate.id, 'symbol': candidate.symbol,
        'signal_date': '2026-06-01', 'window_days': 5, 'validation_version': FORWARD_VALIDATION_VERSION,
        'benchmark_symbol': 'TAIEX', 'evaluation_as_of_date': str(DAY), 'target_date': str(DAY),
        'status': 'validated', 'skip_reason': None, 'outcome': {'forward_return_pct': 2}})
    candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 110}}
    db.commit()
    upsert_forward_validation_results(db, [result]); db.commit()
    stored = db.scalar(select(DailyRadarForwardValidationResult))
    assert stored.outcome['validation_input'] == signal_proof(evaluated)
    current = forward_validation_candidates_from_runs(db, market='TW', end_date=DAY)
    assert stored.outcome['validation_input'] != signal_proof(current[0])
    row = persisted_forward_validation_outcomes(db, current, windows=[5], as_of_date=DAY)[0]
    assert row['skip_reason'] == 'validation_input_unverified'


def test_public_read_never_materializes_unrelated_audit_snapshots(db):
    from test_daily_radar_validation_read import add_candidate
    candidate, _, _ = saved(db)
    audit = add_candidate(db, candidate.run, '2317.TW', status='shadow')
    audit.shadow_cohort = 'eligibility_audit'
    # Public reads have no contract with audit-only payloads. Materializing this
    # unrelated row would fail normalization (and scale with the entire pool).
    audit.bucket_scores = 'not a public score mapping'
    db.commit()
    report = read_observation_validation(db, market='TW', as_of_date=DAY, lookback_days=365)
    assert len(report.cohorts) == 1


def shifted_window(basis, *, symbol='2316.TW', legacy=False):
    cal = calendar(date(2026, 12, 3), date(2026, 12, 10))
    signal, *sessions = cal.sessions
    original = {'candidate_id': 11, 'symbol': symbol, 'record_date': str(signal),
        'selection_status': 'selected', 'observation_score': 85,
        'input_snapshot': {'ohlcv': {'close': 100}, 'indicators': {'ma20': 98, 'support_level': 97},
                           'versions': {'rule_version': 'r1'}},
        'observation_origin': {'candidate_id': 11, 'first_seen_date': str(signal), 'scope': 'available_public_history'}}
    payload = {'validation_window': identity(signal, sessions, basis), 'forward_return_pct': 2}
    if basis == 'next_open':
        payload.update(return_basis=basis, price_basis='unadjusted_price')
    else:
        payload['observation_diagnostic'] = {'status': 'unconfirmed', 'first_seen_date': str(signal),
            'version': 'daily-radar-observation-v1', 'origin_scope': 'available_public_history'}
    row = bind_validation_input(original, {'candidate_id': 11, 'signal_date': str(signal),
        'validation_version': RESEARCH_VALIDATION_VERSION if basis == 'next_open' else FORWARD_VALIDATION_VERSION,
        'status': 'validated', 'window_days': 5, 'target_date': str(sessions[-1]), 'outcome': payload})
    if legacy:
        row['outcome']['validation_input'] = proof(original)
    current = original | {'observation_origin': {'candidate_id': 27, 'first_seen_date': '2026-12-01',
                                                 'scope': 'available_public_history'}}
    return current, row, dict(basis=basis, window=5, as_of_date=sessions[-1], calendar=cal)


def test_new_next_open_keeps_full_proof_and_matches_even_after_multiple_origin_changes():
    current, row, options = shifted_window('next_open')
    core = validation_candidate_revision({k: v for k, v in current.items() if k != 'observation_origin'})
    saved = row['outcome']['validation_input']
    assert saved['core_revision'] == core != saved['candidate_revision']
    assert validation_inputs_match(current, row, revisions={})
    # A freshly bound repeat has never been first. Legacy first-day reconstruction cannot prove this case.
    rebound = bind_validation_input(current, row)
    earlier = current | {'observation_origin': dict(current['observation_origin'], first_seen_date='2026-11-30')}
    assert validation_inputs_match(earlier, rebound)
    assert classify_window(earlier, rebound, **options) == ('validated', None, options['as_of_date'])


@pytest.mark.parametrize('symbol,revision', [
    ('2316.TW', 'bb77bd81eb4e37177b0a16101bc8d9fa329d0b995b81ffda026e52fccd04655d'),
    ('6112.TW', '465a9f7d3d79919f59eda7de01721b5d8addba5d1ff1309ce4a827dab52c5750'),
])
def test_legacy_next_open_accepts_only_proven_first_to_repeat_without_rewriting(symbol, revision):
    current, row, options = shifted_window('next_open', symbol=symbol, legacy=True)
    # Frozen v1 digests for these synthetic snapshots, independent of the new writer.
    assert row['outcome']['validation_input'] == {'version': 'radar-validation-input-v1', 'candidate_revision': revision}
    before = deepcopy(row)
    assert validation_inputs_match(current, row, revisions={})
    assert classify_window(current, row, **options) == ('validated', None, options['as_of_date'])
    assert row == before


def test_shifted_signal_requires_rebinding_and_an_intact_original_diagnostic_and_window():
    current, row, options = shifted_window('signal_close')
    assert not validation_inputs_match(current, row)
    assert classify_window(current, row, **options) == (
        'missing_diagnostic', 'observation_origin_shifted', options['as_of_date'])
    assert recovery_action('observation_origin_shifted') == 'repair_diagnostic'
    wrong_target = row | {'target_date': '2026-12-09'}
    assert classify_window(current, wrong_target, **options)[:2] == ('invalid_window', 'calendar_window_mismatch')
    for field, value in [('first_seen_date', '2026-12-02'), ('origin_scope', 'unverified')]:
        damaged = deepcopy(row)
        damaged['outcome']['observation_diagnostic'][field] = value
        assert classify_window(current, damaged, **options)[:2] == ('input_unverified', UNVERIFIED)
    row['outcome']['validation_window']['sessions_sha256'] = '0'*64
    assert classify_window(current, row, **options)[:2] == ('invalid_window', 'calendar_window_mismatch')


def test_earlier_public_date_alone_is_a_repeat_before_and_after_signal_rebinding():
    current, row, options = shifted_window('signal_close')
    current['observation_origin']['candidate_id'] = current['candidate_id']
    assert classify_window(current, row, **options)[:2] == ('missing_diagnostic', 'observation_origin_shifted')
    row['outcome']['observation_diagnostic'].update(status='not_first_observation', first_seen_date='2026-12-01')
    assert classify_window(current, bind_validation_input(current, row), **options)[:2] == ('validated', None)


@pytest.mark.parametrize('defect', ['later', 'close', 'ma20', 'core', 'missing_origin', 'origin_id', 'scope', 'date'])
def test_signal_repeat_rejects_later_origins_changed_inputs_and_broken_proofs(defect):
    current, row, options = shifted_window('signal_close')
    row['outcome']['observation_diagnostic'].update(status='not_first_observation', first_seen_date='2026-12-01')
    row = bind_validation_input(current, row)
    saved = row['outcome']['validation_input']
    current['observation_origin'].update(first_seen_date='2026-11-30', candidate_id=33)
    assert saved['observation_origin']['first_seen_date'] == '2026-12-01'
    assert not validation_inputs_match(current, row)
    assert classify_window(current, row, **options)[:2] == ('missing_diagnostic', 'observation_origin_shifted')
    if defect == 'later':
        current['observation_origin']['first_seen_date'] = '2026-12-02'
    elif defect == 'close':
        current['input_snapshot']['ohlcv']['close'] += 1
    elif defect == 'ma20':
        current['input_snapshot']['indicators']['ma20'] += 1
    elif defect == 'core':
        saved['core_revision'] = '0' * 64
    elif defect == 'missing_origin':
        del saved['observation_origin']
    elif defect == 'origin_id':
        saved['observation_origin']['candidate_id'] += 1
    elif defect == 'scope':
        saved['observation_origin']['scope'] = 'unknown'
    else:
        row['outcome']['observation_diagnostic']['first_seen_date'] = '2026-12-02'
    assert classify_window(current, row, **options)[:2] == ('input_unverified', UNVERIFIED)
    assert recovery_action(UNVERIFIED) == 'needs_review'


def test_same_day_signal_shift_only_from_self_to_prior_public_candidate():
    current, row, options = shifted_window('signal_close')
    current['observation_origin']['first_seen_date'] = current['record_date']
    assert classify_window(current, row, **options)[:2] == ('missing_diagnostic', 'observation_origin_shifted')
    rebound = bind_validation_input(current, row)
    current['observation_origin']['candidate_id'] += 1
    assert classify_window(current, rebound, **options)[:2] == ('input_unverified', UNVERIFIED)


def test_cmode_gap_preserves_v1_comparison_without_discarding_or_masking_new_proof():
    from ai_stock_sentinel.daily_radar.trading_status import HISTORICAL_CMODE_UNAVAILABLE

    current, row, _ = shifted_window('signal_close')
    gap = bind_validation_input(current, row | {
        'status': 'skipped', 'skip_reason': HISTORICAL_CMODE_UNAVAILABLE, 'target_date': None,
        'outcome': {'expected_target_date': row['target_date']}})
    saved = deepcopy(gap)
    assert gap['outcome']['validation_input'] == signal_proof(current)
    projected, = validation_inputs.checked_validation_inputs([current], [gap])
    assert projected['outcome'] == gap['outcome'] | {'validation_input': proof(current)}
    assert gap == saved
    for field in ('core_revision', 'observation_origin'):
        damaged = deepcopy(gap)
        damaged['outcome']['validation_input'][field] = None
        assert validation_inputs.checked_validation_inputs([current], [damaged]) == [damaged]
    other = gap | {'skip_reason': 'missing_future_price'}
    assert validation_inputs.checked_validation_inputs([current], [other]) == [other]
    changed = current | {'observation_score': 0}
    rejected, = validation_inputs.checked_validation_inputs([changed], [gap])
    assert rejected['skip_reason'] == UNVERIFIED


@pytest.mark.parametrize('basis', ['signal_close', 'next_open'])
def test_only_validated_first_to_repeat_with_proven_public_history_is_legacy_drift(basis):
    current, row, _ = shifted_window(basis, legacy=True)
    drift = validation_inputs.observation_origin_only_drift
    assert drift(current, row)
    same_day = current | {'observation_origin': dict(current['observation_origin'], first_seen_date=current['record_date'])}
    assert drift(same_day, row)
    assert not drift(current, row | {'status': 'skipped'})
    for change in ({'scope': 'unknown'}, {'first_seen_date': '2026-12-04'}, {'first_seen_date': 'invalid'},
                   {'first_seen_date': current['record_date'], 'candidate_id': current['candidate_id']}):
        assert not drift(current | {'observation_origin': current['observation_origin'] | change}, row)
    row['outcome']['validation_input']['version'] = 'unknown'
    assert not drift(current, row)


@pytest.mark.parametrize('basis,legacy', [('signal_close', False), ('next_open', False), ('next_open', True)])
@pytest.mark.parametrize('field', ['close', 'ma20', 'support_level', 'versions', 'observation_score', 'selection_status'])
def test_origin_shift_cannot_hide_changed_candidate_inputs(basis, legacy, field):
    current, row, options = shifted_window(basis, legacy=legacy)
    before = deepcopy(row)
    if field == 'close':
        current['input_snapshot']['ohlcv'][field] += 1
    elif field in {'ma20', 'support_level'}:
        current['input_snapshot']['indicators'][field] += 1
    elif field == 'versions':
        current['input_snapshot'][field]['rule_version'] = 'r2'
    elif field == 'selection_status':
        current[field] = 'shadow'
    else:
        current[field] += 1
    assert not validation_inputs_match(current, row, revisions={})
    assert classify_window(current, row, **options)[:2] == ('input_unverified', UNVERIFIED)
    assert recovery_action(UNVERIFIED) == 'needs_review'
    assert row == before


def published_repeat(db, *, basis='signal_close', locked=True):
    candidate, job = setup(db, lane=basis)
    if basis == 'signal_close':
        row = add_result(db, candidate, status='unconfirmed', diagnostic_fields={
            'first_seen_date': '2026-06-01', 'origin_scope': 'available_public_history'})
        if locked:
            bars = [{'date': str(day), 'open': 100, 'high': 103, 'low': 98, 'close': 100}
                    for day in calendar(row.signal_date, DAY).sessions]
            lock = {'version': PRICE_VERSION, 'symbol': candidate.symbol, 'return_basis': basis,
                    'signal_date': str(row.signal_date), 'stock': [*bars[:-1], bars[-1] | {'close': 102}],
                    'benchmark': bars}
            row.outcome = row.outcome | {PRICE_EVIDENCE: lock | {'sha256': fingerprint(lock)}}
    else:
        row = add_result(db, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
        row.outcome = row.outcome | {'return_basis': basis, 'price_basis': 'unadjusted_price'}
        assert 'core_revision' not in row.outcome['validation_input']
    # This publication changes only the derived first observation of the June 1 signal.
    add_candidate(db, add_run(db, date(2026, 5, 29)), candidate.symbol)
    db.commit()
    return candidate, job, row


def reconcile_repeat(db, job, candidate, minutes):
    jobs.reconcile_job(db, job.id, now=NOW + timedelta(minutes=minutes), audit=True)
    return next((w for w in active(db, job) if w.scope['candidate_id'] == candidate.id), None)


@pytest.mark.parametrize('basis', ['signal_close', 'next_open'])
def test_reinventory_reopens_old_unverified_signal_and_retires_next_open(db, basis):
    candidate, job, row = published_repeat(db, basis=basis)
    original = deepcopy(row.outcome)
    row.outcome = original | {'validation_input': dict(original['validation_input'], candidate_revision='0'*64)}
    db.commit()
    work = reconcile_repeat(db, job, candidate, 51)
    assert (work.state, work.reason, work.attempt_count) == ('needs_review', UNVERIFIED, 0)
    row.outcome = original
    db.commit()
    current = reconcile_repeat(db, job, candidate, 102)
    if basis == 'signal_close':
        assert current == work and work.state == 'pending' and work.retry_at is not None
        assert work.reason == 'observation_origin_shifted'
    else:
        assert current is None and work.state == 'ready'
    assert row.outcome == original


@pytest.mark.parametrize('locked', [False, True])
def test_durable_signal_rebinds_only_diagnostic_and_input_without_price_collection(db, monkeypatch, locked):
    candidate, job, row = published_repeat(db, locked=locked)
    current = forward_validation_candidates_from_runs(db, market='TW', candidate_ids=[candidate.id])[0]
    before = result_snapshot(row)
    # Until repair the report must still reject the old signal proof.
    public = persisted_forward_validation_outcomes(db, [current], windows=[5], as_of_date=DAY)[0]
    assert (public['status'], public['skip_reason']) == ('skipped', UNVERIFIED)
    work = reconcile_repeat(db, job, candidate, 51)
    assert work.state == 'pending' and work.scope['reason'] == 'observation_origin_shifted'
    now = NOW + timedelta(minutes=52)
    claim = claim_work(db, work_id=work.id, now=now)
    assert claim.scope['candidate_id'] == candidate.id
    db.commit()
    monkeypatch.setattr(validation_execution, 'run_signal_close_validation',
                        lambda *a, **kw: pytest.fail('diagnostic repair must not fetch prices'))
    collected = WorkHandlers(db).collect_window(claim)
    db.rollback()
    result = collected.apply(db)
    assert result['state'] == 'ready'
    finish_work(db, claim, now=now, **result)
    db.commit()
    after = result_snapshot(row)
    diagnostic = after['outcome']['observation_diagnostic']
    assert (diagnostic['status'], diagnostic['first_seen_date']) == ('not_first_observation', '2026-05-29')
    assert after == before | {'outcome': before['outcome'] | {
        'observation_diagnostic': diagnostic, 'validation_input': signal_proof(current)}}
    verify_price_lock(after, symbol=candidate.symbol, basis='signal_close')
    item = next(i for i in inventory_items(db, as_of_date=DAY, candidate_ids=[candidate.id])
                if i['return_basis'] == 'signal_close' and i['window_days'] == 5)
    assert item['state'] == 'validated'


@pytest.mark.parametrize('already_repeat', [False, True])
def test_durable_signal_repairs_successive_earlier_publications(db, monkeypatch, already_repeat):
    signal, target = date(2026, 12, 3), date(2026, 12, 10)
    now = NOW.replace(month=12, day=11)
    cal = calendar(target - timedelta(days=364), target)
    db.add(DailyRadarPreparedRun(run_date=target, market='TW', selected_symbols=[], universe=[],
        symbol_count=0, step_statuses={'validation-calendar': cal.payload()}))
    candidate = add_candidate(db, add_run(db, signal))
    if already_repeat:
        add_candidate(db, add_run(db, date(2026, 12, 2)), candidate.symbol)

    def snapshot():
        return forward_validation_candidates_from_runs(db, market='TW', candidate_ids=[candidate.id])[0]

    initial = snapshot()
    row = add_result(db, candidate, target_date=target,
        status='not_first_observation' if already_repeat else 'unconfirmed',
        diagnostic_fields={'first_seen_date': '2026-12-02' if already_repeat else str(signal),
                           'origin_scope': 'available_public_history'})
    row.outcome = bind_validation_input(initial, result_snapshot(row))['outcome']
    db.commit()
    job = jobs.create_job(db, run_date=target, lanes=['signal_close'], now=now)
    for work in db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage != 'window')):
        work.state = 'ready'
    db.commit()
    monkeypatch.setattr(validation_execution, 'run_signal_close_validation',
                        lambda *a, **kw: pytest.fail('diagnostic repair must not fetch prices'))
    options = dict(basis='signal_close', window=5, as_of_date=target, calendar=cal)
    for first in (date(2026, 12, 1), date(2026, 11, 30)):
        before = result_snapshot(row)
        earlier = add_candidate(db, add_run(db, first), candidate.symbol)
        db.commit()
        current = snapshot()
        assert current['observation_origin']['candidate_id'] == earlier.id
        assert not validation_inputs_match(current, before)
        assert classify_window(current, before, **options) == ('missing_diagnostic', 'observation_origin_shifted', target)
        now += timedelta(minutes=51)
        jobs.reconcile_job(db, job.id, now=now, audit=True)
        work, = [w for w in active(db, job) if w.scope['candidate_id'] == candidate.id]
        assert (work.state, work.scope['reason']) == ('pending', 'observation_origin_shifted')
        claim = claim_work(db, work_id=work.id, now=now)
        db.commit()
        collected = WorkHandlers(db).collect_window(claim)
        db.rollback()
        result = collected.apply(db)
        assert result['state'] == 'ready' and result['result']['repaired'] == 'observation_origin_shifted'
        finish_work(db, claim, now=now, **result)
        db.commit()
        after = result_snapshot(row)
        diagnostic = after['outcome']['observation_diagnostic']
        assert (diagnostic['status'], diagnostic['first_seen_date']) == ('not_first_observation', str(first))
        assert after == before | {'outcome': before['outcome'] | {
            'observation_diagnostic': diagnostic, 'validation_input': signal_proof(current)}}
        assert classify_window(current, after, **options) == ('validated', None, target)


@pytest.mark.parametrize('defect', ['invalid_lock', 'reviewed_history', 'concurrent_write', 'changed_input'])
def test_diagnostic_repair_never_overwrites_damaged_or_changed_evidence(db, monkeypatch, defect):
    candidate, job, row = published_repeat(db)
    if defect == 'invalid_lock':
        row.outcome = row.outcome | {PRICE_EVIDENCE: dict(row.outcome[PRICE_EVIDENCE], sha256='0'*64)}
        db.commit()
    elif defect == 'reviewed_history':
        row.outcome = row.outcome | {'historical_repair': {'repair_id': 'reviewed'}}
        db.commit()
    work = reconcile_repeat(db, job, candidate, 51)
    monkeypatch.setattr(validation_execution, 'run_signal_close_validation',
                        lambda *a, **kw: pytest.fail('diagnostic repair must not fetch prices'))
    collected = WorkHandlers(db).collect_window(SimpleNamespace(scope=work.scope, run_date=DAY))
    if defect == 'concurrent_write':
        row.outcome = row.outcome | {'other_writer': True}
    if defect == 'changed_input':
        candidate.input_snapshot = candidate.input_snapshot | {'ohlcv': {'close': 101}}
    db.commit()
    before = result_snapshot(row)
    if defect in {'invalid_lock', 'reviewed_history'}:
        assert collected.apply(db)['state'] == 'needs_review'
    else:
        with pytest.raises(LostLease):
            collected.apply(db)
    db.flush()
    db.refresh(row)
    assert result_snapshot(row) == before
