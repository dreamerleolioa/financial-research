"""Run prepared scoring with real local archives and the network disabled."""
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from ai_stock_sentinel.daily_radar.input_manifests import collect_execution_inputs, reusable_public_run
from ai_stock_sentinel.daily_radar.readiness import read_readiness
from ai_stock_sentinel.daily_radar.run_router import execute_prepared_scoring
from ai_stock_sentinel.daily_radar.schemas import DailyRadarRefreshStepRequest
from ai_stock_sentinel.daily_radar.scoring import score_daily_radar_record
from ai_stock_sentinel.daily_radar.service import run_daily_radar
from ai_stock_sentinel.db.models import (
    ActiveEtfFund, DailyRadarCandidate, DailyRadarPreparedRun, DailyRadarRun,
    Phase1AvwapSnapshot, RadarInputManifest, RadarRunInput, SharedBackgroundContext, StockRawData, TaiwanDailyBar,
)
from ai_stock_sentinel.db.session import Base
from test_daily_radar_api import (
    _completed_segmented_step_statuses, _market_context, _seed_current_margin, _technical_payload,
)
from test_daily_radar_local_selection_signals import (
    RUN, _bar, _context, _period, _ratios, _snapshot, db,
)


GROWTH, LOSS, NEW = "2330.TW", "2317.TW", "2303.TW"


@pytest.fixture
def prepared(db, monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", "false")
    models = (DailyRadarRun, DailyRadarCandidate, DailyRadarPreparedRun, RadarInputManifest, RadarRunInput)
    Base.metadata.create_all(db.get_bind(), tables=[m.__table__ for m in models])
    symbols = [GROWTH, LOSS, NEW]
    days = [RUN - timedelta(days=n) for n in range(20, -1, -1)]
    market = _market_context()
    market.update(record_date=str(RUN), data_dates={"market_index": str(RUN)})
    market["market"]["data_date"] = str(RUN)
    market["benchmark"] = {"symbol": "TAIEX", "price_history": [
        {"date": str(d), "close": 100} for d in days], "data_dates": market["data_dates"]}
    db.add(DailyRadarPreparedRun(run_date=RUN, market="TW", selected_symbols=symbols,
        symbol_count=len(symbols), universe=[], market_context=market,
        step_statuses=_completed_segmented_step_statuses(RUN)))
    for symbol in symbols:
        technical = _technical_payload(symbol, RUN)
        prices = [86 + i if symbol == GROWTH else 106 for i in range(21)]
        technical["price_history"] = [{"date": str(d), "close": p} for d, p in zip(days, prices)]
        for d, price in zip(days, prices):
            bar = _bar(symbol, d, price, amount=424_000_000)
            if d == RUN:
                bar.open, bar.high, bar.low, bar.volume = 100, 108, 98, 4_000_000
            db.add(bar)
        db.add(StockRawData(symbol=symbol, record_date=RUN, raw_data_is_final=True,
            technical=technical, fundamental={"industry": "electronics"},
            institutional={"institutional_flow": {"three_party_net_shares": 1_000_000,
                "consecutive_positive_days": 3, "flow_state": "buying", "net_flow_to_avg_volume": 0.5},
                "data_dates": {"institutional_flow": str(RUN)}}))
        _seed_current_margin(db, RUN, {"latest_margin_balance": 400, "margin_balance_delta_pct": 1}, symbol)
    db.add_all(_period(GROWTH, i, i - 2) for i in range(3, 7))
    loss = _period(LOSS, 6, cumulative=-1)
    db.add_all([loss, _period(NEW, 6, cumulative=1), _context(GROWTH, 10, _ratios(50, 60, 25)),
                _context(GROWTH, 3, _ratios(51, 61, 24)), _context(GROWTH, 0, {
                    "latest_daily_lending_volume": 100, "lending_volume_delta": 50}, kind="lending")])
    db.add(Phase1AvwapSnapshot(symbol=GROWTH, data_date=RUN, payload={"anchors": {
        "high_volume_60d": {"available": True, "avwap": 105, "distance_to_avwap_pct": 0.95}}}))
    scale = {str(i): 100 for i in range(2330, 2335)}
    for code, before, after in (
        ("00980A", scale, dict.fromkeys(scale, 200)),
        ("00981A", {"2330": 10, "2303": 10}, {"2330": 20, "2303": 10}),
        ("00982A", {"2330": 30, "2303": 10}, {"2330": 40, "2303": 10}),
    ):
        fund = ActiveEtfFund(fund_code=code, name=code, source_provider="moneydj", source_url="fixture")
        db.add_all([_snapshot(fund, RUN - timedelta(days=2), before),
                    _snapshot(fund, RUN - timedelta(days=1), after)])
    db.commit()
    return loss, fund


def _score(db):
    run = execute_prepared_scoring(db, payload=DailyRadarRefreshStepRequest(run_date=RUN))
    assert run.status == "completed", run.errors
    return run.run_id


def _manifest(db, run_id):
    return db.get(RadarInputManifest, db.get(RadarRunInput, run_id).manifest_id)


@pytest.mark.parametrize("snapshots", [False, True])
def test_local_selection_reaches_prefilter_scoring_and_projection(db, prepared, monkeypatch, snapshots):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", str(snapshots).lower())
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM phase1_avwap_snapshots" in statement:
            queries.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        run_id = _score(db)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert len(queries) == 1
    candidates = {c.symbol: c for c in db.scalars(select(DailyRadarCandidate).where(
        DailyRadarCandidate.run_id == run_id))}
    assert {s for s, c in candidates.items() if c.selection_status == "selected"} == {GROWTH, NEW}
    loss = candidates[LOSS]
    assert (loss.selection_status, loss.shadow_cohort) == ("shadow", "comparable")
    assert [r["code"] for r in loss.prefilter_reasons] == ["fundamental_loss"]
    assert candidates[NEW].input_snapshot["selection_signals"]["fundamental"]["status"] == "pending_history"
    snapshot, breakdown = candidates[GROWTH].input_snapshot, candidates[GROWTH].score_breakdown
    replay = snapshot["replay_input"]
    signals = replay["record"]["selection_signals"]
    assert signals == snapshot["selection_signals"]
    assert signals["fundamental"]["pe_current"] == 106 / 10
    assert signals["active_etf"]["active_buy_fund_count"] == 2
    assert signals["active_etf"]["scale_filtered_count"] == 1
    assert signals["chip"]["thousand_lot_delta_pct_pts"] == 1
    assert signals["peer_strength"]["industry_peer_count"] == 3
    assert {"cross_confirmation_fundamental_growth", "cross_confirmation_peer_strength",
            "cross_confirmation_active_etf", "institutional_active_etf_consensus",
            "institutional_major_holders_rising", "risk_lending_pressure",
            "support_retest_avwap_support"} <= set(breakdown["selection_rule_codes"])
    assert breakdown["cross_confirmation"]["score"] == 14
    assert score_daily_radar_record(replay["record"], market_context=replay["market_context"],
        prefilter_result=replay["prefilter_result"])["score_breakdown"] == breakdown
    if snapshots:
        inputs = _manifest(db, run_id).payload["inputs"]
        assert inputs["versions"] == {
            "scoring": "daily-radar-scoring-v3.2", "rules": "daily-radar-rules-v3.2",
            "config": "daily-radar-scoring-config-v3", "selection": "quality-selection-v2",
        }
        frozen = inputs["records"]
        assert {r["symbol"]: r["selection_signals"] for r in frozen} == {
            s: c.input_snapshot["replay_input"]["record"]["selection_signals"] for s, c in candidates.items()}

    # JSONB paths consumed by radar_validation_projection_v1, including the independent benchmark.
    assert snapshot["ohlcv"]["close"] == 106
    assert [snapshot["indicators"][k] for k in ("support_level", "resistance_level", "ma20", "ma60")] == [
        95, 110, 101, 96]
    assert snapshot["versions"] == {"scoring_version": "daily-radar-scoring-v3.2",
        "rule_version": "daily-radar-rules-v3.2", "config_version": "daily-radar-scoring-config-v3"}
    assert snapshot["selection_version"] == "quality-selection-v2"
    assert snapshot["market_context"]["regime"] == breakdown["market_context"]["details"]["regime"] == "constructive"
    assert replay["market_context"]["benchmark"]["symbol"] == "TAIEX"
    assert breakdown["relative_strength"]["freshness"] == "fresh"
    assert breakdown["relative_strength"]["relative_value"] > 0


def test_prepared_scoring_freezes_event_risk_for_shadow_and_warning_replay(db, prepared, monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "true")
    initial = _score(db)
    db.add_all([
        _context(GROWTH, 0, {"disposals": [
            dict(announce_date=str(RUN), start_date=str(RUN), end_date=str(RUN)),
        ]}, kind="market_surveillance"),
        _context(NEW, 0, {"attentions": [dict(notice_date=str(RUN))]}, kind="market_surveillance"),
        _context(NEW, 0, {"events": [dict(ex_date=str(RUN))]}, kind="upcoming_ex_rights"),
    ])
    db.commit()
    revised = _score(db)
    assert revised != initial
    candidates = {c.symbol: c for c in db.scalars(select(DailyRadarCandidate).where(
        DailyRadarCandidate.run_id == revised))}
    assert candidates[GROWTH].selection_status == "shadow" and candidates[GROWTH].shadow_cohort == "comparable"
    assert [r["code"] for r in candidates[GROWTH].prefilter_reasons] == ["disposal_stock"]
    assert candidates[NEW].selection_status == "selected"
    replay = candidates[NEW].input_snapshot["replay_input"]
    assert replay["record"]["selection_signals"]["event_risk"]["days_to_ex_dividend"] == 0
    breakdown = candidates[NEW].score_breakdown
    assert {"risk_attention_stock", "risk_upcoming_ex_dividend"} <= set(breakdown["selection_rule_codes"])
    assert score_daily_radar_record(replay["record"], market_context=replay["market_context"],
        prefilter_result=replay["prefilter_result"])["score_breakdown"] == breakdown


def test_readiness_reuses_identical_inputs_and_detects_local_revisions(db, prepared, monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "true")
    loss, fund = prepared
    first = _score(db)
    manifest = _manifest(db, first)

    def readiness():
        report = read_readiness(db, run_date=RUN, scope="publication")
        assert report["scoring"]["ready"], report["scoring"]["blockers"]
        return report["scoring"]["input_fingerprint"], report["publication"]["input_manifest"]["matches_current_inputs"]

    assert readiness() == (manifest.fingerprint, True)
    assert reusable_public_run(db, manifest).id == _score(db) == first
    loss.cumulative_eps = 1
    db.commit()
    changed, matches = readiness()
    assert not matches and changed != manifest.fingerprint
    second = _score(db)
    assert second != first and _manifest(db, second).fingerprint == changed
    assert db.get(DailyRadarRun, second).candidate_count == 3
    assert reusable_public_run(db, manifest) is None
    db.add(_snapshot(fund, RUN, {"2330": 40, "2303": 10}))
    db.commit()
    updated, matches = readiness()
    assert not matches and updated != changed
    third = _score(db)
    assert third != second and _manifest(db, third).fingerprint == updated
    assert readiness() == (updated, True)
    assert _score(db) == third


@pytest.mark.parametrize("source", ["previous_week", "lending", "avwap", "peer"])
def test_readiness_detects_changed_local_evidence_with_unchanged_raw_records(db, prepared, monkeypatch, source):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "true")
    original = _score(db)
    if source == "previous_week":
        previous = db.scalars(select(SharedBackgroundContext).where(
            SharedBackgroundContext.context_type == "weekly_major_holders",
            SharedBackgroundContext.as_of_date == RUN - timedelta(days=10))).one()
        previous.payload = _ratios(52, 62, 23)
    elif source == "lending":
        lending = db.scalars(select(SharedBackgroundContext).where(
            SharedBackgroundContext.context_type == "lending")).one()
        lending.payload = lending.payload | {"lending_volume_delta": -10}
    elif source == "avwap":
        snapshot = db.scalars(select(Phase1AvwapSnapshot)).one()
        snapshot.payload = {"anchors": {"high_volume_60d": {
            "available": True, "avwap": 110, "distance_to_avwap_pct": -3.64}}}
    else:
        peer = db.scalars(select(TaiwanDailyBar).where(
            TaiwanDailyBar.symbol == NEW, TaiwanDailyBar.trade_date == RUN - timedelta(days=20))).one()
        peer.open = peer.high = peer.low = peer.close = 100
    db.commit()
    report = read_readiness(db, run_date=RUN, scope="publication")
    assert report["publication"]["input_manifest"]["matches_current_inputs"] is False
    revised = _score(db)
    assert revised != original
    assert _manifest(db, revised).fingerprint == report["scoring"]["input_fingerprint"]


@pytest.mark.parametrize("snapshots", [False, True])
def test_explicit_selection_is_preserved_and_caller_records_remain_unchanged(db, prepared, monkeypatch, snapshots):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", str(snapshots).lower())
    from ai_stock_sentinel.daily_radar.integrity import prepared_scoring_records
    from ai_stock_sentinel.daily_radar.repository import get_shared_background_context_trace_by_symbol

    contexts = get_shared_background_context_trace_by_symbol(db, symbols=[GROWTH, LOSS],
        reference_date=RUN, point_in_time=True)
    rows = db.scalars(select(StockRawData).where(StockRawData.symbol.in_([GROWTH, LOSS]))).all()
    records = prepared_scoring_records(rows, contexts)
    next(row for row in records if row["symbol"] == LOSS)["selection_signals"] = {}
    before = deepcopy(records)
    args = dict(run_date=RUN, market="TW", market_context=_market_context())
    inputs = collect_execution_inputs(db, records=records, background_contexts=contexts, **args)
    assert records == before
    with monkeypatch.context() as frozen:
        frozen.setattr("ai_stock_sentinel.daily_radar.input_manifests.build_local_selection_signals",
                       lambda *a, **k: pytest.fail("reloaded explicit selection signals"))
        assert collect_execution_inputs(db, records=inputs["records"], background_contexts=contexts, **args) == inputs
    run = run_daily_radar(session=db, records=records, allow_fixture_fallback=False,
                          background_contexts_by_symbol=contexts, **args)
    assert records == before and run.candidate_count == 2
    signals = {c.symbol: c.input_snapshot["selection_signals"] for c in db.scalars(select(DailyRadarCandidate))}
    assert signals[LOSS] == {}
    assert signals[GROWTH]["fundamental"]["ttm_eps"] == 10
