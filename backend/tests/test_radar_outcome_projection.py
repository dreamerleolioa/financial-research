"""Ordinary reads must not materialize raw repair evidence or truncate coverage."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest
from sqlalchemy import event, select

from ai_stock_sentinel.daily_radar import forward_validation as validation, jobs
from ai_stock_sentinel.daily_radar.history_repair import result_snapshot
from ai_stock_sentinel.daily_radar.readiness import classify_window, validation_inventory
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
from ai_stock_sentinel.daily_radar.validation_read import read_observation_validation
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult as Result, RadarWorkItem
from test_daily_radar_validation_read import add_candidate, add_run, storage
from test_next_open_history_repair import db, seed, DAY, SIGNAL
from test_radar_job_postgres import pg_engine


def seed_both(db):
    cal, _, _, _ = seed(db)
    snapshot = validation.forward_validation_candidates_from_runs(db, market='TW', end_date=DAY)[0]
    for row in list(db.scalars(select(Result))):
        row.outcome = bind_validation_input(snapshot, {'outcome': row.outcome})['outcome']
        from ai_stock_sentinel.daily_radar.window_identity import identity
        days = [d for d in cal.sessions if d > row.signal_date][:row.window_days]
        row.outcome = row.outcome | {'validation_window': identity(row.signal_date, days, 'next_open')}
        payload = deepcopy(row.outcome) | {'observation_diagnostic': {
            'version': 'daily-radar-observation-v1', 'status': 'confirmed',
            'first_seen_date': snapshot['record_date'], 'lead_trading_days': 3,
            'waiting_max_adverse_excursion_pct': -2}}
        payload['validation_window'] = identity(row.signal_date, days, 'signal_close')
        db.add(Result(candidate_id=row.candidate_id, signal_date=row.signal_date,
                      window_days=row.window_days, target_date=row.target_date,
                      benchmark_symbol='TAIEX', status='validated', evaluation_as_of_date=DAY,
                      validation_version=validation.FORWARD_VALIDATION_VERSION, outcome=payload))
    db.commit()
    return cal, snapshot


def read_both(db, snapshot):
    return [row for version in (validation.FORWARD_VALIDATION_VERSION, RESEARCH_VALIDATION_VERSION)
            for row in validation.persisted_forward_validation_outcomes(
                db, [snapshot], windows=[5, 10, 20, 40, 60], as_of_date=DAY, validation_version=version)]


@contextmanager
def captured_queries(db):
    connection = db.connection()
    queries = []

    def capture(conn, cursor, sql, params, context, many):
        queries.append((sql.lower(), context))

    event.listen(connection, 'before_cursor_execute', capture)
    try:
        yield queries
    finally:
        event.remove(connection, 'before_cursor_execute', capture)


def test_candidate_query_uses_only_requested_canonical_runs(db):
    superseded = add_candidate(db, add_run(db, SIGNAL))
    earlier = add_candidate(db, add_run(db, SIGNAL))
    current = add_candidate(db, add_run(db, DAY))
    options = dict(market='TW', start_date=DAY, end_date=DAY)
    for include, expected in [((), [current.id]), ((superseded.id, earlier.id), [earlier.id, current.id])]:
        with captured_queries(db) as queries:
            rows = validation.forward_validation_candidates_from_runs(db, **options, include_candidate_ids=include)
        assert [row['candidate_id'] for row in rows] == expected
        sql, context = queries[0]
        assert '1 != 1' not in sql
        # The stock symbol filter has its own valid OR. Only extra IDs need a second ranking.
        assert sql.count('row_number()') == (2 if include else 1)
        assert context.execution_options.get('yield_per') == (None if db.bind.dialect.name == 'postgresql' else 128)
    restricted = validation.forward_validation_candidates_from_runs(
        db, **options, include_candidate_ids=[earlier.id], candidate_ids=[current.id])
    assert [row['candidate_id'] for row in restricted] == [current.id]


def test_outcome_query_preserves_window_identity_evidence_and_order(db):
    later = add_candidate(db, add_run(db, DAY))
    run = add_run(db, SIGNAL, count=2)
    first = add_candidate(db, run)
    second = add_candidate(db, run, '2331.TW')
    candidates = validation.forward_validation_candidates_from_runs(db, market='TW')
    proof = {'events': [{'cash_dividend': 3}], 'factors': [2], 'rights_terms': {'ratio': 4},
             'stock': ['private-stock'], 'benchmark': ['private-benchmark']}
    rich = {'validation_window': {'version': 'test'}, 'max_adverse_excursion_pct': False,
            'cash_dividends_excluded': 0, 'validation_price_evidence': proof,
            'historical_repair': {'repair_id': 'verified', 'prior_evidence': {'raw': 'x' * 100_000}},
            'official_rights_recovery': {'session_dates': ['2026-06-02']},
            'official_corporate_action': {'session_dates': ['2026-06-03']},
            'reviewed_official_window': {'session_dates': ['2026-06-04']}}
    for candidate, window, payload in [(later, 5, {}), (second, 5, {'validation_window': None}),
                                        (first, 10, {'historical_repair': False}), (first, 5, rich)]:
        db.add(Result(candidate_id=candidate.id, signal_date=candidate.run.run_date, window_days=window,
                      validation_version=RESEARCH_VALIDATION_VERSION, benchmark_symbol='TAIEX',
                      evaluation_as_of_date=DAY, status='skipped', skip_reason='legacy', outcome=payload))
    db.flush()
    for summary in (True, False):
        with captured_queries(db) as queries:
            rows = validation.persisted_forward_validation_outcomes(db, reversed(candidates), windows=[10, 5],
                as_of_date=DAY, validation_version=RESEARCH_VALIDATION_VERSION, summary_fields_only=summary)
        assert [(row['candidate_id'], row['window_days']) for row in rows] == [
            (first.id, 5), (first.id, 10), (second.id, 5), (later.id, 5)]
        assert 'validation_window' not in rows[3]['outcome']
        assert rows[2]['outcome']['validation_window'] is None
        assert rows[1]['outcome']['historical_repair'] is False
        row = rows[0]
        assert row['outcome']['validation_window'] == rich['validation_window']
        assert row['outcome']['max_adverse_excursion_pct'] is False
        assert row['outcome']['cash_dividends_excluded'] == 0
        assert row['outcome']['cash_dividends_excluded'] is not False
        assert row['outcome']['historical_repair'] == {'repair_id': 'verified'}
        assert row['window_session_dates'] == ['2026-06-04']
        assert 'private-' not in json.dumps(rows)
        if summary:
            assert row['additional_window_session_dates'] == [['2026-06-02'], ['2026-06-03']]
            assert 'validation_price_evidence' not in row['outcome']
            assert row['locked_price_events'] == proof['events']
            assert row['locked_price_factors'] == proof['factors']
            assert row['locked_rights_terms'] == proof['rights_terms']
        (sql, context), = queries
        assert 'order by' not in sql
        assert not any(col.compare(Result.outcome.__clause_element__())
                       for col in context.compiled.statement.selected_columns)
        if db.bind.dialect.name == 'postgresql':
            assert 'candidate_id = any (' in sql and '::integer[]' in sql
            assert sql.count('lateral jsonb_to_record(') == int(summary)
            if summary:
                assert sql.count('daily_radar_forward_validation_results.outcome') == 2


@pytest.mark.parametrize('db', ['postgres'], indirect=True)
def test_pg_public_report_matches_sqlite_with_both_validation_versions(db, storage):
    sqlite, _, _ = storage
    for session in (sqlite, db):
        seed_both(session)
    scope = dict(market='TW', as_of_date=DAY, lookback_days=365)
    expected = read_observation_validation(sqlite, **scope).model_dump(mode='json')
    assert expected['cohorts']
    assert read_observation_validation(db, **scope).model_dump(mode='json') == expected


def test_annual_readers_project_raw_evidence_in_sql_and_keep_all_windows(db):
    _, snapshot = seed_both(db)
    before = read_both(db, snapshot)
    inventory = validation_inventory(db, as_of_date=DAY, lookback_days=365)
    assert all(inventory[basis]['expected_window_count'] == inventory[basis]['validated_count'] == 5
               for basis in ('signal_close', 'next_open'))
    public = read_observation_validation(db, market='TW', as_of_date=DAY, lookback_days=365).model_dump()
    for row in db.scalars(select(Result)):
        row.outcome = dict(row.outcome) | {
            'reviewed_official_window': {'raw_report': 'x' * 100_000},
            'historical_repair': dict(row.outcome['historical_repair']) | {
                'prior_evidence': {'historical_repair': {'prior_evidence': {'raw_report': 'x' * 100_000}}}}}
    db.commit()
    revisions = {row.id: validation.forward_validation_result_revision(row) for row in db.scalars(select(Result))}
    db.expunge_all()
    selected = []
    def capture(state):
        if state.is_select:
            selected.extend(state.statement.selected_columns)
    event.listen(db, 'do_orm_execute', capture)
    try:
        actual = read_both(db, snapshot)
        assert actual == before
        assert len(actual) == 10
        assert len(json.dumps(actual)) < 50_000
        assert validation_inventory(db, as_of_date=DAY, lookback_days=365) == inventory
        assert read_observation_validation(db, market='TW', as_of_date=DAY, lookback_days=365).model_dump() == public
        assert not any(col.compare(Result.outcome.__clause_element__()) for col in selected)
        assert not any(isinstance(row, Result) for row in db.identity_map.values())
    finally:
        event.remove(db, 'do_orm_execute', capture)
    # Repair snapshots and write preimages still see every byte of evidence.
    for row in db.scalars(select(Result)):
        assert len(result_snapshot(row)['outcome']['reviewed_official_window']['raw_report']) == 100_000
        assert row.outcome['historical_repair']['prior_evidence']['historical_repair']['prior_evidence']
        assert validation.forward_validation_result_revision(row) == revisions[row.id]


@pytest.mark.parametrize('defect', [None, 'event', 'input'])
def test_light_reader_preserves_terminal_and_input_identity_checks(db, defect):
    cal, snapshot = seed_both(db)
    row = db.scalar(select(Result).where(Result.window_days == 20, Result.validation_version == RESEARCH_VALIDATION_VERSION))
    sessions = [d for d in cal.sessions if str(d) > snapshot['record_date']][:20]
    row.status, row.skip_reason, row.target_date = 'skipped', 'stock_split_in_window', None
    row.outcome = dict(row.outcome) | {'expected_target_date': str(sessions[-1]),
        'session_dates': [str(d) for d in sessions],
        'split_event': {'date': str(sessions[1]) if defect != 'event' else str(DAY),
                        'symbol': snapshot['symbol'], 'ratio': 2, 'price_source': 'yfinance',
                        'corporate_actions_checked': True},
        'reviewed_official_window': {'raw': 'x' * 100_000},
        'historical_repair': {'repair_id': 'reviewed', 'prior_evidence': {'raw': 'x' * 100_000}}}
    if defect == 'input':
        row.outcome = dict(row.outcome) | {'validation_input': {'version': 'radar-validation-input-v1', 'candidate_revision': 'stale'}}
    db.commit()
    saved = validation.persisted_forward_validation_outcomes(db, [snapshot], windows=[20], as_of_date=DAY,
                                                           validation_version=RESEARCH_VALIDATION_VERSION)[0]
    state, reason, _ = classify_window(snapshot, saved, basis='next_open', window=20, as_of_date=DAY, calendar=cal)
    assert state == {None: 'terminal', 'event': 'retryable', 'input': 'input_unverified'}[defect]
    assert saved['outcome']['split_event'] == row.outcome['split_event']
    assert saved['outcome']['historical_repair'] == {'repair_id': 'reviewed'}
    assert 'reviewed_official_window' not in saved['outcome']


def test_summary_omits_frozen_price_arrays_but_keeps_evidence_version(db):
    _, candidate = seed_both(db)
    row = db.scalar(select(Result).where(Result.window_days == 20,
        Result.validation_version == RESEARCH_VALIDATION_VERSION))
    proof = {'version': 'radar-validation-prices-v1', 'sha256': 'f' * 64,
             'stock': [{'close': 100.0}], 'benchmark': [{'close': 1000.0}]}
    row.outcome = dict(row.outcome) | {'validation_price_evidence': proof}
    db.commit()
    saved = validation.persisted_forward_validation_outcomes(db, [candidate], windows=[20],
        as_of_date=DAY, validation_version=RESEARCH_VALIDATION_VERSION)[0]
    assert saved['outcome']['validation_price_evidence'] == {
        'version': proof['version'], 'sha256': proof['sha256']}
    assert result_snapshot(row)['outcome']['validation_price_evidence'] == proof


def test_public_summary_projects_only_page_fields_and_checks_each_candidate_revision_once(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import validation_inputs
    _, candidate = seed_both(db)
    row = db.scalar(select(Result).where(Result.window_days == 20, Result.validation_version == RESEARCH_VALIDATION_VERSION))
    row.outcome = dict(row.outcome) | {'auxiliary': 'x' * 100_000, 'max_adverse_excursion_pct': False,
        'historical_repair': {'repair_id': 'reviewed', 'prior_evidence': {'raw': 'x' * 100_000}}}
    db.commit()
    selected = []
    def capture(state):
        if state.is_select:
            selected.extend(state.statement.selected_columns)
    event.listen(db, 'do_orm_execute', capture)
    try:
        saved = validation.persisted_forward_validation_outcomes(db, [candidate], windows=[20], as_of_date=DAY,
            validation_version=RESEARCH_VALIDATION_VERSION, summary_fields_only=True)[0]
    finally:
        event.remove(db, 'do_orm_execute', capture)
    payload = saved['outcome']
    assert len(json.dumps(payload)) < 5_000
    assert payload.keys() == {'entry_price', 'target_price', 'benchmark_return_pct', 'cash_dividends_excluded',
        'total_return_pct', 'total_excess_return_vs_benchmark_pct', 'stop_loss_simulation', 'forward_return_pct', 'excess_return_vs_benchmark_pct', 'max_adverse_excursion_pct',
        'return_basis', 'price_basis', 'entry_date', 'validation_input', 'validation_window',
        'observation_diagnostic', 'historical_repair'}
    assert payload['historical_repair'] == {'repair_id': 'reviewed'}
    assert payload['max_adverse_excursion_pct'] is False
    assert payload['validation_window'] == row.outcome['validation_window']
    assert not any(col.compare(Result.outcome.__clause_element__()) for col in selected)
    revision = validation_inputs.validation_candidate_revision
    calls = []
    def counted(candidate):
        calls.append(candidate['candidate_id'])
        return revision(candidate)
    monkeypatch.setattr(validation_inputs, 'validation_candidate_revision', counted)
    read_observation_validation(db, market='TW', as_of_date=DAY, lookback_days=365)
    assert calls == [candidate['candidate_id']]


@pytest.mark.parametrize('marker', ['absent', 'null', 'empty', 'prior_only', 'prior_only_null', 'metadata'])
def test_window_exclusion_projects_evidence_and_preserves_prior_only_ownership(db, marker):
    _, snapshot = seed_both(db)
    row = db.scalar(select(Result).where(Result.window_days == 20, Result.validation_version == RESEARCH_VALIDATION_VERSION))
    row.status, row.skip_reason, row.target_date = 'skipped', 'missing_benchmark_price', None
    payload = {'reviewed_official_window': {'raw': 'x' * 100_000}}
    values = {'null': None, 'empty': {}, 'prior_only': {'prior_evidence': {'raw': 'x' * 100_000}},
              'prior_only_null': {'prior_evidence': None}, 'metadata': {'repair_id': 'reviewed', 'prior_evidence': {}}}
    if marker != 'absent':
        payload['historical_repair'] = values[marker]
    row.outcome = payload
    db.commit()
    db.expunge_all()
    selected = []
    def capture(state):
        if state.is_select:
            selected.extend(state.statement.selected_columns)
    event.listen(db, 'do_orm_execute', capture)
    pending = {f"id:{snapshot['candidate_id']}": [20]}
    try:
        actual = validation.exclude_persisted_daily_radar_windows(db, pending, benchmark_symbol='TAIEX',
            validation_version=RESEARCH_VALIDATION_VERSION, as_of_date=DAY)
        assert actual == ({} if marker in {'prior_only', 'prior_only_null', 'metadata'} else pending)
        assert not any(col.compare(Result.outcome.__clause_element__()) for col in selected)
    finally:
        event.remove(db, 'do_orm_execute', capture)


@pytest.mark.parametrize('closed', [False, True])
def test_job_status_projects_old_large_work_payloads_without_changing_state(db, closed):
    job = jobs.create_job(db, run_date=DAY, now=datetime(2026, 9, 1, tzinfo=timezone.utc))
    if closed:
        work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == 'market-session'))
        work.state, work.result = 'terminal', {'status': 'closed'}
        db.commit()
    baseline = jobs.job_status(db, job.id)
    assert (baseline['publication']['state'] == 'closed') == closed
    for work in db.scalars(select(RadarWorkItem)):
        work.result = dict(work.result or {}) | {'before': {'reviewed_official_window': {'raw': 'x' * 100_000}}}
    db.commit()
    job_id = job.id
    db.expunge_all()
    selected = []
    def capture(state):
        if state.is_select:
            selected.extend(state.statement.selected_columns)
    event.listen(db, 'do_orm_execute', capture)
    try:
        assert jobs.job_status(db, job_id) == baseline
        assert not any(col.compare(RadarWorkItem.result.__clause_element__()) for col in selected)
        assert not any(col.compare(RadarWorkItem.scope.__clause_element__()) for col in selected)
        assert not any(isinstance(row, RadarWorkItem) for row in db.identity_map.values())
    finally:
        event.remove(db, 'do_orm_execute', capture)
