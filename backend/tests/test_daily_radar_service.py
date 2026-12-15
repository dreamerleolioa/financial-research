from __future__ import annotations

import socket
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.db.models import DailyRadarCandidate, DailyRadarRun, Phase1AvwapSnapshot
from ai_stock_sentinel.db.session import Base
from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_fixture_records
from ai_stock_sentinel.daily_radar.calibration import calibration_candidates_from_runs
from ai_stock_sentinel.daily_radar.forward_validation import forward_validation_candidates_from_runs
from ai_stock_sentinel.daily_radar import service as service_module
from ai_stock_sentinel.daily_radar.service import run_daily_radar
from ai_stock_sentinel.daily_radar.presenter import public_run_response
from ai_stock_sentinel.daily_radar.repository import get_symbol_candidate_history
from ai_stock_sentinel.phase1_avwap.repository import upsert_phase1_avwap_snapshot
from ai_stock_sentinel.phase1_avwap.provider import DEFAULT_PHASE1_DATASET, TWSE_STOCK_DAY_DATASET


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "daily_radar"


def test_candidate_limit_is_applied_after_quality_scoring(db_session: Session) -> None:
    records = load_daily_radar_fixture_records(FIXTURE_DIR)
    run = run_daily_radar(date(2026, 5, 29), "TW", session=db_session,
                          records=records, fixture_dir=FIXTURE_DIR, candidate_limit=1)
    candidates = db_session.scalars(select(DailyRadarCandidate).where(DailyRadarCandidate.run_id == run.id)).all()
    selected = [row for row in candidates if row.selection_status == "selected"]
    accepted = [row for row in candidates if row.prefilter_status == "accepted"]
    assert len(selected) == 1
    assert selected[0].symbol == "3034.TW"
    assert selected[0].observation_score == max(row.observation_score for row in accepted)
    assert run.prefilter_count == 4
    assert len(accepted) == 4
    assert all(row.shadow_cohort == "comparable" for row in accepted if row.selection_status == "shadow")


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[DailyRadarRun.__table__, DailyRadarCandidate.__table__, Phase1AvwapSnapshot.__table__],
    )
    with Session(engine) as session:
        yield session


def test_run_daily_radar_orchestrates_fixture_prefilter_scoring_explanations_and_persistence(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("Daily Radar service tests must stay offline")

    monkeypatch.setattr(socket, "create_connection", fail_network)

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        fixture_dir=FIXTURE_DIR,
    )
    db_session.commit()

    assert run.status == "completed"
    assert run.finished_at is not None
    assert run.universe_count == 8
    assert run.prefilter_count == 4
    assert run.candidate_count == 4
    assert {error["code"] for error in run.errors or []} >= {"prefilter_rejected", "prefilter_stale_data"}

    candidates = db_session.scalars(
        select(DailyRadarCandidate)
        .where(DailyRadarCandidate.run_id == run.id)
        .order_by(DailyRadarCandidate.observation_score.desc(), DailyRadarCandidate.symbol.asc())
    ).all()
    selected = [candidate for candidate in candidates if candidate.selection_status == "selected"]
    shadow = [candidate for candidate in candidates if candidate.selection_status == "shadow"]
    assert [candidate.symbol for candidate in selected] == ["3034.TW", "2303.TW", "2454.TW", "2330.TW"]
    assert {candidate.symbol for candidate in shadow} == {"1605.TW", "3661.TW"}
    assert {candidate.prefilter_status for candidate in shadow} == {"rejected"}
    assert all(candidate.prefilter_reasons for candidate in shadow)
    public_symbols = {
        candidate.symbol
        for candidate in public_run_response(run, bucket=None, limit=100).candidates
    }
    assert public_symbols == {candidate.symbol for candidate in selected}
    assert get_symbol_candidate_history(
        db_session,
        symbols=["1605.TW"],
        market="TW",
        before_date=date(2026, 5, 30),
    ) == []
    calibration_rows = calibration_candidates_from_runs(db_session, market="TW")
    assert {row["symbol"] for row in calibration_rows} == {candidate.symbol for candidate in selected}
    validation_rows = forward_validation_candidates_from_runs(db_session, market="TW")
    assert {row["selection_status"] for row in validation_rows} == {"selected", "shadow"}
    by_symbol = {candidate.symbol: candidate for candidate in selected}
    first = by_symbol["2330.TW"]
    assert first.explanation.startswith("法人籌碼延續觀察")
    assert first.repeat_status == "repeat"
    assert first.bucket_scores
    assert first.risk_labels == []
    assert first.matched_rules
    assert first.score_breakdown["observation_score"] == first.observation_score
    assert first.input_snapshot["ohlcv"]
    assert first.input_snapshot["market_context"]["regime"] == "constructive"
    assert first.data_dates["ohlcv"] == "2026-05-29"
    assert first.data_dates["market_index"] == "2026-05-29"


@pytest.mark.parametrize(("turnover", "reasons"), [
    (None, ["stale_core_data"]),  # Fixture estimate is 298.41 million, above the general threshold.
    (149.99, ["low_liquidity", "stale_core_data"]),
])
def test_run_daily_radar_marks_stale_data_when_no_fresh_candidate_can_be_persisted(
    db_session: Session, turnover: float | None, reasons: list[str],
) -> None:
    stale_record = _joined_record("1101.TW")
    if turnover is not None:
        stale_record["ohlcv"]["avg_turnover_value_million"] = turnover

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[stale_record],
    )
    db_session.commit()

    assert run.status == "stale_data"
    assert run.universe_count == 1
    assert run.prefilter_count == 0
    assert run.candidate_count == 0
    assert run.errors == [
        {
            "code": "prefilter_stale_data",
            "symbol": "1101.TW",
            "reasons": reasons,
        }
    ]


def test_run_daily_radar_deduplicates_shadow_symbols_without_integrity_error(db_session: Session) -> None:
    record = load_daily_radar_fixture_records(FIXTURE_DIR)[0]
    conflicting_duplicate = deepcopy(record)
    conflicting_duplicate["record_date"] = "2026-05-28"
    conflicting_duplicate["ohlcv"]["close"] = 999

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[record, conflicting_duplicate],
        candidate_limit=1,
    )
    db_session.commit()

    candidates = db_session.scalars(
        select(DailyRadarCandidate).where(DailyRadarCandidate.run_id == run.id)
    ).all()
    assert run.status == "completed"
    assert [candidate.symbol for candidate in candidates] == [record["symbol"]]
    assert candidates[0].input_snapshot["ohlcv"]["close"] == record["ohlcv"]["close"]
    assert {error["code"] for error in run.errors or []} == {"duplicate_universe_symbol"}


@pytest.mark.parametrize("symbols", [
    ["2330.TW"] * 3,
    ["2330.TW"] * 5,
    ["2330.TW"] * 3 + ["3661.TW"] * 4 + ["1101.TW"] * 2,
])
def test_run_daily_radar_counts_every_duplicate_input_record(db_session: Session, symbols: list[str]) -> None:
    records = {row["symbol"]: row for row in load_daily_radar_fixture_records(FIXTURE_DIR)}
    run = run_daily_radar(
        date(2026, 5, 29), "TW", session=db_session,
        records=[deepcopy(records[symbol]) for symbol in symbols],
    )
    db_session.commit()
    db_session.expire_all()
    persisted = db_session.get(DailyRadarRun, run.id)
    summary = public_run_response(persisted, bucket=None, limit=100).pool_summary

    assert persisted.universe_count == len(symbols)
    assert summary.duplicate_record_count == len(symbols) - len(set(symbols))
    assert summary.unclassified_record_count == 0
    assert sum(summary.state_counts.values()) == len(set(symbols))
    assert len(persisted.candidates) == len({row.symbol for row in persisted.candidates})
    assert sum(error["code"] == "duplicate_universe_symbol" for error in persisted.errors) == summary.duplicate_record_count


def test_run_daily_radar_keeps_shadow_when_internal_explanation_fails(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        record
        for record in load_daily_radar_fixture_records(FIXTURE_DIR)
        if record["symbol"] in {"2330.TW", "3661.TW"}
    ]
    original_explanation = service_module.generate_candidate_explanation

    def fail_for_shadow(candidate: dict[str, Any]) -> dict[str, Any]:
        if candidate["symbol"] == "3661.TW":
            raise ValueError("internal explanation failure")
        return original_explanation(candidate)

    monkeypatch.setattr(service_module, "generate_candidate_explanation", fail_for_shadow)

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=records,
    )
    db_session.commit()

    shadow = db_session.scalar(
        select(DailyRadarCandidate).where(
            DailyRadarCandidate.run_id == run.id,
            DailyRadarCandidate.selection_status == "shadow",
        )
    )
    assert shadow is not None
    assert shadow.symbol == "3661.TW"
    assert shadow.explanation == "內部影子樣本；說明產生失敗"


def test_run_daily_radar_summarizes_per_symbol_errors_without_failing_full_run(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        record
        for record in load_daily_radar_fixture_records(FIXTURE_DIR)
        if record["symbol"] in {"2330.TW", "2454.TW"}
    ]
    from ai_stock_sentinel.daily_radar import service as service_module

    original_score = service_module.score_daily_radar_record

    def score_with_one_symbol_error(record: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if record["symbol"] == "2454.TW":
            raise ValueError("fixture scoring problem")
        return original_score(record, **kwargs)

    monkeypatch.setattr(service_module, "score_daily_radar_record", score_with_one_symbol_error)

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=records,
    )
    db_session.commit()

    assert run.status == "completed"
    assert run.universe_count == 2
    assert run.prefilter_count == 2
    assert run.candidate_count == 1
    assert run.errors == [
        {
            "code": "candidate_processing_error",
            "symbol": "2454.TW",
            "message": "fixture scoring problem",
        }
    ]
    assert [candidate.symbol for candidate in run.candidates] == ["2330.TW"]


def test_run_daily_radar_persists_universe_track_trace_in_candidate_input_snapshot(db_session: Session) -> None:
    record = deepcopy(_joined_record("2454.TW"))
    record["institutional_flow"] |= {
        "universe_primary_track": "price_volume",
        "institutional_universe_tracks": ["price_volume", "reversal"],
        "universe_track_metrics": {
            "price_volume": {"rank": 1, "score": 90.0, "matched": True},
            "support_retake": {"score": 0.0, "matched": False, "missing_data": True},
        },
        "scores": {"price_volume": 90.0, "reversal": 70.0},
    }

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[record],
        market_context={"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}},
    )
    db_session.commit()

    assert run.status == "completed"
    candidate = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == run.id).one()
    assert candidate.input_snapshot["universe"] == {
        "universe_primary_track": "price_volume",
        "institutional_universe_tracks": ["price_volume", "reversal"],
        "universe_track_metrics": {
            "price_volume": {"rank": 1, "score": 90.0, "matched": True},
            "support_retake": {"score": 0.0, "matched": False, "missing_data": True},
        },
        "scores": {"price_volume": 90.0, "reversal": 70.0},
    }


def test_run_daily_radar_persists_relative_strength_version_and_replayable_evidence(db_session: Session) -> None:
    record = deepcopy(_joined_record("2330.TW"))
    record["price_history"] = _price_history(date(2026, 5, 9), [100.0 + index for index in range(21)])
    market_context = {
        "market": {
            "index_symbol": "TAIEX",
            "data_date": "2026-05-29",
            "regime": "constructive",
            "freshness": "fresh",
            "above_ma20": True,
            "above_ma60": True,
            "volatility_state": "normal",
            "market_risk_flags": [],
        },
        "benchmark": {
            "symbol": "TAIEX",
            "yfinance_symbol": "^TWII",
            "price_history": _price_history(date(2026, 5, 9), [100.0 + index * 0.25 for index in range(21)]),
            "data_dates": {"market_index": "2026-05-29"},
        },
        "data_dates": {"market_index": "2026-05-29"},
    }

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[record],
        market_context=market_context,
    )
    db_session.commit()

    assert run.status == "completed"
    candidate = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == run.id).one()
    relative_strength = candidate.score_breakdown["relative_strength"]
    evidence = candidate.input_snapshot["evidence"][0]

    assert candidate.score_breakdown["scoring_version"] == "daily-radar-scoring-v3.1"
    assert candidate.score_breakdown["rule_version"] == "daily-radar-rules-v3.1"
    assert relative_strength["benchmark_symbol"] == "TAIEX"
    assert relative_strength["lookback_days"] == 20
    assert relative_strength["relative_value"] > 0
    assert relative_strength["score"] == 6
    assert candidate.data_dates["relative_strength"] == "2026-05-29"
    assert evidence["evidence_type"] == "relative_strength"
    assert evidence["as_of_date"] == "2026-05-29"
    assert evidence["freshness"] == "fresh"
    assert evidence["replay_key"] == "relative_strength:2330.TW:TAIEX:2026-05-29:L20"
    assert evidence["applicable_consumers"] == ["daily_radar"]


def test_run_daily_radar_attaches_background_context_without_changing_score_or_bucket(db_session: Session) -> None:
    record = deepcopy(_joined_record("2330.TW"))

    baseline_run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[record],
        market_context={"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}},
    )
    background_run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=[record],
        market_context={"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}},
        background_contexts_by_symbol={
            "2330.TW": [
                {
                    "context_type": "weekly_major_holders",
                    "source": {"domain": "background_context", "provider": "fixture_cache"},
                    "as_of_date": "2026-05-24",
                    "freshness": "stale",
                    "missing_reason": "source_stale",
                    "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-24",
                    "applicable_consumers": ["daily_radar"],
                    "payload": {"major_holder_ratio": 0.58},
                }
            ]
        },
    )
    db_session.commit()

    baseline = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == baseline_run.id).one()
    with_background = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == background_run.id).one()

    assert with_background.observation_score == baseline.observation_score
    assert with_background.primary_bucket == baseline.primary_bucket
    assert with_background.secondary_buckets == baseline.secondary_buckets
    assert with_background.risk_labels == baseline.risk_labels
    assert with_background.input_snapshot["background_context"] == [
        {
            "context_type": "weekly_major_holders",
            "source": {"domain": "background_context", "provider": "fixture_cache"},
            "as_of_date": "2026-05-24",
            "freshness": "stale",
            "missing_reason": "source_stale",
            "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-24",
            "applicable_consumers": ["daily_radar"],
            "payload": {"major_holder_ratio": 0.58},
        }
    ]
    assert with_background.input_snapshot["background_context_labels"] == [
        {
            "context_type": "weekly_major_holders",
            "label": "大戶持股背景資料未更新",
            "source": {"domain": "background_context", "provider": "fixture_cache"},
            "as_of_date": "2026-05-24",
            "freshness": "stale",
            "missing_reason": "source_stale",
            "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-24",
            "applicable_consumers": ["daily_radar"],
        }
    ]
    assert with_background.data_dates["background_context"] == "2026-05-24"


def test_run_daily_radar_attaches_phase1_avwap_context_without_changing_score_or_bucket(
    db_session: Session,
) -> None:
    record = deepcopy(_joined_record("2330.TW"))
    run_date = date(2026, 5, 29)

    baseline_run = run_daily_radar(
        run_date,
        "TW",
        session=db_session,
        records=[record],
        market_context={"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}},
    )
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=run_date,
        payload={
            "symbol": "2330.TW",
            "data_date": run_date.isoformat(),
            "dataset": DEFAULT_PHASE1_DATASET,
            "adjustment_mode": "unadjusted",
            "source": {
                "provider": "twse",
                "dataset": TWSE_STOCK_DAY_DATASET,
                "adjustment_mode": "unadjusted",
            },
            "anchors": {
                "breakout_20d": {
                    "available": True,
                    "anchor_date": "2026-05-29",
                    "anchor_reason": "breakout_20d_high",
                    "avwap": 915.25,
                    "distance_to_avwap_pct": 2.5,
                    "source_granularity": "daily",
                    "estimated": False,
                }
            },
            "data_quality": {"estimated": False, "rows_used": 60},
        },
        freshness="fresh",
    )
    with_phase1_run = run_daily_radar(
        run_date,
        "TW",
        session=db_session,
        records=[record],
        market_context={"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}},
    )
    db_session.commit()

    baseline = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == baseline_run.id).one()
    with_phase1 = db_session.query(DailyRadarCandidate).filter(DailyRadarCandidate.run_id == with_phase1_run.id).one()

    assert with_phase1.observation_score == baseline.observation_score
    assert with_phase1.primary_bucket == baseline.primary_bucket
    assert with_phase1.secondary_buckets == baseline.secondary_buckets
    assert with_phase1.risk_labels == baseline.risk_labels

    context = with_phase1.input_snapshot["phase1_avwap_context"]
    assert context["freshness"] == "fresh"
    assert context["source"] == {
        "provider": "twse",
        "dataset": TWSE_STOCK_DAY_DATASET,
        "adjustment_mode": "unadjusted",
    }
    assert context["anchors"]["breakout_20d"]["avwap"] == 915.25
    assert context["applicable_consumers"] == ["daily_radar"]
    assert context["data_quality"]["blocking"] is False
    assert "phase1_avwap" not in with_phase1.data_dates


def test_run_daily_radar_ranking_is_unchanged_when_background_context_is_removed(db_session: Session) -> None:
    records = [
        deepcopy(record)
        for record in load_daily_radar_fixture_records(FIXTURE_DIR)
        if record["symbol"] in {"2330.TW", "2454.TW", "3034.TW"}
    ]
    market_context = {"market": {"regime": "constructive"}, "data_dates": {"market_index": "2026-05-29"}}

    baseline_run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=records,
        market_context=market_context,
    )
    background_run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        records=records,
        market_context=market_context,
        background_contexts_by_symbol={
            "2330.TW": [
                {
                    "context_type": "weekly_major_holders",
                    "source": {"domain": "background_context", "provider": "fixture_cache"},
                    "as_of_date": "2026-05-24",
                    "freshness": "fresh",
                    "missing_reason": None,
                    "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-24",
                    "applicable_consumers": ["daily_radar"],
                    "payload": {"major_holder_ratio": 0.58},
                }
            ],
            "2454.TW": [
                {
                    "context_type": "lending",
                    "source": {"domain": "background_context", "provider": "fixture_cache"},
                    "as_of_date": None,
                    "freshness": "missing",
                    "missing_reason": "context_cache_missing",
                    "replay_key": "background_context:2454.TW:lending:missing",
                    "applicable_consumers": ["daily_radar"],
                    "payload": {},
                }
            ],
        },
    )
    db_session.commit()

    baseline = db_session.scalars(
        select(DailyRadarCandidate)
        .where(DailyRadarCandidate.run_id == baseline_run.id)
        .order_by(DailyRadarCandidate.observation_score.desc(), DailyRadarCandidate.symbol.asc())
    ).all()
    with_background = db_session.scalars(
        select(DailyRadarCandidate)
        .where(DailyRadarCandidate.run_id == background_run.id)
        .order_by(DailyRadarCandidate.observation_score.desc(), DailyRadarCandidate.symbol.asc())
    ).all()

    assert [(candidate.symbol, candidate.observation_score, candidate.primary_bucket) for candidate in with_background] == [
        (candidate.symbol, candidate.observation_score, candidate.primary_bucket) for candidate in baseline
    ]
    assert any(candidate.input_snapshot.get("background_context_labels") for candidate in with_background)


def test_run_daily_radar_can_create_multiple_same_date_runs_and_public_reads_choose_latest(
    db_session: Session,
) -> None:
    records = [
        deepcopy(record)
        for record in load_daily_radar_fixture_records(FIXTURE_DIR)
        if record["symbol"] == "2330.TW"
    ]

    first = run_daily_radar(date(2026, 5, 29), "TW", session=db_session, records=records)
    second = run_daily_radar(date(2026, 5, 29), "TW", session=db_session, records=records)
    db_session.commit()

    runs = db_session.scalars(select(DailyRadarRun).order_by(DailyRadarRun.id)).all()

    assert [run.id for run in runs] == [first.id, second.id]
    assert all(run.status == "completed" for run in runs)
    assert len({candidate.run_id for candidate in db_session.scalars(select(DailyRadarCandidate)).all()}) == 2


def _joined_record(symbol: str) -> dict[str, Any]:
    return next(record for record in load_daily_radar_fixture_records(FIXTURE_DIR) if record["symbol"] == symbol)


def _price_history(start: date, closes: list[float]) -> list[dict[str, Any]]:
    return [
        {"date": (start + timedelta(days=index)).isoformat(), "close": close}
        for index, close in enumerate(closes)
    ]


def test_run_daily_radar_with_fixture_fallback_disabled_does_not_load_default_fixtures(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "load_daily_radar_fixture_records", lambda *args, **kwargs: pytest.fail("loaded fixtures"))
    monkeypatch.setattr(service_module, "_load_optional_json", lambda *args, **kwargs: pytest.fail("loaded fixture json"))

    run = run_daily_radar(
        date(2026, 5, 29),
        "TW",
        session=db_session,
        market_context={},
        allow_fixture_fallback=False,
    )

    assert run.status == "completed"
    assert run.universe_count == 0
    assert run.candidate_count == 0


def test_history_fallback_returns_repository_history_before_fixture_and_empty_when_disabled(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = DailyRadarRun(
        run_date=date(2026, 5, 28),
        market="TW",
        status="completed",
        universe_count=1,
        prefilter_count=1,
        candidate_count=1,
        errors=[],
    )
    db_session.add(run)
    db_session.flush()
    db_session.add(
        DailyRadarCandidate(
            run_id=run.id,
            symbol="2330.TW",
            name="TSMC",
            primary_bucket="institutional_accumulation",
            secondary_buckets=[],
            observation_score=88,
            bucket_scores={"institutional_accumulation": 88},
            risk_labels=[],
            matched_rules=[],
            explanation="history fixture",
            repeat_status="new",
            score_breakdown={"observation_score": 88},
            input_snapshot={"symbol": "2330.TW"},
            data_dates={"ohlcv": "2026-05-28"},
        )
    )
    db_session.commit()
    monkeypatch.setattr(service_module, "_load_optional_json", lambda *args, **kwargs: pytest.fail("loaded fixture history"))

    history = service_module._history_from_repository_or_fixture(
        db_session,
        run_date=date(2026, 5, 29),
        market="TW",
        symbols=["2330.TW"],
        fixture_dir=FIXTURE_DIR,
        allow_fixture_fallback=False,
    )
    empty_history = service_module._history_from_repository_or_fixture(
        db_session,
        run_date=date(2026, 5, 29),
        market="TW",
        symbols=["2454.TW"],
        fixture_dir=FIXTURE_DIR,
        allow_fixture_fallback=False,
    )

    assert [item["symbol"] for item in history] == ["2330.TW"]
    assert empty_history == []
