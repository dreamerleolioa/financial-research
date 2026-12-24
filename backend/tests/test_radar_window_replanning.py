from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sqlalchemy import select

from ai_stock_sentinel.db.models import DailyRadarPreparedRun, RadarJobWork, RadarWorkItem
from ai_stock_sentinel.daily_radar.jobs import create_job, reconcile_job
from ai_stock_sentinel.daily_radar.readiness import inventory_items
from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector, OfficialPriceEvidence
from ai_stock_sentinel.daily_radar.rights_price_replay import REVIEW_RULES_POLICY
from ai_stock_sentinel.daily_radar.work_queue import aware, claim_work, finish_work
from radar_calendar_support import calendar
from test_radar_jobs import db
from test_next_open_history_repair import db as replay_db
from test_radar_job_postgres import pg_engine
from test_daily_radar_validation_read import add_run, add_candidate, add_result


DAY = date(2026, 6, 8)
NOW = datetime(2026, 6, 9, 2, tzinfo=timezone.utc)


def setup(db, *, diagnostic_gap=False, lane="signal_close", owner=None):
    candidate = add_candidate(db, add_run(db))
    candidate.input_snapshot = dict(candidate.input_snapshot) | {
        'ohlcv': {'close': 100}, 'indicators': {'support_level': 96, 'resistance_level': 104}}
    candidate.data_dates = {'ohlcv': '2026-06-01'}
    if diagnostic_gap: add_result(db, candidate, diagnostic=False)
    db.add(DailyRadarPreparedRun(run_date=DAY, market='TW', selected_symbols=[], universe=[],
        symbol_count=0, step_statuses={'validation-calendar': calendar(DAY-timedelta(days=364), DAY).payload()}))
    db.commit()
    job = create_job(db, run_date=DAY, lanes=[lane], owner=owner, now=NOW)
    for w in db.scalars(select(RadarWorkItem)):
        if w.stage != 'window': w.state = 'ready'
    db.commit()
    return candidate, job


def active(db, job):
    return db.scalars(select(RadarWorkItem).join(RadarJobWork).where(
        RadarJobWork.job_id == job.id, RadarJobWork.active.is_(True), RadarWorkItem.stage == 'window')).all()


def assert_reconcile_skips_locked_window(db, job, window):
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session

    with Session(db.get_bind()) as owner:
        assert owner.scalar(select(RadarWorkItem.id).where(RadarWorkItem.id == window.id).with_for_update()) == window.id
        db.execute(text("SET LOCAL lock_timeout = '1s'"))

        def release_after_lock_miss(conn, cursor, statement, parameters, context, executemany):
            if "FOR UPDATE SKIP LOCKED" in statement and "radar_work_items" in statement and cursor.rowcount == 0:
                owner.rollback()

        connection = db.connection()
        event.listen(connection, "after_cursor_execute", release_after_lock_miss)
        try:
            reconcile_job(db, job.id, now=NOW)
        finally:
            event.remove(connection, "after_cursor_execute", release_after_lock_miss)
        assert not owner.in_transaction()
        db.refresh(window)
        assert (window.state, window.attempt_count) == ("needs_review", 0)


def official_prices(monkeypatch, rows):
    indexed = {row['date']: dict(row) | {'price_source': 'official-test'} for row in rows}
    monkeypatch.setattr(OfficialPriceCollector, 'collect',
        lambda self, symbol, start, end: OfficialPriceEvidence(indexed, indexed, []))


def test_candidate_input_change_replaces_old_active_window_without_idle_wait(db):
    candidate, job = setup(db)
    old = active(db, job)[0]
    old.state = 'superseded'
    candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 101}}
    db.commit()
    for n in range(1, 5): reconcile_job(db, job.id, now=NOW+timedelta(minutes=30*n), audit=True)
    current = next(i for i in inventory_items(db, as_of_date=DAY)
        if i['return_basis'] == 'signal_close' and i['window_days'] == 5)
    rows = active(db, job)
    assert len(rows) == 1 and rows[0].id != old.id
    assert rows[0].scope['candidate_revision'] == current['candidate_revision']
    assert rows[0].state != 'superseded'


def test_periodic_result_audit_is_independent_of_recent_activity(db):
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
    candidate, job = setup(db, diagnostic_gap=True)
    work = active(db, job)[0]
    assert work.state == 'needs_review'
    row = db.scalar(select(DailyRadarForwardValidationResult))
    row.outcome = dict(row.outcome) | {'observation_diagnostic': {
        'version': 'daily-radar-observation-v1', 'status': 'confirmed'}}
    db.commit()
    reconcile_job(db, job.id, now=NOW+timedelta(minutes=30), audit=True)
    reconcile_job(db, job.id, now=NOW+timedelta(minutes=60), audit=True)
    assert active(db, job) == []
    assert work.state == 'ready'
    assert job.scope['intent_complete'] is True


def test_display_name_change_does_not_create_a_new_validation_identity(db):
    candidate, job = setup(db)
    original_id = active(db, job)[0].id
    candidate.name = '補齊顯示名稱'; db.commit()
    reconcile_job(db, job.id, now=NOW+timedelta(minutes=51), audit=True)
    assert [w.id for w in active(db, job)] == [original_id]


def test_current_identity_superseded_work_is_rearmed_after_replan(db):
    _, job = setup(db)
    work = active(db, job)[0]; work.state = 'superseded'; db.commit()
    reconcile_job(db, job.id, now=NOW+timedelta(minutes=1), audit=True)
    assert active(db, job)[0].state == 'pending'


def test_collection_checks_planned_candidate_revision_before_fetch(db, monkeypatch):
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.daily_radar.work_queue import LostLease
    from ai_stock_sentinel.calibration.price_provider import YFinanceForwardPriceProvider
    candidate, job = setup(db)
    scope = dict(active(db, job)[0].scope)
    candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 101}}
    db.commit()
    def unexpected(*a, **k): raise AssertionError('stale work fetched prices')
    monkeypatch.setattr(YFinanceForwardPriceProvider, 'fetch', unexpected)
    with pytest.raises(LostLease, match='radar_window_inputs_changed'):
        WorkHandlers(db).collect_window(SimpleNamespace(scope=scope, run_date=DAY))


@pytest.mark.parametrize('change', ['name', 'price'])
def test_collection_acceptance_uses_semantic_candidate_revision(db, monkeypatch, change):
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.daily_radar.work_queue import LostLease
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
    from ai_stock_sentinel.calibration.price_provider import YFinanceForwardPriceProvider
    from test_daily_radar_forward_validation import _price
    candidate, job = setup(db)
    scope = dict(active(db, job)[0].scope)
    rows = [_price(str(date(2026, 6, d)), 100, 110, 90, 100) for d in (1, 2, 3, 4, 5, 8)]
    official_prices(monkeypatch, rows)
    monkeypatch.setattr(YFinanceForwardPriceProvider, 'fetch', lambda self, symbols, **kw: {s: rows for s in symbols})
    bundle = WorkHandlers(db).collect_window(SimpleNamespace(scope=scope, run_date=DAY))
    if change == 'name': candidate.name = '只修正顯示名稱'
    else: candidate.input_snapshot = dict(candidate.input_snapshot) | {'ohlcv': {'close': 101}}
    db.commit()
    if change == 'name':
        assert bundle.apply(db)['state'] == 'ready'
        db.commit()
        assert db.scalar(select(DailyRadarForwardValidationResult)) is not None
    else:
        with pytest.raises(LostLease, match='radar_window_inputs_changed'): bundle.apply(db)
        db.rollback()
        assert db.scalar(select(DailyRadarForwardValidationResult)) is None


@pytest.mark.parametrize('basis', ['signal_close', 'next_open'])
def test_shadow_then_selected_has_range_independent_revision(db, monkeypatch, basis):
    from ai_stock_sentinel.calibration.price_provider import YFinanceForwardPriceProvider
    from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from test_daily_radar_forward_validation import _price
    asof = date(2026, 6, 9)
    shadow = add_candidate(db, add_run(db), status='shadow')
    shadow.shadow_cohort = 'comparable'
    later = add_candidate(db, add_run(db, date(2026, 6, 2)))
    for candidate in (shadow, later):
        candidate.input_snapshot = dict(candidate.input_snapshot) | {
            'ohlcv': {'close': 100}, 'indicators': {'support_level': 96, 'resistance_level': 104}}
        candidate.data_dates = {'ohlcv': str(candidate.run.run_date)}
    db.add(DailyRadarPreparedRun(run_date=asof, market='TW', selected_symbols=[], universe=[], symbol_count=0,
        step_statuses={'validation-calendar': calendar(asof-timedelta(days=364), asof).payload()}))
    db.commit()
    job = create_job(db, run_date=asof, lanes=[basis], now=NOW+timedelta(days=1))
    scope = next(w.scope for w in active(db, job) if w.scope['candidate_id'] == shadow.id)
    rows = [dict(_price(str(date(2026, 6, d)), 100, 110, 90, 100), price_basis='unadjusted_price',
        price_source='fixture', corporate_actions_checked=True, dividends=0, stock_splits=0) for d in (1,2,3,4,5,8,9)]
    official_prices(monkeypatch, rows)
    monkeypatch.setattr(YFinanceForwardPriceProvider, 'fetch', lambda self, symbols, **kw: {s: rows for s in symbols})
    monkeypatch.setattr(RecoveringResearchPriceProvider, 'fetch', lambda self, symbols, **kw: {s: rows for s in symbols})
    monkeypatch.setattr(RecoveringResearchPriceProvider, 'repair', lambda self, series, **kw: series)
    bundle = WorkHandlers(db).collect_window(SimpleNamespace(scope=scope, run_date=asof))
    assert bundle.apply(db)['state'] == 'ready'


@pytest.mark.parametrize('status', ['selected', 'shadow'])
def test_only_selected_origin_changes_affect_semantic_revision(status):
    from ai_stock_sentinel.daily_radar.readiness import validation_candidate_revision
    candidate = {'selection_status': status, 'observation_origin': None}
    changed = candidate | {'observation_origin': {'candidate_id': 9, 'first_seen_date': '2026-06-02'}}
    assert (validation_candidate_revision(candidate) == validation_candidate_revision(changed)) == (status == 'shadow')


def test_replanning_keeps_unresolved_conflict_on_an_already_saved_window(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness
    from ai_stock_sentinel.daily_radar.trading_status import CONFLICT

    _, job = setup(db)
    work = active(db, job)[0]
    work.state, work.reason = 'needs_review', CONFLICT
    saved = dict(work.scope) | {'state': 'validated', 'reason': None}
    original = dict(job.scope)
    original.pop('window_plan', None)
    original.pop('window_planning', None)
    job.scope = original
    db.commit()
    monkeypatch.setattr(readiness, 'inventory_items', lambda *a, **k: iter([saved]))
    reconcile_job(db, job.id, now=NOW)
    assert [(row.id, row.state, row.reason) for row in active(db, job)] == [(work.id, 'needs_review', CONFLICT)]


def test_another_job_attaches_unresolved_existing_window_conflict(db, monkeypatch):
    from ai_stock_sentinel.daily_radar import readiness
    from ai_stock_sentinel.daily_radar.trading_status import CONFLICT
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    _, job = setup(db)
    work = active(db, job)[0]
    work.state, work.reason = 'needs_review', CONFLICT
    work.identity = dict(work.identity) | {'cutoff':'2026-06-07'}
    work.work_key = fingerprint(work.identity)
    work.run_date = date(2026, 6, 7)
    saved = dict(work.scope) | {'state': 'validated', 'reason': None}
    db.commit()
    monkeypatch.setattr(readiness, 'inventory_items', lambda *a, **k: iter([saved]))
    second = create_job(db, run_date=DAY, lanes=['signal_close', 'next_open'], now=NOW)
    assert second.id != job.id
    assert [(row.id, row.state) for row in active(db, second)] == [(work.id, 'needs_review')]

@pytest.mark.parametrize(("lane", "source", "params", "paid", "expect_retry", "capture_case"), [
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "waiting_provider"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "v2_wait"),
    ("signal_close", "MI_5MINS_HIST", {"date": "20260601"}, True, True, "waiting_provider"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2890"}, True, False, "waiting_provider"),
    ("signal_close", "STOCK_DAY", {"date": "20260501", "stockNo": "2330"}, True, False, "waiting_provider"),
    ("signal_close", "TWTAWU", {"date": "20260601", "stockNo": "2330"}, True, False, "waiting_provider"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, False, True, "waiting_provider"),
    ("next_open", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, False, "waiting_provider"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "ready"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "expired"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "legacy"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, True, True, "mixed_issue"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, False, True, "mixed_issue"),
    ("next_open", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, False, True, "mixed_issue"),
    ("signal_close", "STOCK_DAY", {"date": "20260601", "stockNo": "2330"}, False, False, "two_distributions"),
])
def test_reconcile_parked_action_with_price_wait_once(replay_db, lane, source, params, paid, expect_retry, capture_case):
    from ai_stock_sentinel.daily_radar.work_queue import aware, claim_work, ensure_work, finish_work

    db = replay_db
    _, job = setup(db, lane=lane, owner="validation")
    window, = active(db, job)
    section = "indicesReport" if source == "MI_5MINS_HIST" else "exchangeReport"
    request = {"provider": "twse", "parser_version": "radar-source-capture-v1",
               "url": f"https://www.twse.com.tw/{section}/{source}", "params": params}
    captured = ensure_work(db, identity={"request": request}, stage="source-capture", lane="source",
                          run_date=None, scope={"request": request}, input_revision="a" * 64, retry_at=NOW)
    reason = "official_corporate_action_in_window"
    cooldown = NOW + timedelta(minutes=2)
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    captured.state = {"expired": "ready", "legacy": "pending", "mixed_issue": "waiting_provider", "v2_wait": "waiting_provider",
                      "two_distributions": "waiting_provider"}.get(capture_case, capture_case)
    captured.retry_at = cooldown + timedelta(minutes=3)
    expected_retry = NOW if capture_case == "ready" else captured.retry_at
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore
    if capture_case in {"ready", "expired", "legacy"}:
        gate = ensure_work(db, identity={"kind": "provider_gate", "provider": "twse"}, stage="provider-gate",
            lane="source", run_date=None, scope={"provider": "twse"}, input_revision="b" * 64, retry_at=NOW)
        gate.state, gate.retry_at = "waiting_provider", NOW + timedelta(minutes=10)
        expected_retry = NOW if capture_case == "ready" else gate.retry_at
        if capture_case != "legacy":
            captured.dependencies = [gate.work_key]
            captured_at = NOW if capture_case == "ready" else NOW - timedelta(hours=1)
            SourceSnapshotStore(db.get_bind(), clock=lambda: captured_at).record(request, {"stat": "OK"}, db=db)
    from ai_stock_sentinel.calibration.twse_rights_recovery import TWSE, RIGHTS_DETAIL
    from test_signal_mixed_distribution import CASH, FREE, BONUS, ISSUE

    event_day = date(2026, 6, 4)
    detail = {"fields": ["股票代號", CASH, FREE, BONUS, ISSUE, "每股認購金額", "按股東持股比例每千股認購"],
              "stat": "OK", "data": [["2330", "0 元／股", "0 股" if paid else "100 股", "0 股",
                                      "1000 股" if paid else "0 股", "35 元／股" if paid else "0 元／股",
                                      "34 股" if paid else "0 股"]]}
    notice = "權"
    if capture_case in {"mixed_issue", "two_distributions"}:
        notice = "權息"
        detail["data"][0][1] = "2 元／股"
        detail["fields"].extend(["a. 公開承銷", "b. 員工認購", "c. 原股東認購"])
        detail["data"][0].extend(["0 股", "0 股", "1000 股" if paid else "0 股"])
    _, proof = SourceSnapshotStore(db.get_bind()).record(
        {"provider": "twse", "url": TWSE + RIGHTS_DETAIL, "parser_version": PARSER_VERSION,
         "params": {"response": "json", "STK_NO": "2330", "T1": event_day.strftime("%Y%m%d")}}, detail, db=db)
    unrelated = ensure_work(db, identity={"unrelated": True}, stage="source-capture", lane="source",
        run_date=None, scope={"request": {"url": "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU",
                                         "params": {"stockNo": "2330"}}}, input_revision="c" * 64, retry_at=NOW)
    review = {"events": [{"family": "rights", "notice": notice, "effective_date": str(event_day)}]}
    observations = [proof]
    if capture_case == "two_distributions":
        second = event_day + timedelta(days=1)
        _, second_proof = SourceSnapshotStore(db.get_bind()).record(
            {"provider": "twse", "url": TWSE + RIGHTS_DETAIL, "parser_version": PARSER_VERSION,
             "params": {"response": "json", "STK_NO": "2330", "T1": second.strftime("%Y%m%d")}}, detail, db=db)
        observations.append(second_proof)
        review["events"].append({"family": "rights", "notice": notice, "effective_date": str(second)})
    window.result = {
        "after": [{"outcome": {"official_event_review": review}}],
        "source_dependencies": {captured.work_key: cooldown.isoformat(),
                                unrelated.work_key: (cooldown + timedelta(hours=1)).isoformat()},
        "source_observations": observations,
    }
    if capture_case == "legacy":
        window.result = window.result | {"source_dependencies": window.result["source_dependencies"] | {gate.work_key: cooldown.isoformat()}}
    if capture_case == "v2_wait":
        window.scope = window.scope | {"review_rules_policy": "radar-review-rules-v2"}
    db.commit()
    db.autoflush = False  # Match the production session during reconciliation.

    if expect_retry and db.get_bind().dialect.name == "postgresql":
        assert_reconcile_skips_locked_window(db, job, window)
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    if expect_retry:
        assert window.state == "waiting_provider" and aware(window.retry_at) == expected_retry
        if capture_case == "v2_wait":
            assert window.scope["rights_price_wait_replayed"] is True
            assert "review_rules_policy_scheduled" not in window.scope
        if expected_retry > NOW:
            assert claim_work(db, job_id=job.id, owner="validation", slot="window", now=NOW) is None
        claim = claim_work(db, job_id=job.id, owner="validation", slot="window", now=expected_retry)
        assert claim is not None and claim.work_id == window.id
        # Even an inconclusive replay of the same work must stay parked.
        finish_work(db, claim, state="needs_review", reason=reason, result=window.result, now=expected_retry)
        db.commit()
        reconcile_job(db, job.id, now=expected_retry)
        db.refresh(window)
    assert window.state == "needs_review" and window.retry_at is None


@pytest.mark.parametrize(("policy_location", "expected"), [
    (None, "pending"), ("result", "needs_review"), ("scope", "needs_review"), ("scheduled", "needs_review"),
])
def test_inventory_collects_unrecorded_reduction_only_before_policy_review(db, policy_location, expected):
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult

    candidate, job = setup(db)
    window, = active(db, job)
    snapshot, = forward_validation_candidates_from_runs(db, market="TW", candidate_ids=[candidate.id])
    reason = "official_corporate_action_in_window"
    event = {"family": "reduction", "effective_date": "2026-06-04"}
    outcome = bind_validation_input(snapshot, {"outcome": {"official_event_review": {"events": [event]}}})["outcome"]
    db.add(DailyRadarForwardValidationResult(
        candidate_id=candidate.id, validation_version=window.scope["validation_version"],
        window_days=5, signal_date=candidate.run.run_date, benchmark_symbol="TAIEX",
        evaluation_as_of_date=DAY, status="skipped", skip_reason=reason, outcome=outcome))
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"after": [{"outcome": outcome}]}
    v2 = "radar-review-rules-v2"
    if policy_location == "result":
        window.result = window.result | {"review_rules_policy": v2}
    elif policy_location == "scope":
        window.scope = window.scope | {"review_rules_policy": v2}
    elif policy_location == "scheduled":
        window.scope = window.scope | {"review_rules_policy_scheduled": v2}
    db.commit()
    rescan = NOW + timedelta(minutes=51)
    reconcile_job(db, job.id, now=rescan)
    assert job.scope["window_inventory_audited_at"] == rescan.isoformat()
    assert (window.state, window.reason) == (expected, reason)


@pytest.mark.parametrize(("symbol", "lane", "reason", "notices", "reopen"), [
    ("3260.TWO", "signal_close", "official_corporate_action_in_window", ["除權息"], True),
    ("3260.TWO", "next_open", "official_corporate_action_in_window", ["除權息"], True),
    ("3706.TW", "next_open", "official_corporate_action_in_window", ["權息", "權"], True),
    ("3706.TW", "next_open", "official_corporate_action_in_window", ["權", "權息"], False),
    ("3706.TW", "signal_close", "official_corporate_action_in_window", ["權息", "權"], False),
    ("1808.TW", "signal_close", "official_corporate_action_in_window", ["息", "減資"], True),
    ("1808.TW", "next_open", "official_corporate_action_in_window", ["息", "減資"], True),
    ("3680.TWO", "signal_close", "adjustment_factor_unverified", [], True),
    ("9933.TW", "signal_close", "signal_price_anchor_mismatch", [], False),
    ("1815.TWO", "signal_close", "signal_price_anchor_mismatch", [], False),
    ("3714.TW", "next_open", "official_corporate_action_in_window", ["減資"], False),
    ("1815.TWO", "signal_close", "official_corporate_action_in_window", ["除權息"], False),
    ("3034.TW", "signal_close", "official_corporate_action_in_window", ["權息"], False),
    ("3034.TW", "next_open", "official_corporate_action_in_window", ["權息", "息"], False),
    ("1808.TW", "signal_close", "official_corporate_action_in_window", ["權", "減資"], False),
    ("1808.TW", "next_open", "official_corporate_action_in_window", ["減資", "減資"], False),
])
def test_v3_reopens_only_new_rules_after_v2(db, symbol, lane, reason, notices, reopen):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.calibration.research_prices import TPEX
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore

    _, job = setup(db, lane=lane)
    window, = active(db, job)
    events = []
    for i, notice in enumerate(notices):
        day = str(date(2026, 6, 3) + timedelta(days=i))
        if notice == "減資":
            events.append({"family": "reduction", "effective_date": day})
        else:
            events.append({"family": "rights", "effective_date": day, "notice": notice}
                          | ({"cash_dividend": 1.5} if notice == "息" else {}))
    observations = [{"request_hash": "b" * 64}] if symbol == "3034.TW" else []
    if symbol == "3260.TWO":
        fields = ["除權息日期", "代號", "權/息", "現金股利", "每仟股無償配股", "現金增資股數", "現金增資認購價", "按持股比例仟股認購"]
        raw = {"stat": "OK", "date": "20260601~20260608", "tables": [{"fields": fields, "totalCount": 1,
               "data": [["115/06/03", "3260", "除權息", "18.00773559", "0", "20000000", "290", "46.22447459"]]}]}
        _, receipt = SourceSnapshotStore(db.get_bind()).record(
            {"provider": "tpex", "url": TPEX + actions.TPEX_DISTRIBUTIONS, "parser_version": PARSER_VERSION,
             "params": {"response": "json", "startDate": "2026/06/01", "endDate": "2026/06/08"}}, raw, db=db)
        observations.append(receipt)
    v2 = {"review_rules_policy": "radar-review-rules-v2"}
    window.scope = window.scope | {"symbol": symbol} | (v2 if lane == "next_open" else {})
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"after": [{"outcome": {"official_event_review": {"events": events},
                     "event_validation_diagnostics": [{"reason": "official_corporate_action_unexplained_benchmark"}]}}],
                     "source_observations": observations} | (v2 if lane == "signal_close" else {})
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    if reopen:
        assert window.state == "pending"
        assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
        claim = claim_work(db, job_id=job.id, slot="window", now=NOW)
        assert claim and claim.work_id == window.id
        finish_work(db, claim, state="needs_review", reason=reason, result=window.result, now=NOW)
        db.commit()
        reconcile_job(db, job.id, now=NOW)
        db.refresh(window)
        assert window.scope["review_rules_policy"] == REVIEW_RULES_POLICY
    assert (window.state, window.retry_at, window.attempt_count) == ("needs_review", None, int(reopen))
    assert "review_rules_policy_scheduled" not in window.scope


@pytest.mark.parametrize(("free_shares", "expected_state"), [("0 股", "needs_review"), ("100 股", "pending")])
def test_v3_checks_archived_distribution_before_reopening_next_open(db, free_shares, expected_state):
    from ai_stock_sentinel.calibration.twse_rights_recovery import RIGHTS_DETAIL, TWSE
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore
    from test_signal_mixed_distribution import BONUS, CASH, FREE, ISSUE

    _, job = setup(db, lane="next_open")
    window, = active(db, job)
    store = SourceSnapshotStore(db.get_bind())
    events, observations = [], []
    for day, notice in [(date(2026, 6, 3), "權息"), (date(2026, 6, 4), "權")]:
        row = {"股票代號": "3706", CASH: "0 元／股", FREE: "0 股", BONUS: "0 股", ISSUE: "1000 股",
               "每股認購金額": "35 元／股", "按股東持股比例每千股認購": "34 股"}
        if notice == "權息":
            row.update({CASH: "2 元／股", FREE: free_shares,
                        "a. 公開承銷": "0 股", "b. 員工認購": "0 股", "c. 原股東認購": "1000 股"})
        raw = {"stat": "OK", "fields": list(row), "data": [list(row.values())]}
        _, receipt = store.record({"provider": "twse", "url": TWSE + RIGHTS_DETAIL, "parser_version": PARSER_VERSION,
                                   "params": {"response": "json", "STK_NO": "3706", "T1": day.strftime("%Y%m%d")}},
                                  raw, db=db)
        observations.append(receipt)
        events.append({"family": "rights", "notice": notice, "effective_date": str(day)})

    reason = "official_corporate_action_in_window"
    window.scope = window.scope | {"symbol": "3706.TW", "review_rules_policy": "radar-review-rules-v2"}
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"source_observations": observations,
                     "after": [{"outcome": {"official_event_review": {"events": events}}}]}
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    assert window.state == expected_state
    if expected_state == "needs_review":
        assert (window.reason, window.retry_at) == (reason, None)
        assert "review_rules_policy_scheduled" not in window.scope
    else:
        assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY


@pytest.mark.parametrize("paid", [True, False])
def test_archived_otc_paid_terms_are_bound_to_the_reported_stock_and_day(db, paid):
    from ai_stock_sentinel.calibration.official_corporate_actions import TPEX_DISTRIBUTIONS
    from ai_stock_sentinel.calibration.research_prices import TPEX
    from ai_stock_sentinel.daily_radar.rights_price_replay import _recorded_cash_issue, _recorded_settleable_action
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore

    signal, day, target = map(date.fromisoformat, ("2026-06-01", "2026-06-04", "2026-06-08"))
    fields = ["除權息日期", "代號", "權/息", "現金股利", "每仟股無償配股", "現金增資股數", "現金增資認購價", "按持股比例仟股認購"]
    row = ["115/06/04", "8042", "除權", "0", "0" if paid else "100", "1000" if paid else "0",
           "35" if paid else "0", "34" if paid else "0"]
    report = {"stat": "OK", "date": "20260601~20260608", "tables": [{"fields": fields, "data": [row], "totalCount": 1}]}
    _, proof = SourceSnapshotStore(db.get_bind()).record(
        {"provider": "tpex", "url": TPEX + TPEX_DISTRIBUTIONS, "parser_version": PARSER_VERSION,
         "params": {"response": "json", "startDate": "2026/06/01", "endDate": "2026/06/08"}}, report, db=db)
    event = {"family": "rights", "notice": "除權", "effective_date": str(day)}
    result = {"after": [{"outcome": {"official_event_review": {"events": [event]}}}], "source_observations": [proof]}
    assert _recorded_cash_issue(db, result, "8042.TWO", signal, target) is paid
    assert _recorded_settleable_action(db, result, "8042.TWO", signal, target)
    assert not _recorded_cash_issue(db, result, "8041.TWO", signal, target)
    assert not _recorded_settleable_action(db, result, "8041.TWO", signal, target)
    event["effective_date"] = str(target)
    assert not _recorded_cash_issue(db, result, "8042.TWO", signal, target)
    assert not _recorded_settleable_action(db, result, "8042.TWO", signal, target)


@pytest.mark.parametrize('lane', ['signal_close', 'next_open'])
@pytest.mark.parametrize('ordinary_dividend', [False, True])
def test_parked_twse_mixed_issue_is_reopened_once(replay_db, lane, ordinary_dividend):
    db = replay_db
    _, job = setup(db, lane=lane)
    window, = active(db, job)
    day = window.scope['expected_target_date']
    reason = 'official_corporate_action_in_window'
    window.state, window.reason, window.retry_at = 'needs_review', reason, None
    events = [{'effective_date': day, 'family': 'rights', 'notice': '權息'}]
    if ordinary_dividend:
        events.append({'effective_date': str(date.fromisoformat(day) - timedelta(days=3)),
                       'family': 'rights', 'notice': '息', 'cash_dividend': 2.})
    window.result = {'source_observations': [{'request_hash': 'a' * 64, 'snapshot_sha256': 'b' * 64}],
        'after': [{'outcome': {'official_event_review': {'events': events}}}]}
    db.commit()
    db.autoflush = False
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    assert window.state == 'pending' and window.scope.get('mixed_issue_policy')
    window.state, window.reason, window.retry_at = 'needs_review', reason, None
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    assert window.state == 'needs_review' and window.retry_at is None


@pytest.mark.parametrize(("lane", "symbol", "reason", "result_factory", "expect_reopen"), [
    ("next_open", "3714.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {
         "official_event_review": {"events": [{"family": "reduction", "effective_date": day}]},
         "event_validation_diagnostics": [{"stage": "official_corporate_action", "reason": "official_corporate_action_unexplained_benchmark"}],
     }}]}, True),
    ("next_open", "2890.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {
         "official_event_review": {"events": [{"family": "rights", "notice": "權", "effective_date": day}]},
         "event_validation_diagnostics": [],
     }}]}, True),
    ("next_open", "3706.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {
         "official_event_review": {"events": [
             {"family": "rights", "notice": "權息", "effective_date": str(date.fromisoformat(day) - timedelta(days=2))},
             {"family": "rights", "notice": "權", "effective_date": day},
         ]},
         "event_validation_diagnostics": [{"stage": "official_rights_recovery", "reason": "twse_rights_single_cash_issue_required"}],
     }}]}, True),
    ("signal_close", "1815.TWO", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {
         "official_event_review": {"events": [{"family": "rights", "notice": "除權息", "effective_date": day}]},
     }}]}, True),
    ("signal_close", "1808.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {
         "official_event_review": {"events": [{"family": "reduction", "effective_date": day}]},
     }}]}, True),
    ("signal_close", "2345.TW", "adjustment_factor_unverified", lambda _day: {}, True),
    ("signal_close", "3680.TWO", "adjustment_factor_unverified", lambda _day: {}, True),
    ("next_open", "3680.TWO", "adjustment_factor_unverified", lambda _day: {}, False),
    ("signal_close", "2890.TW", "signal_price_anchor_mismatch", lambda _day: {}, True),
    ("signal_close", "1808.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {"official_event_review": {"events": [
         {"family": "reduction", "effective_date": day},
         {"family": "reduction", "start_date": day, "effective_date": str(date.fromisoformat(day) + timedelta(days=1))},
     ]}}}]}, False),
    ("next_open", "3706.TW", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {"official_event_review": {"events": [
         {"family": "rights", "notice": "權息", "effective_date": day},
         {"family": "rights", "notice": "權", "effective_date": day},
     ]}, "event_validation_diagnostics": [{"reason": "official_corporate_action_unexplained_benchmark"}]}}]}, False),
    ("signal_close", "1815.TWO", "official_corporate_action_in_window",
     lambda day: {"after": [{"outcome": {"official_event_review": {"events": [
         {"family": "rights", "notice": "除權息", "effective_date": day},
         {"family": "rights", "notice": "除息", "effective_date": str(date.fromisoformat(day) - timedelta(days=3)),
          "cash_dividend": 2},
     ]}}}]}, False),
])
def test_review_rules_policy_reopens_eligible_windows_once(replay_db, lane, symbol, reason, result_factory, expect_reopen):
    db = replay_db
    _, job = setup(db, lane=lane)
    window, = active(db, job)
    day = window.scope["expected_target_date"]
    window.scope = window.scope | {"symbol": symbol}
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = result_factory(day)
    db.commit()
    db.autoflush = False
    reconcile_job(db, job.id, now=NOW)
    db.refresh(window)
    if expect_reopen:
        assert window.state == "pending" and window.attempt_count == 0
        assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
        assert "review_rules_policy" not in window.scope
        claim = claim_work(db, job_id=job.id, slot="window", now=NOW)
        assert claim is not None and claim.work_id == window.id
        finish_work(db, claim, state="needs_review", reason=reason, result=window.result, now=NOW)
        db.commit()
        reconcile_job(db, job.id, now=NOW)
        db.refresh(window)
        assert window.attempt_count == 1 and window.scope["review_rules_policy"] == REVIEW_RULES_POLICY
        assert "review_rules_policy_scheduled" not in window.scope
    assert window.state == "needs_review" and window.retry_at is None


@pytest.mark.parametrize("reason", ["adjustment_factor_unverified", "signal_price_anchor_mismatch"])
def test_scheduled_review_survives_inventory_before_claim_and_during_price_wait(replay_db, reason):
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult

    db = replay_db
    candidate, job = setup(db)
    window, = active(db, job)
    snapshot, = forward_validation_candidates_from_runs(db, market="TW", candidate_ids=[candidate.id])
    outcome = bind_validation_input(snapshot, {"outcome": {"expected_target_date": str(DAY)}})["outcome"]
    db.add(DailyRadarForwardValidationResult(
        candidate_id=candidate.id, validation_version=window.scope["validation_version"],
        window_days=5, signal_date=candidate.run.run_date, benchmark_symbol="TAIEX",
        evaluation_as_of_date=DAY, status="skipped", skip_reason=reason, outcome=outcome,
    ))
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    db.commit()
    db.autoflush = False
    item, = (i for i in inventory_items(db, as_of_date=DAY)
             if i["return_basis"] == "signal_close" and i["window_days"] == 5)
    assert (item["state"], item["reason"], item["next_action"]) == ("retryable", reason, "needs_review")

    if db.get_bind().dialect.name == "postgresql":
        assert_reconcile_skips_locked_window(db, job, window)
    reconcile_job(db, job.id, now=NOW)
    assert (window.state, window.attempt_count) == ("pending", 0)
    rescan = NOW + timedelta(minutes=51)
    reconcile_job(db, job.id, now=rescan)
    assert job.scope["window_inventory_audited_at"] == rescan.isoformat()
    assert (window.state, window.attempt_count) == ("pending", 0)
    assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
    assert "review_rules_policy" not in window.scope

    claim = claim_work(db, job_id=job.id, slot="window", now=rescan)
    assert claim is not None and claim.work_id == window.id
    db.refresh(window)
    assert window.attempt_count == 1
    next_scan = rescan + timedelta(minutes=51)
    retry_at = next_scan + timedelta(minutes=2)
    finish_work(db, claim, state="waiting_provider", reason="validation_price_source_unavailable",
                retry_at=retry_at, now=rescan)
    db.commit()
    reconcile_job(db, job.id, now=next_scan)
    assert job.scope["window_inventory_audited_at"] == next_scan.isoformat()
    assert (window.state, window.reason, aware(window.retry_at)) == (
        "waiting_provider", "validation_price_source_unavailable", retry_at)
    assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
    assert "review_rules_policy" not in window.scope
    assert claim_work(db, job_id=job.id, slot="window", now=next_scan) is None

    claim = claim_work(db, job_id=job.id, slot="window", now=retry_at)
    assert claim is not None and claim.work_id == window.id
    finish_work(db, claim, state="needs_review", reason=reason, now=retry_at)
    db.commit()
    reconcile_job(db, job.id, now=retry_at + timedelta(minutes=51))
    assert (window.state, window.reason, window.retry_at, window.attempt_count) == ("needs_review", reason, None, 2)
    assert window.scope["review_rules_policy"] == REVIEW_RULES_POLICY
    assert "review_rules_policy_scheduled" not in window.scope


@pytest.mark.parametrize("already_reviewed", [False, True])
def test_reduction_with_face_value_change_stays_parked_during_stock_day_cooldown(replay_db, already_reviewed):
    from ai_stock_sentinel.calibration.research_prices import STOCK_URL
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs, upsert_forward_validation_results
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION
    from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
    from ai_stock_sentinel.daily_radar.work_queue import ensure_work

    db = replay_db
    candidate, job = setup(db)
    window, = active(db, job)
    snapshot, = forward_validation_candidates_from_runs(db, market="TW", candidate_ids=[candidate.id])
    cal = calendar(candidate.run.run_date, DAY)
    events = [
        {"family": "reduction", "effective_date": "2026-06-04", "start_date": "2026-06-02",
         "action": {"type": "cash_reduction", "halt_start": "2026-06-02", "effective_date": "2026-06-04"}},
        {"family": "face_value", "effective_date": str(DAY)},
    ]
    official = OfficialPriceEvidence({}, {}, events, event_coverage=frozenset(map(str, cal.sessions)),
                                     retryable_price_dates=frozenset({str(DAY)}))
    row, = _collect_locked_signal_prices(
        [snapshot], None, calendar=cal, request=SimpleNamespace(windows=[5], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: official, fetch_prices=lambda *args, **kwargs: {},
    )
    reason = "official_corporate_action_in_window"
    assert row["skip_reason"] == reason and row["outcome"]["official_event_review"]["events"] == events
    upsert_forward_validation_results(db, [row])
    request = {"provider": "twse", "url": STOCK_URL, "parser_version": PARSER_VERSION,
               "params": {"date": "20260601", "stockNo": "2330"}}
    deadline = NOW + timedelta(hours=2)
    capture = ensure_work(db, identity={"request": request}, stage="source-capture", lane="source",
                          scope={"request": request}, run_date=None, input_revision="a" * 64,
                          state="waiting_provider", retry_at=deadline)
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"after": [row], "source_dependencies": {capture.work_key: deadline.isoformat()}}
    if already_reviewed:
        window.result = window.result | {"review_rules_policy": REVIEW_RULES_POLICY}
    db.commit()
    rescan = NOW + timedelta(minutes=51)
    for now in (NOW, rescan):
        reconcile_job(db, job.id, now=now)
        assert (window.state, window.reason, window.retry_at, window.attempt_count) == ("needs_review", reason, None, 0)
        assert "review_rules_policy_scheduled" not in window.scope
    assert job.scope["window_inventory_audited_at"] == rescan.isoformat()


@pytest.mark.parametrize(("lane", "symbol", "reason", "event_day", "expected"), [
    ("next_open", "1815.TWO", "official_corporate_action_in_window", "2026-06-02", True),
    ("next_open", "1815.TWO", "official_corporate_action_in_window", "2026-06-03", False),
    ("signal_close", "3680.TWO", "adjustment_factor_unverified", None, True),
    ("signal_close", "2345.TW", "adjustment_factor_unverified", None, True),
    ("signal_close", "9933.TW", "signal_price_anchor_mismatch", None, True),
    ("signal_close", "1815.TWO", "signal_price_anchor_mismatch", None, True),
    ("next_open", "1815.TWO", "signal_price_anchor_mismatch", None, False),
    ("signal_close", "8908.TWO", "official_validation_price_missing", None, True),
    ("next_open", "8908.TWO", "official_validation_price_missing", None, True),
    ("signal_close", "2323.TW", "validation_price_source_unavailable", None, True),
    ("signal_close", "2323.TW", "official_validation_price_missing", None, False),
    ("next_open", "3680.TWO", "adjustment_factor_unverified", None, False),
])
@pytest.mark.parametrize("policy", ["radar-review-rules-v3", "radar-review-rules-v5"])
def test_reconciles_affected_prior_windows_once(db, lane, symbol, reason, event_day, expected, policy):
    if policy == "radar-review-rules-v5":
        expected = lane == "signal_close" and reason == "adjustment_factor_unverified"
    _, job = setup(db, lane=lane)
    window, = active(db, job)
    events = [{"family": "rights", "notice": "除權息", "effective_date": event_day}] if event_day else []
    window.scope = window.scope | {"symbol": symbol}
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"review_rules_policy": policy, "after": [
        {"skip_reason": reason, "outcome": {"official_event_review": {"events": events}}}]}
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    if expected:
        assert window.state == "pending" and window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
        claim = claim_work(db, job_id=job.id, slot="window", now=NOW)
        assert claim and claim.work_id == window.id
        finish_work(db, claim, state="needs_review", reason=reason, result=window.result, now=NOW)
        db.commit()
        reconcile_job(db, job.id, now=NOW)
        assert window.scope["review_rules_policy"] == REVIEW_RULES_POLICY
    assert (window.state, window.retry_at, window.attempt_count) == ("needs_review", None, int(expected))


@pytest.mark.parametrize("companion", ["息", "變更面額"])
def test_v4_replays_supported_twse_reduction_parked_on_missing_source(db, companion):
    _, job = setup(db, lane="signal_close")
    window, = active(db, job)
    reason = "official_corporate_action_in_window"
    events = [{"family": "reduction", "effective_date": "2026-06-05", "start_date": "2026-06-04",
               "action": {"type": "cash_reduction", "halt_start": "2026-06-04", "effective_date": "2026-06-05"}},
              {"family": "rights" if companion == "息" else "face_value", "notice": companion,
               "cash_dividend": 2, "effective_date": "2026-06-02"}]
    window.state, window.reason, window.retry_at = "needs_review", reason, None
    window.result = {"review_rules_policy": "radar-review-rules-v3",
                     "collection_gap": "validation_price_source_unavailable",
                     "after": [{"outcome": {"official_event_review": {"events": events}}}]}
    db.commit()
    reconcile_job(db, job.id, now=NOW)
    assert window.state == ("pending" if companion == "息" else "needs_review")
