from datetime import date
import pytest
from sqlalchemy import select
from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.daily_radar.rights_price_replay import REVIEW_RULES_POLICY, reopen_reviewed_action
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult,RadarWorkItem
from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results,FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.jobs import create_job,unit
from ai_stock_sentinel.daily_radar.work_queue import claim_work, ensure_work, finish_work
from test_radar_jobs import db,NOW
from test_daily_radar_forward_validation import _add_run,_add_candidate


@pytest.mark.parametrize("code,notice,case", [
    ("9906", "權", "pure"), ("9906", "權", "later"), ("9906", "權", "no_detail"),
    ("9906", "權", "damaged"), ("9906", "權", "next_open"), ("9906", "權", "other_reason"),
    ("9906", "權", "next_session"), ("9906", "權", "wrong_calendar"), ("9906", "權", "missing_notice"),
    ("9933", "權息", "mixed"), ("8021", "權", "paid"), ("2614", "權息", "mixed_issue"),
    ("2890", "權", "paid"),
])
def test_v5_reopens_only_recorded_pure_distribution_once(code, notice, case, monkeypatch):
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore, fingerprint
    from test_signal_mixed_distribution import BONUS, CASH, FREE, ISSUE

    snapshots, observations = {}, []

    def record(path, params, payload):
        request = {"provider": "twse", "url": twse.TWSE + path, "parser_version": PARSER_VERSION,
                   "params": {"response": "json", **params}}
        snapshot = SimpleNamespace(id=len(snapshots) + 1, request=request, request_hash=fingerprint(request),
                                   payload=payload, payload_hash=fingerprint(payload), captured_at=NOW, expires_at=NOW)
        snapshots[snapshot.id] = snapshot
        observations.append(SourceSnapshotStore._read(snapshot)[1])

    ex = "20260911" if case in ("later", "next_session", "wrong_calendar") else "20260910"
    record(twse.EX_RIGHTS, {"startDate": "20260901", "endDate": "20260930"},
           {"stat": "OK", "strDate": "20260901", "endDate": "20260930",
            "fields": ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"],
            "data": [[f"115年09月{ex[-2:]}日", code, "100", notice, f"{code},{ex}"]]})
    detail = {"股票代號": code, CASH: "1 元／股" if notice == "權息" else "0 元／股",
              FREE: "0 股" if case == "paid" else "8.5 股", BONUS: "0 股", ISSUE: "0 股",
              "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
    if case in ("paid", "mixed_issue"):
        detail.update({ISSUE: "1000 股", "每股認購金額": "35 元／股", "按股東持股比例每千股認購": "34 股"})
    if case != "no_detail":
        record(twse.RIGHTS_DETAIL, {"STK_NO": code, "T1": ex},
               {"stat": "OK", "fields": list(detail), "data": [list(detail.values())]})
    if case == "damaged":
        snapshots[1].payload["data"][0][2] = "101"
    if case == "missing_notice":
        observations.pop(0)
    scope = {"symbol": code + ".TW", "signal_date": "2026-09-09", "expected_target_date": "2026-12-09"}
    if case in ("next_session", "wrong_calendar"):
        sessions = [date(2026, 9, 9), date(2026, 9, 11), date(2026, 12, 9)]
        revision = fingerprint(list(map(str, sessions))) if case == "next_session" else "f" * 64
        scope.update(calendar_revision=revision, as_of_date="2026-12-10", window_days=2)
        monkeypatch.setattr("ai_stock_sentinel.daily_radar.trading_calendar.load_calendar",
                            lambda *a, **kw: SimpleNamespace(sessions=sessions))
    window = SimpleNamespace(id=1, state="needs_review", scope=scope, attempt_count=1, retry_at=None,
                             lane="next_open" if case == "next_open" else "signal_close",
                             reason="adjustment_factor_unverified" if case == "other_reason" else "signal_price_anchor_mismatch",
                             result={"review_rules_policy": "radar-review-rules-v4", "source_observations": observations})
    store = SimpleNamespace(get=lambda model, key: snapshots.get(key), scalar=lambda stmt: window)
    reopen_reviewed_action(store, window, NOW)
    if case in ("pure", "next_session", "other_reason"):
        assert window.state == "pending"
        assert window.scope["review_rules_policy_scheduled"] == "radar-review-rules-v6"
        window.scope["review_rules_policy"] = window.scope.pop("review_rules_policy_scheduled")
        window.state, window.reason, window.retry_at = "needs_review", "signal_price_anchor_mismatch", None
        reopen_reviewed_action(store, window, NOW)
    assert window.state == "needs_review" and "review_rules_policy_scheduled" not in window.scope


@pytest.mark.parametrize("policy", ["radar-review-rules-v2", "radar-review-rules-v3", "radar-review-rules-v4"])
def test_prior_anchor_replay_is_consumed_once_and_v4_requires_new_evidence(policy):
    from types import SimpleNamespace
    scope = {"symbol": "9933.TW", "signal_date": "2026-09-07", "expected_target_date": "2026-09-08",
             "review_rules_policy": policy}
    reason = "signal_price_anchor_mismatch"
    window = SimpleNamespace(id=1, state="needs_review", scope=scope, attempt_count=1, retry_at=None,
                             reason=reason, lane="signal_close", result={"after": [{"skip_reason": reason}]})
    store = SimpleNamespace(scalar=lambda stmt: window)
    reopen_reviewed_action(store, window, NOW)
    if policy != "radar-review-rules-v4":
        assert window.state == "pending"
        assert window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
        window.scope["review_rules_policy"] = window.scope.pop("review_rules_policy_scheduled")
        window.state, window.reason = "needs_review", reason
        reopen_reviewed_action(store, window, NOW)
    assert window.state == "needs_review" and "review_rules_policy_scheduled" not in window.scope


@pytest.mark.parametrize("case,reopen", [
    ("missing_first_reduction", True), ("missing_last_face_value", True), ("partial_rights", True),
    ("complete", False), ("covering_report", False), ("no_action", False), ("wrong_action", False),
    ("wrong_symbol", False), ("wrong_date", False), ("no_cash", False), ("bad_ratio", False),
    ("v3", False), ("current", False), ("already_scheduled", False), ("next_open", False),
    ("otc", False), ("other_gap", False), ("other_reason", False),
])
def test_v2_reduction_replays_only_once_for_missing_twse_reports(db, case, reopen):
    scope = {"signal_date": "2026-10-30", "expected_target_date": "2026-11-27",
             "symbol": "1808.TWO" if case == "otc" else "1808.TW"}
    if case == "already_scheduled":
        scope["review_rules_policy_scheduled"] = REVIEW_RULES_POLICY
    window = ensure_work(db, identity=scope, stage="window", run_date=date(2026, 11, 27),
                         lane="next_open" if case == "next_open" else "signal_close", scope=scope,
                         input_revision="a" * 64, state="needs_review", retry_at=NOW)
    event = {"family": "reduction", "effective_date": "2026-11-12", "start_date": "2026-11-02"}
    if case != "no_action":
        event["action"] = {"type": "stock_distribution" if case == "wrong_action" else "cash_reduction",
                           "effective_date": event["effective_date"], "halt_start": event["start_date"],
                           "symbol": scope["symbol"], "share_ratio": .8, "cash_per_share": 2, "previous_close": 100}
        event["action"].update({"wrong_symbol": {"symbol": "2323.TW"}, "wrong_date": {"effective_date": "2026-10-29"},
                                "no_cash": {"cash_per_share": 0}, "bad_ratio": {"share_ratio": 1}}.get(case, {}))
    observations = []
    for path in (twse.EX_RIGHTS, twse.REDUCTION, twse.FACE_VALUE):
        periods = [("20261030", "20261031"), ("20261101", "20261127")]
        if case == "covering_report":
            periods = [("20261001", "20261130")]
        elif path == twse.EX_RIGHTS and case == "partial_rights":
            periods[0] = ("20261031", "20261031")
        elif path == twse.FACE_VALUE and case == "missing_last_face_value":
            periods.pop()
        elif path == twse.REDUCTION and case not in {"complete", "partial_rights", "missing_last_face_value"}:
            periods.pop(0)
        for start, end in periods:
            observations.append({"source_url": f"{twse.TWSE}{path}?response=json&startDate={start}&endDate={end}"})
    reason = "other" if case == "other_reason" else "official_corporate_action_in_window"
    policy = {"v3": "radar-review-rules-v3", "current": REVIEW_RULES_POLICY}.get(case, "radar-review-rules-v2")
    window.reason, window.retry_at = reason, None
    window.result = {"review_rules_policy": policy, "source_observations": observations,
                     "collection_gap": "other" if case == "other_gap" else None,
                     "after": [{"outcome": {"official_event_review": {"events": [event]}}}]}
    db.commit()
    reopen_reviewed_action(db, window, NOW)
    db.commit()
    if reopen:
        assert window.state == "pending" and window.scope["review_rules_policy_scheduled"] == REVIEW_RULES_POLICY
        claim = claim_work(db, work_id=window.id, now=NOW)
        finish_work(db, claim, state="needs_review", reason=reason, result=window.result, now=NOW)
        db.commit()
        assert window.scope["review_rules_policy"] == REVIEW_RULES_POLICY
        reopen_reviewed_action(db, window, NOW)
    assert (window.state, window.retry_at, window.attempt_count) == ("needs_review", None, int(reopen))


def test_older_collected_skip_cannot_replace_newer_validated_outcome(db):
    candidate=_add_candidate(db,_add_run(db));db.commit()
    row={'candidate_id':candidate.id,'signal_date':'2026-06-01','window_days':5,'validation_version':FORWARD_VALIDATION_VERSION,
        'benchmark_symbol':'TAIEX','evaluation_as_of_date':'2026-06-09','target_date':'2026-06-08','status':'validated','skip_reason':None,'outcome':{}}
    upsert_forward_validation_results(db,[row]);db.commit()
    key=(candidate.id,5,FORWARD_VALIDATION_VERSION)
    old=row|{'evaluation_as_of_date':'2026-06-08','target_date':None,'status':'skipped','skip_reason':'missing_future_price'}
    written=upsert_forward_validation_results(db,[old],expected_revisions={key:None})
    db.commit()
    saved=db.scalar(select(DailyRadarForwardValidationResult))
    assert written['records_written']==0 and saved.status=='validated' and saved.evaluation_as_of_date==date(2026,6,9)


def test_required_scoring_is_claimed_before_slow_auxiliary(db):
    job=create_job(db,run_date=date(2026,11,6),lanes=['publication'],now=NOW)
    for work in db.scalars(select(RadarWorkItem)):work.state='ready'
    optional=unit(db,job,'avwap',scope={'symbol':'2330.TW'},lane='auxiliary',required=False,now=NOW)
    scoring=unit(db,job,'scoring',now=NOW)
    db.commit()
    claim=claim_work(db,job_id=job.id,now=NOW)
    assert claim.work_id==scoring.id and claim.work_id!=optional.id


def test_result_changed_at_same_cutoff_is_not_overwritten_by_stale_collection(db):
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_result_revision
    candidate=_add_candidate(db,_add_run(db));db.commit()
    key=(candidate.id,5,FORWARD_VALIDATION_VERSION)
    row={'candidate_id':candidate.id,'signal_date':'2026-06-01','window_days':5,'validation_version':FORWARD_VALIDATION_VERSION,
        'benchmark_symbol':'TAIEX','evaluation_as_of_date':'2026-06-08','target_date':None,'status':'skipped',
        'skip_reason':'missing_future_price','outcome':{}}
    upsert_forward_validation_results(db,[row]);db.commit()
    expected=forward_validation_result_revision(db.scalar(select(DailyRadarForwardValidationResult)))
    newer=row|{'status':'validated','target_date':'2026-06-08','skip_reason':None,'outcome':{'corrected':True}}
    upsert_forward_validation_results(db,[newer]);db.commit()
    written=upsert_forward_validation_results(db,[row],expected_revisions={key:expected});db.commit()
    saved=db.scalar(select(DailyRadarForwardValidationResult))
    assert written['records_written']==0 and saved.status=='validated' and saved.outcome=={'corrected':True}


def test_actual_window_acceptance_preserves_a_result_from_a_later_cutoff(db,monkeypatch):
    from types import SimpleNamespace
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.daily_radar.work_queue import WorkClaim
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
    from ai_stock_sentinel.daily_radar.validation_preparation import ValidationPreparation
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun
    from ai_stock_sentinel.daily_radar import validation_execution
    from radar_calendar_support import calendar
    signal,asof=date(2026,6,1),date(2026,6,8)
    candidate=_add_candidate(db,_add_run(db));cid=candidate.id
    proof=calendar(signal,asof)
    db.add(DailyRadarPreparedRun(run_date=asof,market='TW',status='prepared',selected_symbols=[],symbol_count=0,
        universe=[],errors=[],step_statuses={'validation-calendar':proof.payload()}));db.commit()
    candidates=forward_validation_candidates_from_runs(db,market='TW',start_date=signal,end_date=signal)
    old={'candidate_id':cid,'signal_date':str(signal),'window_days':5,'validation_version':FORWARD_VALIDATION_VERSION,
        'benchmark_symbol':'TAIEX','evaluation_as_of_date':str(asof),'target_date':None,'status':'skipped','skip_reason':'missing_future_price','outcome':{}}
    monkeypatch.setattr(validation_execution,'run_signal_close_validation',lambda *a,**k:ValidationPreparation(
        candidates=candidates,outcomes=[old],calendar=proof,as_of_date=asof,return_basis='signal_close'))
    scope={'signal_date':str(signal),'as_of_date':str(asof),'candidate_id':cid,'window_days':5,'return_basis':'signal_close','validation_version':FORWARD_VALIDATION_VERSION}
    claim=WorkClaim(1,'token',1,'a'*64,'window','signal_close',asof,scope)
    collected=WorkHandlers(db).collect_window(claim);db.rollback()
    newer=old|{'evaluation_as_of_date':'2026-06-09','target_date':'2026-06-08','status':'validated','skip_reason':None}
    upsert_forward_validation_results(db,[newer]);db.commit()
    result=collected.apply(db);db.commit()
    assert result['state']=='needs_review' and result['reason']=='newer_validation_result_preserved'
    saved=db.scalar(select(DailyRadarForwardValidationResult))
    assert saved.status=='validated' and saved.evaluation_as_of_date==date(2026,6,9)
