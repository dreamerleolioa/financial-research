from copy import deepcopy
from datetime import date
from types import SimpleNamespace
import pytest
from ai_stock_sentinel.daily_radar.trading_status import KEY, REASON, VERSION
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from ai_stock_sentinel.daily_radar.schemas import DailyRadarForwardValidationRunRequest
from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
from test_radar_price_acceptance import CANDIDATE, DAYS, bar, official
from test_radar_jobs import db


@pytest.mark.parametrize("archive", [False, True])
def test_durable_otc_window_uses_target_snapshot_or_parks_without_retry(db, monkeypatch, archive):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from ai_stock_sentinel.calibration import research_prices
    from ai_stock_sentinel.daily_radar.durable_providers import CachedForwardPrices
    from ai_stock_sentinel.daily_radar.jobs import create_job, reconcile_job
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore
    from ai_stock_sentinel.daily_radar.work_executor import advance_job
    from ai_stock_sentinel.daily_radar.work_queue import claim_work
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun, RadarWorkItem
    from radar_calendar_support import calendar
    from test_daily_radar_validation_read import add_candidate, add_run
    from test_radar_tpex_trading_status import cmode_snapshot, provider_for

    signal, target = date(2026, 11, 27), date(2026, 12, 4)
    now = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    candidate = add_candidate(db, add_run(db, signal), "8084.TWO")
    candidate.data_dates = {"ohlcv": str(signal)}
    candidate.input_snapshot = candidate.input_snapshot | {"ohlcv": {"close": 100}}
    sessions = calendar(target - timedelta(days=364), target)
    db.add(DailyRadarPreparedRun(run_date=target, market="TW", selected_symbols=[], universe=[], symbol_count=0,
        step_statuses={"validation-calendar": sessions.payload()}))
    db.commit()
    job = create_job(db, run_date=target, lanes=["signal_close"], now=now)
    window, = db.scalars(select(RadarWorkItem).where(RadarWorkItem.stage == "window"))
    window.state, window.reason, window.retry_at = "waiting_provider", "official_validation_price_missing", now
    db.commit()

    store = SourceSnapshotStore(db.get_bind(), clock=lambda: now - timedelta(days=3))
    if archive:
        _, receipt = cmode_snapshot(store, "1151204")
    cmode_snapshot(SourceSnapshotStore(db.get_bind(), clock=lambda: now), "1151207")
    provider, _ = provider_for(cmode_date="1151207")
    monkeypatch.setattr(research_prices, "official_request_get", provider.official_getter)
    monkeypatch.setattr(OfficialPriceCollector, "_collect_range", lambda *args: official([bar(signal, 100)]))
    monkeypatch.setattr(CachedForwardPrices, "fetch", lambda *args, **kw: {})
    assert advance_job(db, job.id, now=now, window_only=True)["advanced_count"] == 1
    db.refresh(window)
    if archive:
        assert (window.state, window.reason) == ("ready", REASON)
        saved, = window.result["after"]
        assert saved["outcome"][KEY]["sources"] == [receipt]
        assert receipt in window.result["source_observations"]
    else:
        reason = "tpex_cmode_historical_snapshot_unavailable"
        assert (window.state, window.reason, window.retry_at) == ("needs_review", reason, None)
        later = now + timedelta(hours=2)
        reconcile_job(db, job.id, now=later, audit=True)
        assert claim_work(db, work_id=window.id, now=later) is None
        db.refresh(window)
        assert (window.state, window.retry_at, window.attempt_count) == ("needs_review", None, 1)


@pytest.mark.parametrize("symbol", ["1725.TW", "4174.TWO"])
@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_target_no_trade_requires_replayable_original_report(symbol, basis):
    from ai_stock_sentinel.daily_radar.readiness import classify_window
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from test_radar_price_acceptance import no_trade_case, evaluate_no_trade_case

    case = no_trade_case(symbol, defect="target")
    c, days, evidence, _, _ = case
    target = days[-1]
    row = evaluate_no_trade_case(case, basis)
    assert (row["status"], row["skip_reason"], row["target_date"]) == ("skipped", "target_session_no_trade", str(target))
    assert "forward_return_pct" not in row["outcome"]
    proof = row["outcome"]["official_target_no_trade"]
    assert proof["version"] == "official-target-no-trade-v1"
    assert proof["source"] == evidence.no_trade_dates[str(target)]
    assert proof["report"] == evidence.no_trade_reports[proof["source"]["source_url"]]

    def matches(value):
        return terminal_evidence_matches(c, value, basis=basis, sessions=days[1:], as_of_date=target)

    assert matches(row)
    assert classify_window(c, row, basis=basis, window=60, as_of_date=target,
                           calendar=SimpleNamespace(sessions=days, through=target))[0] == "terminal"
    for fault in ("hash", "code", "month", "duplicate_param", "price", "missing", "duplicate"):
        bad = deepcopy(row)
        changed = bad["outcome"]["official_target_no_trade"]
        raw, source = changed["report"], changed["source"]
        table = raw["tables"][0] if "tables" in raw else raw
        if fault == "hash":
            source["snapshot_sha256"] = "f" * 64
        elif fault == "code":
            source["source_url"] = source["source_url"].replace(symbol.split(".")[0], "1111")
        elif fault == "month":
            raw["date"] = "20261101"
        elif fault == "duplicate_param":
            source["source_url"] += "&response=json"
        elif fault == "price":
            table["data"][-1][3] = "100"
        elif fault == "missing":
            table["data"].pop()
        else:
            table["data"].append(table["data"][-1])
        table["totalCount" if "tables" in raw else "total"] = len(table["data"])
        if fault != "hash":
            source["snapshot_sha256"] = fingerprint(raw)
        assert not matches(bad)


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_no_trade_terminal_rejects_wrong_calendar_and_survives_late_gap(db, basis):
    from ai_stock_sentinel.daily_radar.forward_validation import (
        exclude_persisted_daily_radar_windows, upsert_forward_validation_results,
    )
    from test_daily_radar_forward_validation import _add_candidate, _add_run
    from test_radar_price_acceptance import no_trade_case, evaluate_no_trade_case

    case = no_trade_case("1725.TW", defect="target")
    c, days, *_ = case
    record = _add_candidate(db, _add_run(db, run_date=days[0]), symbol=c["symbol"])
    c["candidate_id"] = record.id
    row = evaluate_no_trade_case(case, basis)
    calendar = SimpleNamespace(sessions=days, through=days[-1])
    with pytest.raises(ValueError, match="invalid_target_no_trade_evidence"):
        upsert_forward_validation_results(db, [row | {"window_days": 59}], calendar=calendar)
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["records_written"] == 1
    db.flush()
    late = row | {"skip_reason": "official_validation_price_missing", "target_date": None, "outcome": {}}
    assert upsert_forward_validation_results(db, [late], calendar=calendar)["records_written"] == 0
    assert not exclude_persisted_daily_radar_windows(db, {f"id:{record.id}": [60]}, as_of_date=days[-1],
        benchmark_symbol="TAIEX", validation_version=row["validation_version"], calendar=calendar)


def proof(target=DAYS[-1], resume="115/06/05", *, covering=False):
    from ai_stock_sentinel.calibration.official_corporate_actions import TWSE_REDUCTION_DETAIL
    from ai_stock_sentinel.calibration.twse_rights_recovery import REDUCTION
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from ai_stock_sentinel.daily_radar.trading_status import collect_target_suspension
    from urllib.parse import urlencode
    code = CANDIDATE['symbol'].split('.')[0]
    notice = {'恢復買賣日期':resume,'股票代號':code,'減資原因':'退還股款',
              '詳細資料':code+',20260603','停止買賣前收盤價格':100}
    detail = {'股票代號：':code,'停止買賣日期：':'115/06/04','每壹仟股換發新股票：':'800 股',
              '每股退還股款：':'2 元/股','原股每股配發現金股利：':'0 元/股','減資並(有償)現金增資：':'0 股',
              '每股認購金額：':'0 元/股','按股東持股比例每千股認購：':'0 股'}
    def capture(path,params):
        row = {REDUCTION:notice,TWSE_REDUCTION_DETAIL:detail}[path]
        raw = {'stat':'OK','fields':list(row),'data':[list(row.values())]}
        requested = params
        if path == REDUCTION:
            if covering:
                params = params | {'startDate': '20260601', 'endDate': '20260731'}
            raw.update(strDate=params['startDate'],endDate=params['endDate'])
        return raw,{'source_url':'https://www.twse.com.tw'+path+'?'+urlencode(params),
                    'captured_at':'2026-06-04T10:00:00+00:00','snapshot_sha256':fingerprint(raw),
                    **({'requested_subrange':requested} if requested != params else {})}
    return collect_target_suspension(SimpleNamespace(capture_twse_report=capture),CANDIDATE['symbol'],target)


def evaluate(evidence, fetched):
    base=official([bar(DAYS[0],100)])
    source=SimpleNamespace(**(vars(base)|{'target_suspension':evidence}))
    def fetch(*args,**kwargs): fetched.append(1);return {}
    return _collect_locked_signal_prices([CANDIDATE],None,
        calendar=SimpleNamespace(sessions=DAYS,through=DAYS[-1]),
        request=DailyRadarForwardValidationRunRequest(windows=[1]),
        collect_official=lambda *args:source,fetch_prices=fetch)[0]


@pytest.mark.parametrize('covering', [False, True])
def test_proven_target_halt_closes_without_requesting_unusable_prices(covering):
    fetched=[];row=evaluate(proof(covering=covering),fetched)
    assert row['skip_reason']==REASON
    assert row['target_date']==str(DAYS[-1])
    assert fetched==[]
    assert 'forward_return_pct' not in row['outcome']
    assert terminal_evidence_matches(CANDIDATE,row,basis='signal_close',sessions=DAYS[1:],as_of_date=DAYS[-1])


@pytest.mark.parametrize('change', [None, {'symbol':'9999.TW'}, {'target_date':'2026-06-05'},
    {'halt_start':'2026-06-05'},{'resume_date':'2026-06-04'}, {'sources':[]}, {'version':'unknown'}])
def test_missing_wrong_symbol_date_or_unproven_halt_never_closes(change):
    evidence=None if change is None else proof()|change
    row=evaluate(evidence,[])
    assert row['skip_reason']!='target_session_suspended'
    assert row['status']!='validated'


def test_forged_persisted_halt_cannot_pass_terminal_integrity():
    row=evaluate(proof(),[])
    row['outcome'][KEY]['symbol']='9999.TW'
    assert not terminal_evidence_matches(CANDIDATE,row,basis='signal_close',sessions=DAYS[1:],as_of_date=DAYS[-1])


@pytest.mark.parametrize("symbol,target", [("6141.TW", date(2026, 12, 16)), ("4534.TWO", date(2026, 11, 12))])
def test_loss_reduction_halt_closes_target_and_replays_only_matching_reports(symbol, target):
    from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
    from ai_stock_sentinel.daily_radar.trading_status import matches
    from test_next_open_corporate_actions import loss_reduction_case

    case = loss_reduction_case(symbol)
    days = [d for d in case.days if d <= target]
    evidence = OfficialPriceCollector(case.provider, return_basis="signal_close").collect(symbol, days[0], target)
    row, = _collect_locked_signal_prices(
        [case.candidate], None, calendar=SimpleNamespace(sessions=days, through=target),
        request=SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence, fetch_prices=lambda *a, **kw: pytest.fail("unneeded vendor request"))
    assert (row["status"], row["skip_reason"], row["target_date"]) == ("skipped", REASON, str(target))
    proof = row["outcome"][KEY]
    assert proof["event_type"] == "loss_reduction" and proof["resume_date"] == str(case.days[-1])
    assert matches(proof, symbol=symbol, target=target)
    assert not matches(proof | {"event_type": "cash_reduction"}, symbol=symbol, target=target)
    assert not matches(proof, symbol=symbol, target=case.days[-1])
    for basis in ("signal_close", "next_open"):
        assert terminal_evidence_matches(case.candidate, row, basis=basis, sessions=days[1:], as_of_date=target)


def test_committed_suspension_survives_a_late_missing_price_writer(db):
    from sqlalchemy import select
    from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
    from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
    from test_daily_radar_forward_validation import _add_candidate, _add_run
    candidate=_add_candidate(db,_add_run(db,run_date=DAYS[0]),symbol=CANDIDATE['symbol'])
    row=evaluate(proof(),[])|{'candidate_id':candidate.id}
    assert upsert_forward_validation_results(db,[row],calendar=SimpleNamespace(sessions=DAYS))['records_written']==1
    db.commit()
    stale=row|{'skip_reason':'official_validation_price_missing','target_date':None,
              'outcome':{'expected_target_date':str(DAYS[-1])}}
    assert upsert_forward_validation_results(db,[stale],calendar=SimpleNamespace(sessions=DAYS))['records_written']==0
    db.commit()
    saved=db.scalar(select(DailyRadarForwardValidationResult))
    assert saved.skip_reason==REASON and saved.outcome[KEY]==proof()
