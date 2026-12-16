from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ai_stock_sentinel import api
from ai_stock_sentinel.auth.allowlist import AllowedGoogleAccount
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.auth.jwt_handler import create_access_token
from ai_stock_sentinel.calibration.monthly_store import (
    CONTEXT_DAILY_RADAR,
    CONTEXT_GENERAL_ANALYSIS,
    TRACK_DAILY_RADAR,
    TRACK_GENERAL_ANALYSIS,
    extract_monthly_summary,
    market_symbol,
    read_monthly_calibration_reports,
    save_monthly_calibration_report,
)
from ai_stock_sentinel.db.models import (
    AnalysisCalibrationSample,
    AnalysisForwardValidationResult,
    DailyRadarCandidate,
    DailyRadarForwardValidationResult,
    DailyRadarRun,
    SharedBackgroundContext,
    User,
)
from ai_stock_sentinel.db.session import Base, get_db


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[model.__table__ for model in (
        SharedBackgroundContext, DailyRadarRun, DailyRadarCandidate, DailyRadarForwardValidationResult,
        AnalysisCalibrationSample, AnalysisForwardValidationResult, User, AllowedGoogleAccount,
    )])
    yield engine
    engine.dispose()


def test_monthly_upsert_replaces_only_the_same_track_market_and_month(engine):
    generated = datetime(2024, 3, 1, 9, tzinfo=timezone(timedelta(hours=8)))
    with Session(engine) as db:
        def save(track, month, markdown, market="TW"):
            save_monthly_calibration_report(
                db, track=track, market=market, year=2024, month=month,
                report_json={"metadata": {"report_version": markdown}},
                report_markdown=markdown, generated_at=generated,
            )

        assert read_monthly_calibration_reports(db) == {
            "available_months": [], "selected_month": None,
            TRACK_DAILY_RADAR: None, TRACK_GENERAL_ANALYSIS: None,
        }
        save(TRACK_DAILY_RADAR, 2, "first")
        save(TRACK_GENERAL_ANALYSIS, 2, "other track")
        save(TRACK_DAILY_RADAR, 3, "latest")
        save(TRACK_DAILY_RADAR, 1, "oldest")
        save(TRACK_DAILY_RADAR, 4, "other market", "US")
        save(TRACK_DAILY_RADAR, 2, "revised", " tw ")
        db.commit()
        rows = db.scalars(select(SharedBackgroundContext)).all()
        assert len(rows) == 5
        row = next(row for row in rows if row.replay_key == "monthly_rule_review:TW:2024-02")
        assert row.symbol == "__MARKET_TW__" and row.context_type == CONTEXT_DAILY_RADAR
        assert row.as_of_date == date(2024, 2, 29)
        assert row.freshness == "fresh" and row.applicable_consumers == ["daily_radar", "calibration"]
        assert row.payload["version"] == "monthly-calibration-store-v1"
        assert datetime.fromisoformat(row.payload["generated_at"]) == generated.astimezone(UTC)
        assert row.payload["generated_at"].endswith("+00:00")
        latest = read_monthly_calibration_reports(db)
        assert latest["available_months"] == ["2024-03", "2024-02", "2024-01"]
        assert latest["selected_month"] == "2024-03" and latest[TRACK_GENERAL_ANALYSIS] is None
        assert latest[TRACK_DAILY_RADAR]["report_markdown"] == "latest"
        prior = read_monthly_calibration_reports(db, market="tw", month="2024-02", limit=1)
        assert prior["available_months"] == ["2024-03"] and prior["selected_month"] == "2024-02"
        assert prior[TRACK_DAILY_RADAR]["report_version"] == "revised"
        assert prior[TRACK_GENERAL_ANALYSIS]["report_markdown"] == "other track"
        missing = read_monthly_calibration_reports(db, month="2024-09")
        assert missing[TRACK_DAILY_RADAR] is missing[TRACK_GENERAL_ANALYSIS] is None
        with pytest.raises(ValueError):
            read_monthly_calibration_reports(db, month="2024-13")
        for market in ("A" * 19 + "X", "A" * 19 + "Y"):
            assert len(market_symbol(market)) <= 20
            save(TRACK_DAILY_RADAR, 1, market, market)
        assert read_monthly_calibration_reports(db, market="A" * 19 + "X")[TRACK_DAILY_RADAR]["market"].endswith("X")


@pytest.mark.parametrize("track", [TRACK_DAILY_RADAR, TRACK_GENERAL_ANALYSIS])
def test_summary_uses_selected_months_and_unique_samples_without_counting_each_window(track):
    coverage = {"selected_samples": 7, "selected_validation_rows": 21, "coverage": 0.0}
    report = {
        "metadata": {"report_version": "v1"}, "auto_change_eligible": False,
        "cohort": {"selected_months": ["2026-01", "2026-02"],
                   "training_months": ["2026-01"], "holdout_month": "2026-02"},
        "completeness_watermarks": [
            {"month": "2025-12", "validated_coverage": .1},
            {"month": "2026-01", "validated_coverage": .95},
            {"month": "2026-02", "validated_coverage": .8},
        ],
        "candidate_configs": [{"auto_change_eligible": False, "eligibility_reason": "insufficient_date_blocks"}] * 2,
    }
    if track == TRACK_DAILY_RADAR:
        report["replay_coverage"] = coverage
        report["rule_recommendations"] = [{"automated_recommendation": "monitor"}]
    else:
        report["coverage"] = coverage | {"replay_coverage": 0.0}
    summary = extract_monthly_summary(track, report)
    assert summary["report_version"] == "v1" and summary["automation_eligible"] is False
    assert summary["evaluated_months"] == ["2026-01", "2026-02"]
    assert summary["training_months"] == ["2026-01"] and summary["holdout_months"] == ["2026-02"]
    assert summary["sample_count"] == 7
    assert summary["validated_coverage"] == .8 and summary["replay_coverage"] == 0
    assert summary["blocking_reasons"] == ["insufficient_date_blocks"]
    assert summary["decision_status"] == "insufficient_date_blocks"
    assert summary["recommended_action"] == ("monitor" if track == TRACK_DAILY_RADAR else None)
    report["completeness_watermarks"].pop()
    assert extract_monthly_summary(track, report)["validated_coverage"] is None
    empty = extract_monthly_summary(track, {"cohort": None, "candidate_configs": [None], "metadata": []})
    assert all(value is None or value == [] for value in empty.values())


def test_monthly_jobs_persist_both_tracks_for_authenticated_read_only_access(engine, monkeypatch):
    def database():
        with Session(engine) as db:
            yield db

    # Other API fixtures can install a user override on this shared app.
    monkeypatch.delitem(api.app.dependency_overrides, get_current_user, raising=False)
    monkeypatch.setitem(api.app.dependency_overrides, get_db, database)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    monkeypatch.setenv("JWT_SECRET", "monthly-test-signing-key-only-for-local-tests")
    with Session(engine) as db:
        user = User(google_sub="test-reader", email="reader@example.org")
        db.add_all([user, AllowedGoogleAccount(google_sub=user.google_sub, email=user.email)])
        db.commit()
        headers = {"Authorization": f"Bearer {create_access_token(user.id, user.email)}"}
    client = TestClient(api.app)
    path = "/daily-radar/calibration/monthly"
    assert client.get(path).status_code in (401, 403)
    for params in ({"month": "2026-2"}, {"month": "2026-00"}, {"month": "2026-13"},
                   {"limit": 0}, {"limit": 25}):
        assert client.get(path, headers=headers, params=params).status_code == 422
    empty = client.get(path, headers=headers)
    assert empty.status_code == 200 and empty.json()["selected_month"] is None
    reports = {}
    for track, url in (
        (TRACK_DAILY_RADAR, "/internal/daily-radar/rule-review/monthly"),
        (TRACK_GENERAL_ANALYSIS, "/internal/analysis-calibration/monthly"),
    ):
        response = client.post(url, json={"year": 2026, "month": 2, "market": "TW"},
                               headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200
        reports[track] = response.json()
    with Session(engine) as db:
        rows = db.scalars(select(SharedBackgroundContext)).all()
        assert {r.context_type for r in rows} == {CONTEXT_DAILY_RADAR, CONTEXT_GENERAL_ANALYSIS}

    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cur, sql, *args: statements.append(sql))
    response = client.get(path, headers=headers, params={"month": "2026-02"})
    assert response.status_code == 200
    assert statements and all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    result = response.json()
    assert result["available_months"] == ["2026-02"] and result["selected_month"] == "2026-02"
    for track, report in reports.items():
        stored = result[track]
        assert stored["track"] == track and stored["report_month"] == "2026-02" and stored["market"] == "TW"
        assert stored["report_json"] == report["report_json"]
        assert stored["report_markdown"] == report["report_markdown"]
        assert stored["report_version"] == report["report_json"]["metadata"]["report_version"]
        assert stored["summary"]["automation_eligible"] is False
        assert stored["summary"]["blocking_reasons"] == ["insufficient_mature_months"]
