from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ai_stock_sentinel.daily_radar import dependencies, read_router
from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.db.models import (
    DailyRadarRun, DailyRadarCandidate, DailyRadarForwardValidationResult,
    DailyRadarPreparedRun, StockRawData,
)
from ai_stock_sentinel.db.session import Base, get_db


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def storage(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:",
                           connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[model.__table__ for model in (
        DailyRadarRun, DailyRadarCandidate, DailyRadarForwardValidationResult,
        DailyRadarPreparedRun, StockRawData,
    )])
    monkeypatch.setattr(dependencies, "_backend_today", lambda: date(2026, 6, 30))
    with Session(engine) as session:
        app = FastAPI()
        app.include_router(read_router.router)
        app.dependency_overrides[get_db] = lambda: session
        with TestClient(app) as client:
            yield session, client, engine
    engine.dispose()


def add_run(session, day=date(2026, 6, 1), *, count=1, market="TW", status="completed"):
    run = DailyRadarRun(run_date=day, market=market, status=status,
        started_at=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc),
        universe_count=count, prefilter_count=count, candidate_count=count, errors=[])
    session.add(run)
    session.flush()
    return run


def add_candidate(session, run, symbol="2330.TW", *, score=90, selection="v1", status="selected"):
    row = DailyRadarCandidate(run_id=run.id, symbol=symbol, name="測試股票",
        primary_bucket="support_retest", secondary_buckets=[], observation_score=score,
        selection_status=status, bucket_scores={}, risk_labels=[], matched_rules=[],
        explanation="觀察", repeat_status="new", score_breakdown={}, data_dates={},
        input_snapshot={"versions": {"scoring_version": "s1", "rule_version": "r1", "config_version": "c1"},
                        "selection_version": selection, "secret": "DO_NOT_EXPOSE"})
    session.add(row)
    session.flush()
    return row


def add_result(session, row, *, status="confirmed", diagnostic=True, window=5,
               version=FORWARD_VALIDATION_VERSION, benchmark_symbol="TAIEX",
               target_date=date(2026, 6, 8), diagnostic_fields=None):
    payload = {"forward_return_pct": 2, "secret": "DO_NOT_EXPOSE"}
    if diagnostic:
        payload["observation_diagnostic"] = {
            "version": "daily-radar-observation-v1", "status": status,
            "lead_trading_days": 3 if status == "confirmed" else None,
            "waiting_max_adverse_excursion_pct": -2,
        } | (diagnostic_fields or {})
    result = DailyRadarForwardValidationResult(candidate_id=row.id, window_days=window,
        validation_version=version, status="validated", signal_date=row.run.run_date,
        target_date=target_date, benchmark_symbol=benchmark_symbol,
        evaluation_as_of_date=target_date, outcome=payload)
    session.add(result)
    certify_results(session, [result])
    return result


def certify_results(session, results=None):
    """Synthetic results in this fixture were evaluated against these inputs."""
    from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
    from ai_stock_sentinel.daily_radar.validation_inputs import bind_validation_input
    from ai_stock_sentinel.daily_radar.window_identity import identity, KEY
    snapshots = {c['candidate_id']: c for c in forward_validation_candidates_from_runs(session, market='TW')}
    results = list(session.scalars(select(DailyRadarForwardValidationResult))) if results is None else results
    for result in results:
        if result.candidate_id in snapshots:
            result.outcome = bind_validation_input(snapshots[result.candidate_id], {'outcome': result.outcome})['outcome']
            days = [result.signal_date+timedelta(days=i) for i in range(1, 100)
                    if (result.signal_date+timedelta(days=i)).weekday()<5][:result.window_days]
            if result.status == 'validated' and days[-1] == result.target_date:
                basis = 'next_open' if result.validation_version.startswith('daily-radar-next-open') else 'signal_close'
                result.outcome = result.outcome | {KEY: identity(result.signal_date, days, basis)}


def test_rejected_calendar_never_falls_back_to_sparse_price_maturity(storage):
    from radar_calendar_support import calendar
    session, client, _ = storage
    add_candidate(session, add_run(session, date(2026, 6, 23)))
    legacy = calendar(date(2026, 6, 1), date(2026, 6, 29)).payload()
    legacy['version'] = 'twse-session-calendar-v1'
    session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 30), market='TW', selected_symbols=[],
        universe=[], symbol_count=0, step_statuses={'validation-calendar': legacy},
        market_context={'benchmark': {'symbol': 'TAIEX', 'price_history': [
            {'date': '2026-06-23', 'close': 100}, {'date': '2026-06-30', 'close': 101}]}}))
    session.commit()
    body = client.get('/daily-radar/validation?lookback_days=90').json()
    stats = groups(body)['all_selected']
    assert stats['immature_observation_count'] == 0
    assert stats['coverage_complete'] is False
    research = body['cohorts'][0]['research_pool_comparison']['5']['cost_scenarios']['0']['selected']
    assert research['immature_count'] == 0
    assert research['coverage_complete'] is False


def add_calendar(session):
    from radar_calendar_support import calendar
    days = [date(2026, 6, 1) + timedelta(days=i) for i in range(30)
            if (date(2026, 6, 1) + timedelta(days=i)).weekday() < 5]
    session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 30), market="TW", status="prepared",
        selected_symbols=[], universe=[], symbol_count=0,
        step_statuses={'validation-calendar': calendar(date(2026, 6, 1), date(2026, 6, 30)).payload()}, errors=[],
        market_context={"benchmark": {"symbol": "TAIEX", "price_history": [
            {"date": day.isoformat(), "close": 1000} for day in days]}}))


def groups(body, window="5", cohort=0):
    return body["cohorts"][cohort]["windows"][window]


def test_newer_conflicting_calendars_block_older_maturity_fallback(storage):
    from radar_calendar_support import calendar

    session, client, _ = storage
    add_candidate(session, add_run(session, date(2026, 6, 19)))
    for day in (22, 29, 30):
        through = date(2026, 6, day)
        closed = (date(2026, 6, 25),) if day == 29 else ()
        proof = calendar(date(2026, 6, 1), through, closed=closed)
        session.add(DailyRadarPreparedRun(run_date=through, market="TW", selected_symbols=[], universe=[],
            step_statuses={"validation-calendar": proof.payload()}))
    session.commit()

    response = client.get("/daily-radar/validation?as_of_date=2026-06-30")
    assert response.status_code == 200
    body = response.json()
    assert body["effective_as_of_date"] is None
    stats = groups(body)["all_selected"]
    assert stats["immature_observation_count"] == 0
    assert stats["data_gap_count"] == 1


def add_long_research_history(session, *, lookback, window, paired_count, gap=False):
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
    from radar_calendar_support import calendar as official_calendar

    end = date(2026, 6, 30)
    start = end - timedelta(days=lookback - 1)
    calendar = [start + timedelta(days=i) for i in range(lookback)
                if (start + timedelta(days=i)).weekday() < 5]
    missing = calendar[paired_count + 2] if gap else None
    for i, signal in enumerate(calendar[:paired_count]):
        run = add_run(session, signal)
        for symbol, status, excess in (("2330.TW", "selected", 2), ("2317.TW", "shadow", 1)):
            candidate = add_candidate(session, run, symbol, status=status)
            if status == "shadow":
                candidate.shadow_cohort = "comparable"
            session.add(DailyRadarForwardValidationResult(
                candidate_id=candidate.id, window_days=window,
                validation_version=RESEARCH_VALIDATION_VERSION, status="validated",
                signal_date=signal, target_date=calendar[i + window], benchmark_symbol="TAIEX",
                evaluation_as_of_date=end,
                outcome={"forward_return_pct": excess + 1, "excess_return_vs_benchmark_pct": excess,
                         "max_adverse_excursion_pct": -2, "return_basis": "next_open",
                         "price_basis": "unadjusted_price"}))
    # Each saved weekly snapshot has the provider's real 120-calendar-day bound;
    # even the 30 newest snapshots cannot cover the longest research sample.
    snapshot_dates = {start + timedelta(days=i) for i in range(0, lookback, 7)} | {end}
    for day in sorted(snapshot_dates):
        session.add(DailyRadarPreparedRun(
            run_date=day, market="TW", status="prepared", selected_symbols=[], universe=[],
            symbol_count=0, step_statuses={'validation-calendar': official_calendar(start,end).payload()}
                if day == end and not gap else {}, errors=[],
            market_context={"benchmark": {"symbol": "TAIEX", "price_history": [
                {"date": d.isoformat(), "close": 1000}
                for d in calendar if day - timedelta(days=120) <= d <= day and d != missing]}}))
    certify_results(session)
    session.commit()
    return end, missing


@pytest.mark.parametrize("lookback,window,paired_count,status", [
    (180, 20, 100, "insufficient_blocks"),
    (365, 20, 200, "estimated"),
    (1095, 40, 400, "estimated"),
    (1095, 60, 600, "estimated"),
])
def test_public_research_confidence_merges_long_calendar_history(
        storage, lookback, window, paired_count, status):
    session, client, engine = storage
    end, _ = add_long_research_history(session, lookback=lookback, window=window, paired_count=paired_count)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    response = client.get(f"/daily-radar/validation?lookback_days={lookback}")
    assert response.status_code == 200
    research = response.json()["cohorts"][0]["research_pool_comparison"][str(window)]
    confidence = research["cost_scenarios"]["0"]["confidence"]
    assert research["calendar_through_date"] == end.isoformat()
    assert confidence["status"] == status
    assert confidence["paired_date_count"] == paired_count
    assert confidence["effective_block_count"] == paired_count // window
    if status == "estimated":
        assert confidence["lower_pct"] == confidence["upper_pct"] == confidence["mean_difference_pct"] == 1
    else:
        assert confidence["lower_pct"] is None and confidence["upper_pct"] is None
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert "DO_NOT_EXPOSE" not in response.text


def test_public_research_long_calendar_gap_still_blocks_confidence(storage):
    session, client, engine = storage
    add_long_research_history(session, lookback=365, window=20, paired_count=200, gap=True)
    research = client.get("/daily-radar/validation?lookback_days=365").json()[
        "cohorts"][0]["research_pool_comparison"]["20"]
    confidence = research["cost_scenarios"]["0"]["confidence"]
    assert confidence["status"] == "incomplete_coverage"
    assert confidence["paired_date_count"] == 0
    assert research['cost_scenarios']['0']['selected']['evaluated_count'] == 0
    assert confidence["lower_pct"] is None and confidence["upper_pct"] is None


def test_raw_dates_cannot_replace_official_calendar_evidence(storage):
    from radar_calendar_support import calendar
    session, client, engine = storage
    end, missing = add_long_research_history(session, lookback=365, window=20, paired_count=200, gap=True)
    session.add(StockRawData(symbol="TAIEX", record_date=end, raw_data_is_final=True,
        technical={"price_history": [{"date": missing.isoformat(), "close": 1000}]}))
    session.commit()
    research = client.get("/daily-radar/validation?lookback_days=365").json()[
        "cohorts"][0]["research_pool_comparison"]["20"]
    assert research["cost_scenarios"]["0"]["confidence"]["status"] == "incomplete_coverage"
    prepared = session.scalar(select(DailyRadarPreparedRun).where(DailyRadarPreparedRun.run_date == end))
    prepared.step_statuses = {'validation-calendar': calendar(end-timedelta(days=364),end).payload()}
    session.commit()
    research = client.get('/daily-radar/validation?lookback_days=365').json()[
        'cohorts'][0]['research_pool_comparison']['20']
    assert research['cost_scenarios']['0']['confidence']['status'] == 'estimated'


def test_calendar_rejects_future_proof_without_certifying_saved_results(storage):
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
    session, client, engine = storage
    candidate = add_candidate(session, add_run(session))
    add_result(session, candidate)
    add_result(session, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    research_result = session.scalar(select(DailyRadarForwardValidationResult).where(
        DailyRadarForwardValidationResult.validation_version == RESEARCH_VALIDATION_VERSION))
    research_result.outcome = research_result.outcome | {
        "excess_return_vs_benchmark_pct": 1, "return_basis": "next_open", "price_basis": "unadjusted_price"}
    add_calendar(session)
    prepared = session.scalar(select(DailyRadarPreparedRun))
    prepared.run_date = date(2026, 6, 1)  # its later embedded dates were not yet observed
    session.commit()
    body = client.get("/daily-radar/validation").json()
    research = body["cohorts"][0]["research_pool_comparison"]["5"]
    assert research["cost_scenarios"]["0"]["confidence"]["status"] == "incomplete_coverage"
    assert body["calendar_through_date"] is None
    assert groups(body)['all_selected']['evaluated_observation_count'] == 0
    assert research['cost_scenarios']['0']['selected']['coverage_complete'] is False


def test_public_validation_includes_medium_term_windows_and_longer_sample_period(storage):
    session, client, engine = storage
    add_candidate(session, add_run(session))
    add_calendar(session)
    session.commit()
    response = client.get("/daily-radar/validation?lookback_days=1095")
    assert response.status_code == 200
    body = response.json()
    assert body["lookback_days"] == 1095
    assert set(body["cohorts"][0]["windows"]) == {"5", "10", "20", "40", "60"}
    assert groups(body, "60")["all_selected"]["immature_observation_count"] == 1


def test_public_research_comparison_separates_versions_and_is_read_only(storage):
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
    session, client, engine = storage
    c = add_candidate(session, add_run(session))
    add_result(session, c)
    add_result(session, c, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    new = session.scalar(select(DailyRadarForwardValidationResult).where(
        DailyRadarForwardValidationResult.validation_version == RESEARCH_VALIDATION_VERSION))
    new.outcome = {"forward_return_pct": 10, "excess_return_vs_benchmark_pct": 8,
                   "max_adverse_excursion_pct": -4, "return_basis": "next_open",
                   "price_basis": "unadjusted_price"}
    certify_results(session, [new])
    add_calendar(session)
    session.commit()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    research = response.json()["cohorts"][0]["research_pool_comparison"]["5"]
    assert research["validation_version"] == RESEARCH_VALIDATION_VERSION
    assert research["cost_scenarios"]["0.5"]["selected"]["median_return_pct"] == 9.5
    assert research["cost_scenarios"]["0"]["selected"]["worst_adverse_excursion_pct"] == -4
    assert research["cost_scenarios"]["0"]["comparable_shadow"]["coverage_status"] == "insufficient"
    confidence = research["cost_scenarios"]["0"]["confidence"]
    assert confidence["status"] == "incomplete_coverage" and confidence["coverage_basis"] == "insufficient"
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert response.json()["cohorts"][0]["pool_comparison"]["5"]["selected"]["median_excess_return_pct"] is None


def test_research_calendar_conflict_does_not_change_legacy_maturity(storage):
    from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
    session, client, engine = storage
    old = add_candidate(session, add_run(session))
    add_result(session, old)
    add_result(session, old, version=RESEARCH_VALIDATION_VERSION)
    new = session.scalar(select(DailyRadarForwardValidationResult).where(
        DailyRadarForwardValidationResult.validation_version == RESEARCH_VALIDATION_VERSION))
    new.target_date = date(2026, 6, 9)  # six sessions after signal, inconsistent with window=5
    add_candidate(session, add_run(session, date(2026, 6, 25)), "2317.TW")
    add_calendar(session)
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert body["calendar_through_date"] == "2026-06-30"
    assert groups(body)["all_selected"]["immature_observation_count"] == 1


def test_pool_comparison_reads_comparable_shadow_only_without_writes(storage):
    session, client, engine = storage
    run = add_run(session, count=1)
    selected = add_candidate(session, run)
    shadow = add_candidate(session, run, "2317.TW", status="shadow")
    shadow.shadow_cohort = "comparable"
    audit = add_candidate(session, run, "PRIVATE.TW", status="shadow")
    audit.shadow_cohort = "eligibility_audit"
    for row in (selected, shadow, audit):
        add_result(session, row)
    for result in session.scalars(select(DailyRadarForwardValidationResult)):
        result.outcome = result.outcome | {"excess_return_vs_benchmark_pct": 2}
    add_calendar(session)
    session.commit()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    body = response.json()
    stats = body["cohorts"][0]["pool_comparison"]["5"]
    assert stats["selected"]["sample_count"] == 1
    assert stats["comparable_shadow"]["sample_count"] == 1
    assert stats["observed_positive_capture_share"] == .5
    assert "PRIVATE.TW" not in response.text and "DO_NOT_EXPOSE" not in response.text
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert not session.dirty and not session.new


def test_public_pool_reads_frozen_discovery_after_preparation_changes(storage):
    from ai_stock_sentinel.daily_radar.pool import freeze_discovery_summary
    session, client, _ = storage
    run = add_run(session)
    add_candidate(session, run)
    audit = {"run_date": str(run.run_date), "scanned_symbol_count": 1800,
             "eligible_symbol_count": 100, "discovered_symbol_count": 40,
             "track_counts": {"market_trend": 30}, "excluded_symbol_reasons": {}}
    freeze_discovery_summary(run, audit)
    session.commit()
    session.add(DailyRadarPreparedRun(run_date=run.run_date, market="TW", status="prepared",
        selected_symbols=[], universe=[], symbol_count=0, errors=[],
        step_statuses={"prepare-universe": {"market_exploration": audit | {"scanned_symbol_count": 9999}}}))
    session.commit()
    session.expire_all()
    response = client.get("/daily-radar/latest")
    assert response.status_code == 200
    summary = response.json()["pool_summary"]["discovery_summary"]
    assert summary["scanned_symbol_count"] == 1800
    assert summary["run_date"] == "2026-06-01"


def test_empty_read_is_200_without_any_write(storage):
    session, client, engine = storage
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    assert response.json()["cohorts"] == []
    assert response.json()["default_cohort_id"] is None
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert not session.new and not session.dirty


def test_read_keeps_full_daily_ranks_and_returns_only_aggregate_public_fields(storage):
    session, client, _ = storage
    run = add_run(session, count=6)
    rows = [add_candidate(session, run, str(2300+i) + ".TW", score=100-i) for i in range(1, 7)]
    for row in rows[1:]:
        add_result(session, row)
    add_calendar(session)
    session.commit()
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    body = response.json()
    top = groups(body)["top_3"]
    assert top["selected_count"] == 3
    assert top["evaluated_observation_count"] == 2
    assert top["missing_outcome_count"] == 1
    assert top["confirmation_rate"] is None
    assert groups(body)["remaining_after_3"]["confirmation_rate"] == 1
    assert groups(body)["top_5"]["selected_count"] == 5
    assert body["last_evaluated_date"] == "2026-06-08"
    assert body["calendar_through_date"] == "2026-06-30"
    assert not any(term in response.text for term in ("candidate_ids", "DO_NOT_EXPOSE", "input_snapshot", "forward_return_pct"))


def test_recent_examples_publish_only_first_closed_observations_from_the_full_public_ranking(storage):
    session, client, engine = storage
    add_candidate(session, add_run(session, date(2026, 5, 29)), "2603.TW")
    run = add_run(session, count=11)
    add_candidate(session, run, "1101.TW", score=100)  # Missing outcome keeps first place.
    other = add_candidate(session, run, "2201.TW", score=95, selection="v2")
    confirmed = add_candidate(session, run, "2330.TW", score=90)
    invalidated = add_candidate(session, run, "2317.TW", score=90)
    unconfirmed = add_candidate(session, run, "2454.TW", score=85)
    repeat = add_candidate(session, run, "2603.TW", score=80)
    skipped = add_candidate(session, run, "3010.TW", score=75)
    excluded = [
        (add_candidate(session, run, symbol, score=70), fields)
        for symbol, fields in [
            ("3001.TW", {"version": "old"}), ("3002.TW", {"status": "not_first_observation"}),
            ("3003.TW", {"first_seen_date": "2026-05-29"}), ("3004.TW", {"status": "target_session_suspended"}),
        ]
    ]
    for symbol, cohort in [("9901.TW", "comparable"), ("9902.TW", "eligibility_audit")]:
        shadow = add_candidate(session, run, symbol, status="shadow", score=110)
        shadow.shadow_cohort = cohort
        excluded.append((shadow, {}))
    for row, fields in excluded:
        add_result(session, row, diagnostic_fields=fields)
    skipped_result = add_result(session, skipped)
    skipped_result.status, skipped_result.skip_reason = "skipped", "missing_benchmark_price"
    add_result(session, repeat)
    add_result(session, other)
    add_result(session, confirmed, diagnostic_fields={
        "confirmation_date": "2026-06-04", "support_reference": 95, "resistance_reference": 105,
        "waiting_max_adverse_excursion_pct": -2.5, "private_note": "DO_NOT_EXPOSE",
    })
    add_result(session, invalidated, status="invalidated",
               diagnostic_fields={"invalidation_date": "2026-06-03", "lead_trading_days": 2})
    add_result(session, unconfirmed, status="unconfirmed", diagnostic_fields={"waiting_end_date": "2026-06-08"})
    add_result(session, confirmed, window=10, target_date=date(2026, 6, 15))
    research = add_result(session, confirmed, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    research.outcome = research.outcome | {"return_basis": "next_open", "price_basis": "unadjusted_price",
                                           "forward_return_pct": 7.25, "excess_return_vs_benchmark_pct": -1.5}
    add_candidate(session, add_run(session, date(2026, 6, 29)), "2881.TW")
    add_calendar(session)
    session.commit()

    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    response = client.get("/daily-radar/validation?lookback_days=30")
    assert response.status_code == 200
    cohorts = {c["strategy"]["selection_version"]: c for c in response.json()["cohorts"]}
    examples = cohorts["v1"]["recent_examples"]
    assert [(e["symbol"], e["daily_rank"]) for e in examples["5"]] == [
        ("2317.TW", 3), ("2330.TW", 4), ("2454.TW", 5),
    ]
    invalidated_example, confirmed_example, unconfirmed_example = examples["5"]
    assert confirmed_example == {
        "symbol": "2330.TW", "name": "測試股票", "signal_date": "2026-06-01", "daily_rank": 4,
        "primary_bucket": "support_retest", "status": "confirmed", "event_date": "2026-06-04",
        "support_reference": 95, "resistance_reference": 105, "lead_trading_days": 3,
        "waiting_max_adverse_excursion_pct": -2.5, "next_open_return_pct": 7.25,
        "next_open_excess_return_pct": -1.5,
    }
    assert (invalidated_example["status"], invalidated_example["event_date"]) == ("invalidated", "2026-06-03")
    assert invalidated_example["lead_trading_days"] is None
    assert (unconfirmed_example["status"], unconfirmed_example["event_date"]) == ("unconfirmed", "2026-06-08")
    assert [e["symbol"] for e in examples["10"]] == ["2330.TW"]
    for example in (invalidated_example, unconfirmed_example, examples["10"][0]):
        assert example["next_open_return_pct"] is None and example["next_open_excess_return_pct"] is None
    assert examples["20"] == examples["40"] == examples["60"] == []
    assert [(e["symbol"], e["daily_rank"]) for e in cohorts["v2"]["recent_examples"]["5"]] == [("2201.TW", 2)]
    stats = cohorts["v1"]["windows"]["5"]["all_selected"]
    assert stats["excluded_repeat_count"] == stats["immature_observation_count"] == 1
    assert not any(key in response.text for key in ("candidate_ids", "input_snapshot", "forward_return_pct",
                                                    "private_note", "DO_NOT_EXPOSE"))
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert not session.new and not session.dirty


@pytest.mark.parametrize("status,basis,price,gross,excess,expected", [
    ("skipped", "next_open", "unadjusted_price", 7, 2, (None, None)),
    ("validated", "signal_close", "unadjusted_price", 7, 2, (None, None)),
    ("validated", "next_open", "adjusted_price", 7, 2, (None, None)),
    ("validated", "next_open", "unadjusted_price", "NaN", 0, (None, 0)),
    ("validated", "next_open", "unadjusted_price", 0, "Infinity", (0, None)),
])
def test_recent_examples_validate_numeric_fields_and_next_open_basis(
        storage, status, basis, price, gross, excess, expected):
    session, client, _ = storage
    candidate = add_candidate(session, add_run(session))
    add_result(session, candidate, diagnostic_fields={
        "confirmation_date": "2026-06-35", "lead_trading_days": True, "support_reference": "NaN",
        "resistance_reference": False, "waiting_max_adverse_excursion_pct": "-Infinity",
    })
    research = add_result(session, candidate, version=RESEARCH_VALIDATION_VERSION, diagnostic=False)
    research.status = status
    research.outcome = research.outcome | {"return_basis": basis, "price_basis": price,
                                           "forward_return_pct": gross, "excess_return_vs_benchmark_pct": excess}
    add_calendar(session)
    session.commit()
    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    cohort, = response.json()["cohorts"]
    example, = cohort["recent_examples"]["5"]
    assert (example["next_open_return_pct"], example["next_open_excess_return_pct"]) == expected
    for field in ("event_date", "lead_trading_days", "support_reference", "resistance_reference",
                  "waiting_max_adverse_excursion_pct"):
        assert example[field] is None
    stats = cohort["windows"]["5"]["all_selected"]
    assert stats["mean_lead_trading_days"] is None and stats["mean_waiting_max_adverse_excursion_pct"] is None


def test_recent_examples_reserve_rank_tiers_across_complete_days():
    from ai_stock_sentinel.daily_radar.observation_validation import OBSERVATION_DIAGNOSTIC_VERSION, observation_report

    candidates, outcomes = [], []
    for day in (2, 5, 1, 3, 4):
        signal = date(2026, 6, day).isoformat()
        for rank in range(7, 0, -1):
            symbol = f"23{day}{rank}.TW"
            candidates.append({"record_date": signal, "symbol": symbol, "name": symbol, "selection_status": "selected",
                               "observation_score": 90, "primary_bucket": "support_retest",
                               "daily_selected_pool_count": 8 if day == 5 else 7,
                               "observation_origin": {"scope": "available_public_history", "first_seen_date": signal}})
            outcomes.append({"signal_date": signal, "symbol": symbol, "window_days": 5, "status": "validated",
                             "outcome": {"observation_diagnostic": {"version": OBSERVATION_DIAGNOSTIC_VERSION,
                                        "status": "unconfirmed", "waiting_max_adverse_excursion_pct": -1}}})
    report = observation_report(candidates, outcomes, [5], as_of_date=date(2026, 6, 30), research_outcomes=[])
    cohort, = report["cohorts"]
    assert cohort["windows"]["5"]["all_selected"]["ranking_pool_complete"] is False
    actual = [(e["symbol"], e["daily_rank"]) for e in cohort["recent_examples"]["5"]]
    assert actual == [(f"23{day}{rank}.TW", rank) for day, ranks in [
        (4, range(1, 8)), (3, range(1, 8)), (2, (1, 2, 3, 4, 6)), (1, (1,)),
    ] for rank in ranks]


def test_cohorts_are_separate_and_default_to_latest_signal_strategy(storage):
    session, client, _ = storage
    old = add_candidate(session, add_run(session), selection="z-old")
    add_result(session, old)
    new = add_candidate(session, add_run(session, date(2026, 6, 29)), selection="a-new")
    add_calendar(session)
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert len(body["cohorts"]) == 2
    latest = next(c for c in body["cohorts"] if c["id"] == body["default_cohort_id"])
    assert latest["strategy"]["selection_version"] == "a-new"
    assert latest["windows"]["5"]["all_selected"]["immature_observation_count"] == 1
    assert latest["windows"]["5"]["all_selected"]["confirmation_rate"] is None


@pytest.mark.parametrize('calendar_known', [False, True])
def test_legacy_diagnostics_are_missing_not_zero_and_unknown_calendar_is_disclosed(storage, calendar_known):
    session, client, _ = storage
    row = add_candidate(session, add_run(session))
    add_result(session, row, diagnostic=False)
    if calendar_known: add_calendar(session)
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert (body["calendar_through_date"] is not None) is calendar_known
    summary = groups(body)["all_selected"]
    assert summary["missing_diagnostic_count"] == int(calendar_known)
    if not calendar_known:
        assert summary['missing_reasons']['official_calendar_unavailable'] == 1
    assert summary["confirmation_rate"] is None
    assert summary["evaluated_observation_count"] == 0


def test_sparse_price_dates_cannot_certify_an_already_saved_observation(storage):
    session, client, _ = storage
    row = add_candidate(session, add_run(session))
    add_result(session, row)
    session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 30), market="TW", status="prepared",
        selected_symbols=[], universe=[], symbol_count=0, step_statuses={}, errors=[],
        market_context={"benchmark": {"symbol": "TAIEX", "price_history": [
            {"date": "2026-06-01", "close": 1000}, {"date": "2026-06-08", "close": 1000}]}}))
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert body["calendar_through_date"] is None
    assert groups(body)["all_selected"]["evaluated_observation_count"] == 0
    assert groups(body)["all_selected"]["immature_observation_count"] == 0
    assert groups(body)["all_selected"]["confirmation_rate"] is None
    assert groups(body)["all_selected"]['missing_reasons']['official_calendar_unavailable'] == 1


def test_read_does_not_flush_pending_work_or_include_future_or_wrong_identity_results(storage):
    session, client, engine = storage
    row = add_candidate(session, add_run(session))
    add_result(session, row)
    session.flush()
    result = session.query(DailyRadarForwardValidationResult).one()
    result.evaluation_as_of_date = date(2026, 7, 1)
    add_calendar(session)
    session.commit()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    pending = DailyRadarRun(run_date=date(2026, 7, 2), market="TW", status="running",
        started_at=datetime.now(timezone.utc), candidate_count=0, universe_count=0, prefilter_count=0, errors=[])
    session.add(pending)
    body = client.get("/daily-radar/validation").json()
    assert groups(body)["all_selected"]["missing_outcome_count"] == 1
    assert body["last_evaluated_date"] is None
    assert pending in session.new and pending.id is None
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    session.expunge(pending)
    result.evaluation_as_of_date = date(2026, 6, 8)
    result.benchmark_symbol = "WRONG"
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert groups(body)["all_selected"]["missing_outcome_count"] == 1
    assert groups(body)["all_selected"]["confirmation_rate"] is None


def test_repeat_origin_before_interval_is_not_counted_again(storage):
    session, client, _ = storage
    add_candidate(session, add_run(session, date(2026, 5, 1)))
    add_candidate(session, add_run(session, date(2026, 6, 29)))
    add_calendar(session)
    session.commit()
    body = client.get("/daily-radar/validation?lookback_days=30").json()
    summary = groups(body)["all_selected"]
    assert summary["excluded_repeat_count"] == 1
    assert summary["evaluated_observation_count"] == 0
    assert summary["immature_observation_count"] == 0


def test_latest_empty_revision_shadow_failed_other_market_and_future_are_excluded(storage):
    session, client, _ = storage
    old = add_candidate(session, add_run(session))
    add_result(session, old)
    add_run(session, count=0)
    add_candidate(session, add_run(session, date(2026, 6, 2), count=0), status="shadow")
    add_candidate(session, add_run(session, date(2026, 6, 3), status="failed"))
    add_candidate(session, add_run(session, date(2026, 6, 4), market="OTHER"))
    add_candidate(session, add_run(session, date(2026, 7, 1)))
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert body["cohorts"] == []


@pytest.mark.parametrize("query", ["lookback_days=0", "lookback_days=1096", "lookback_days=bad"])
def test_read_bounds_sample_size(storage, query):
    assert storage[1].get("/daily-radar/validation?" + query).status_code == 422


def test_official_calendar_is_not_disabled_by_one_bad_historical_window(storage):
    from ai_stock_sentinel.daily_radar.trading_calendar import TradingCalendar,CALENDAR_STEP
    session,client,_=storage
    bad=add_candidate(session,add_run(session,date(2026,6,1)))
    add_result(session,bad)
    result=session.scalar(select(DailyRadarForwardValidationResult))
    result.target_date=date(2026,6,9)
    add_candidate(session,add_run(session,date(2026,6,29)),symbol="2317.TW")
    add_calendar(session)
    prepared=session.scalar(select(DailyRadarPreparedRun))
    days=tuple(date(2026,6,1)+timedelta(days=i) for i in range(30)
               if (date(2026,6,1)+timedelta(days=i)).weekday()<5)
    proof=TradingCalendar(date(2026,6,1),date(2026,6,30),days,({"month":"2026-06",
        "source_url":"https://www.twse.com.tw/indicesReport/MI_5MINS_HIST?response=json&date=20260601",
        "snapshot_sha256":"a"*64,"captured_at":"2026-06-30T16:00:00+00:00",
        "session_dates":[str(d) for d in days]},))
    prepared.step_statuses={CALENDAR_STEP:proof.payload()};session.commit()
    response=client.get("/daily-radar/validation?lookback_days=90")
    assert response.status_code==200
    body=response.json();stats=groups(body)["all_selected"]
    assert body["calendar_through_date"]=="2026-06-30"
    assert stats["immature_observation_count"]==1
    assert stats["skipped_validation_count"]==1
    assert len(body["calendar_invalid_windows"])==1
    assert body["calendar_invalid_windows"][0]["reason"]=="historical_window_calendar_mismatch"


def test_recent_calendar_aligns_pending_windows_to_its_effective_date(storage):
    from tests.radar_calendar_support import calendar
    from ai_stock_sentinel.daily_radar.trading_calendar import CALENDAR_STEP
    session,client,_=storage
    add_candidate(session,add_run(session,date(2026,6,23)))
    session.add(DailyRadarPreparedRun(run_date=date(2026,6,29),market="TW",selected_symbols=[],
        universe=[],step_statuses={CALENDAR_STEP:calendar(date(2026,6,1),date(2026,6,29)).payload()}))
    session.commit()
    body=client.get("/daily-radar/validation?lookback_days=90").json()
    stats=groups(body)["all_selected"]
    assert body["effective_as_of_date"] == "2026-06-29"
    assert stats["immature_observation_count"] == 1
    assert stats["missing_outcome_count"] == 0
    assert stats["coverage_complete"] is True
    assert stats["coverage_ratio"] is None and stats["coverage_status"] == "insufficient"


def test_uncovered_tail_only_excludes_windows_that_cannot_yet_be_mature(storage):
    from radar_calendar_support import calendar
    from ai_stock_sentinel.daily_radar.trading_calendar import CALENDAR_STEP
    session, client, _ = storage
    through = date(2026, 6, 24)
    proof = calendar(date(2026, 6, 1), through)
    session.add(DailyRadarPreparedRun(run_date=through, market="TW", selected_symbols=[], universe=[],
        step_statuses={CALENDAR_STEP: proof.payload()}))
    for day, symbol in [(25, "2330.TW"), (26, "2317.TW"), (30, "2303.TW")]:
        add_candidate(session, add_run(session, date(2026, 6, day)), symbol)
    session.commit()
    body = client.get("/daily-radar/validation").json()
    assert body["effective_as_of_date"] == str(through)
    for window, expected_immature in [("5", 2), ("10", 3)]:
        stats = groups(body, window)["all_selected"]
        assert stats["immature_observation_count"] == expected_immature
        assert stats["data_gap_count"] == 3 - expected_immature
        cohort = body["cohorts"][0]
        for report in (cohort["pool_comparison"][window],
                       cohort["research_pool_comparison"][window]["cost_scenarios"]["0"]):
            assert report["selected"]["immature_count"] == expected_immature
            assert report["selected"]["data_gap_count"] == 3 - expected_immature


@pytest.mark.parametrize("valid", [16, 17, 20])
def test_observation_rates_disclose_partial_coverage_and_separate_market_events(storage, valid):
    session, client, _ = storage
    run = add_run(session, count=21)
    reasons = ["stock_split_in_window", "stale_candidate_price", "future_candidate_price"]
    for i in range(21):
        c = add_candidate(session, run, symbol=f"{2300 + i}.TW")
        if i < valid:
            add_result(session, c, status="invalidated" if i == 0 else "confirmed")
        elif i == 20 or i < valid + 2:
            reason = reasons[0] if i == 20 else reasons[1 + i - valid]
            session.add(DailyRadarForwardValidationResult(candidate_id=c.id, window_days=5,
                validation_version=FORWARD_VALIDATION_VERSION, status="skipped", signal_date=run.run_date,
                benchmark_symbol="TAIEX", evaluation_as_of_date=date(2026, 6, 8), skip_reason=reason, outcome={}))
    add_calendar(session)
    certify_results(session)
    session.commit()
    stats = groups(client.get("/daily-radar/validation").json())["all_selected"]
    assert stats["excluded_event_count"] == 1 and stats["data_gap_count"] == 20 - valid
    assert stats["evaluable_count"] == 20 and stats["coverage_ratio"] == valid / 20
    assert stats["coverage_status"] == {16: "insufficient", 17: "partial", 20: "complete"}[valid]
    assert stats["coverage_complete"] is (valid == 20)
    assert stats["confirmation_rate"] == ((valid - 1) / valid if valid >= 17 else None)
    assert stats["invalidation_rate"] == (1 / valid if valid >= 17 else None)


def test_observation_rates_require_a_single_benchmark(storage):
    session, client, _ = storage
    run = add_run(session, count=2)
    add_result(session, add_candidate(session, run))
    otc = add_candidate(session, run, "6488.TW")
    otc.input_snapshot = {**otc.input_snapshot, "replay_input": {
        "market_context": {"benchmark": {"symbol": "OTC"}},
    }}
    session.flush()
    add_result(session, otc, benchmark_symbol="OTC")
    certify_results(session)
    add_calendar(session)
    session.commit()

    response = client.get("/daily-radar/validation")
    assert response.status_code == 200
    stats = groups(response.json())["all_selected"]
    assert stats["evaluated_observation_count"] == 2
    assert stats["coverage_ratio"] == 1
    assert stats["coverage_status"] == "insufficient"
    assert stats["coverage_complete"] is False
    assert stats["confirmation_rate"] is None
    assert stats["invalidation_rate"] is None


def test_direct_read_preserves_unflushed_session_work(storage):
    from ai_stock_sentinel.daily_radar.validation_read import read_observation_validation
    session, _, engine = storage
    pending = DailyRadarRun(run_date=date(2026, 6, 30), market="TW", status="running",
        started_at=datetime.now(timezone.utc), candidate_count=0, universe_count=0, prefilter_count=0, errors=[])
    session.add(pending)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cu, sql, p, ctx, many: statements.append(sql))
    read_observation_validation(session, market="TW", as_of_date=pending.run_date, lookback_days=90)
    assert pending in session.new and pending.id is None
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)


def test_promoted_first_observation_reports_stale_diagnostic_as_missing(storage):
    session,client,_=storage
    c=add_candidate(session,add_run(session))
    add_result(session,c,status="not_first_observation")
    row=session.scalar(select(DailyRadarForwardValidationResult))
    row.outcome=dict(row.outcome)|{"observation_diagnostic":{
        "version":"daily-radar-observation-v1","status":"not_first_observation",
        "first_seen_date":"2026-05-29","origin_scope":"available_public_history"}}
    add_calendar(session);session.commit()
    stats=groups(client.get("/daily-radar/validation?lookback_days=90").json())["all_selected"]
    assert stats["missing_diagnostic_count"]==1
    assert stats["coverage_complete"] is False


def test_partial_fallback_calendar_cannot_hide_missing_mature_windows(storage):
    from tests.radar_calendar_support import calendar
    from ai_stock_sentinel.daily_radar.trading_calendar import CALENDAR_STEP
    session,client,_=storage
    c=add_candidate(session,add_run(session))
    add_result(session,c)
    proof=calendar(date(2026,6,1),date(2026,6,5))
    session.add(DailyRadarPreparedRun(run_date=date(2026,6,5),market="TW",selected_symbols=[],universe=[],
        step_statuses={CALENDAR_STEP:proof.payload()}))
    days=calendar(date(2026,6,1),date(2026,6,8)).sessions
    session.add(DailyRadarPreparedRun(run_date=date(2026,6,8),market="TW",selected_symbols=[],universe=[],
        step_statuses={},market_context={"benchmark":{"symbol":"TAIEX","price_history":[
            {"date":str(day),"close":1000} for day in days]}}))
    session.commit()
    body=client.get("/daily-radar/validation?lookback_days=90").json()
    stats=groups(body,"10")["all_selected"]
    assert body["effective_as_of_date"] is None
    assert stats["immature_observation_count"]==0
    assert stats["missing_outcome_count"]==1
    assert stats["coverage_complete"] is False
