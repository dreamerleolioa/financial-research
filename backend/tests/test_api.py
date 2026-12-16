from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from ai_stock_sentinel import api
from ai_stock_sentinel.analysis import router as analysis_router
from ai_stock_sentinel.analysis.application.analysis_cache import (
    fetch_and_store_raw_data,
    upsert_analysis_cache,
)
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.data_sources.taiwan_price_limits import TaiwanPriceLimitSnapshot
from ai_stock_sentinel.models import StockSnapshot

# ---------------------------------------------------------------------------
# Shared test fixtures
# ---------------------------------------------------------------------------

_SNAPSHOT = StockSnapshot(
    symbol="2330.TW",
    currency="TWD",
    current_price=100.0,
    previous_close=99.0,
    day_open=99.5,
    day_high=101.0,
    day_low=98.5,
    volume=123456,
    recent_closes=[98.0, 99.0, 100.0],
    fetched_at="2026-03-03T00:00:00+00:00",
)

_CLEANED_NEWS = {
    "date": "2026-03-03",
    "title": "台積電 2 月營收年增",
    "mentioned_numbers": ["2,600", "18.2%"],
    "sentiment_label": "positive",
}


def _make_graph(final_state: dict[str, Any]):
    """Build a mock compiled graph that returns *final_state* when invoked."""
    graph = MagicMock()
    graph.invoke.return_value = final_state
    return graph


def _fake_user():
    user = MagicMock()
    user.id = 1
    user.email = "test@example.com"
    user.name = "Test User"
    user.avatar_url = None
    user.is_active = True
    user.deleted_at = None
    return user


def _fake_db():
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    db.execute.return_value.scalar.return_value = 0
    return db


@pytest.fixture(autouse=True)
def _disable_external_symbol_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analysis_router, "_check_symbol_exists", lambda symbol: None)
    monkeypatch.setattr(
        analysis_router,
        "fetch_taiwan_price_limits_with_deadline",
        lambda symbol: TaiwanPriceLimitSnapshot.unknown(),
    )


def _client_with_graph(graph) -> TestClient:
    api.app.dependency_overrides[analysis_router.get_graph] = lambda: graph
    api.app.dependency_overrides[get_current_user] = _fake_user
    api.app.dependency_overrides[get_db] = _fake_db
    return TestClient(api.app)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def test_lifespan_aborts_when_alembic_migration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alembic import command

    def fail_upgrade(*_args, **_kwargs) -> None:
        raise RuntimeError("migration confirmation missing")

    monkeypatch.setattr(command, "upgrade", fail_upgrade)

    async def start_app() -> None:
        async with api.lifespan(api.app):
            pytest.fail("application started after migration failure")

    with pytest.raises(RuntimeError, match="migration confirmation missing"):
        asyncio.run(start_app())


def test_health_endpoint() -> None:
    client = TestClient(api.app)
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("fails", [False, True])
def test_verify_startup_never_runs_migrations(monkeypatch, fails) -> None:
    from alembic import command

    monkeypatch.setenv("DATABASE_MIGRATION_MODE", "verify")
    upgrade = MagicMock()
    current = MagicMock(side_effect=RuntimeError("database is behind") if fails else None)
    monkeypatch.setattr(command, "upgrade", upgrade)
    monkeypatch.setattr(command, "current", current)

    async def start_app():
        async with api.lifespan(api.app):
            assert not fails

    if fails:
        with pytest.raises(RuntimeError, match="database is behind"):
            asyncio.run(start_app())
    else:
        asyncio.run(start_app())
    upgrade.assert_not_called()
    assert current.call_args.kwargs["check_heads"] is True


def test_invalid_migration_mode_refuses_startup(monkeypatch) -> None:
    from alembic import command

    monkeypatch.setenv("DATABASE_MIGRATION_MODE", "verfy")
    upgrade = MagicMock()
    monkeypatch.setattr(command, "upgrade", upgrade)

    async def start_app():
        async with api.lifespan(api.app):
            pytest.fail("invalid mode started application")

    with pytest.raises(ValueError, match="DATABASE_MIGRATION_MODE"):
        asyncio.run(start_app())
    upgrade.assert_not_called()


def test_startup_checks_database_target_before_migration(monkeypatch) -> None:
    from alembic import command

    monkeypatch.setenv("DATABASE_URL", "postgresql://app:unused@localhost/zeabur")
    monkeypatch.setenv("EXPECTED_DATABASE_NAME", "financial_research_test")
    upgrade, current = MagicMock(), MagicMock()
    monkeypatch.setattr(command, "upgrade", upgrade)
    monkeypatch.setattr(command, "current", current)

    async def start_app():
        async with api.lifespan(api.app):
            pytest.fail("application started against source database")

    with pytest.raises(RuntimeError, match="EXPECTED_DATABASE_NAME"):
        asyncio.run(start_app())
    upgrade.assert_not_called()
    current.assert_not_called()


def test_legacy_fetch_raw_data_endpoint_is_not_registered() -> None:
    client = TestClient(api.app)
    response = client.post("/internal/fetch-raw-data", json={"symbol": "2330.TW"})

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_analyze_returns_snapshot_and_analysis(monkeypatch) -> None:
    monkeypatch.setattr(analysis_router, "resolve_symbol_name", lambda symbol: None)
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果：看漲",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["snapshot"]["symbol"] == "2330.TW"
    assert body["analysis"] == "分析結果：看漲"
    assert body["cleaned_news"] is None
    assert body["errors"] == []
    assert body["local_signals"] is None


def test_analyze_returns_cleaned_news_when_present() -> None:
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": _CLEANED_NEWS,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post(
        "/analyze",
        json={
            "symbol": "2330.TW",
            "news_text": "2026-03-03 台積電 2 月營收 2,600 億元，年增 18.2%",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["cleaned_news"]["sentiment_label"] == "positive"
    assert body["errors"] == []


def test_analyze_raw_news_items_not_exposed_in_response() -> None:
    """raw_news_items is internal graph state and must not appear in the response."""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "raw_news_items": [{"title": "secret"}],
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "raw_news_items" not in response.json()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_analyze_validation_error_when_symbol_empty() -> None:
    client = TestClient(api.app)
    response = client.post("/analyze", json={"symbol": ""})

    assert response.status_code == 422


def test_analyze_rejects_non_taiwan_symbol() -> None:
    client = TestClient(api.app)

    response = client.post("/analyze", json={"symbol": "AAPL"})

    assert response.status_code == 422
    assert "目前僅支援台灣上市" in response.json()["detail"][0]["msg"]


def test_analyze_rejects_oversized_symbol() -> None:
    client = TestClient(api.app)

    response = client.post("/analyze", json={"symbol": f"{'1' * 10000}.TW"})

    assert response.status_code == 422
    assert "目前僅支援台灣上市" in response.json()["detail"][0]["msg"]


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_analyze_graph_exception_returns_error_code() -> None:
    graph = MagicMock()
    graph.invoke.side_effect = RuntimeError("yfinance data source temporarily unavailable")
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["snapshot"] == {}
    assert body["analysis"] == ""
    assert body["errors"][0]["code"] == "ANALYZE_RUNTIME_ERROR"
    assert body["errors"][0]["message"] == "分析暫時無法完成，請稍後再試。"
    assert "yfinance" not in body["errors"][0]["message"]


def test_analyze_missing_snapshot_returns_traceable_error() -> None:
    graph = _make_graph(
        {
            "snapshot": None,
            "analysis": None,
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    error_codes = {item["code"] for item in body["errors"]}
    assert "MISSING_SNAPSHOT" in error_codes
    assert "MISSING_ANALYSIS" not in error_codes


def test_analyze_graph_errors_propagated_to_response() -> None:
    """Errors accumulated during graph execution are included in response."""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [{"code": "RSS_FETCH_ERROR", "message": "timeout"}],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    error_codes = {item["code"] for item in body["errors"]}
    assert "RSS_FETCH_ERROR" in error_codes


def test_analyze_response_includes_analysis_detail() -> None:
    """AnalyzeResponse 必須包含 analysis_detail 欄位（含 summary/risks/technical_signal）。"""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "台積電股價穩定",
            "analysis_detail": {
                "summary": "台積電股價穩定，技術面偏多。",
                "risks": ["外資動向不確定", "匯率風險"],
                "technical_signal": "bullish",
            },
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert "analysis_detail" in body, "Missing 'analysis_detail' in response"
    detail = body["analysis_detail"]
    assert detail["summary"] == "台積電股價穩定，技術面偏多。"
    assert detail["risks"] == ["外資動向不確定", "匯率風險"]
    assert detail["technical_signal"] == "bullish"


def test_analyze_response_includes_shared_context_without_passing_it_to_graph(monkeypatch) -> None:
    """Shared context is response evidence only, not graph/LLM input."""
    import ai_stock_sentinel.analysis.router as api_module

    monkeypatch.setattr(
        api_module,
        "_read_shared_context_for_symbol",
        lambda db, *, symbol, consumer: {
            "version": "shared-context-read-v1",
            "symbol": symbol,
            "consumer": consumer,
            "contexts": [
                {
                    "context_type": "weekly_major_holders",
                    "source": {"domain": "background_context", "provider": "fixture"},
                    "as_of_date": "2026-06-07",
                    "freshness": "fresh",
                    "missing_reason": None,
                    "replay_key": "background_context:2330.TW:weekly_major_holders:2026-06-07",
                    "applicable_consumers": ["analyze"],
                    "payload": {"major_holder_ratio": 0.61},
                }
            ],
            "caveats": [
                {
                    "context_type": "weekly_major_holders",
                    "label": "大戶持股集中背景",
                    "source": {"domain": "background_context", "provider": "fixture"},
                    "as_of_date": "2026-06-07",
                    "freshness": "fresh",
                    "missing_reason": None,
                    "replay_key": "background_context:2330.TW:weekly_major_holders:2026-06-07",
                    "applicable_consumers": ["analyze"],
                }
            ],
            "data_quality": {
                "status": "fresh",
                "freshness_counts": {"fresh": 1, "stale": 0, "missing": 0, "unknown": 0},
                "missing_reasons": [],
                "blocking": False,
            },
        },
    )
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["shared_context"]["version"] == "shared-context-read-v1"
    assert body["shared_context"]["consumer"] == "analyze"
    assert body["shared_context"]["caveats"][0]["context_type"] == "weekly_major_holders"
    graph_input = graph.invoke.call_args.args[0]
    assert "shared_context" not in graph_input
    assert "background_context" not in graph_input


def test_analyze_response_includes_chip_stability_context_without_passing_it_to_graph(monkeypatch) -> None:
    """TDCC chip stability is response evidence only, not graph/LLM input or technical score."""
    import ai_stock_sentinel.analysis.router as api_module

    monkeypatch.setattr(api_module, "_read_shared_context_for_symbol", lambda *a, **kw: None)
    monkeypatch.setattr(
        api_module,
        "weekly_major_holders_projection_by_symbol",
        lambda db, *, symbols, consumer, reference_date: {
            symbols[0]: {
                "status": "fresh",
                "as_of_date": "2026-06-13",
                "previous_as_of_date": "2026-06-06",
                "thousand_lot_holder_ratio": 38.2,
                "thousand_lot_holder_ratio_delta_pp": 1.52,
                "consecutive_thousand_lot_holder_ratio_increase_count": 1,
            }
        },
    )
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["chip_stability_context"] == {
        "source": "tdcc_weekly_major_holders",
        "status": "fresh",
        "as_of_date": "2026-06-13",
        "previous_as_of_date": "2026-06-06",
        "thousand_lot_holder_ratio": 38.2,
        "thousand_lot_holder_ratio_delta_pp": 1.52,
        "state": "stable",
        "trend": "improving",
        "summary": "千張大戶持股比例增加，籌碼穩定性提升。",
        "caveats": [
            {
                "code": "weekly_chip_stability_companion_only",
                "message": "TDCC 週頻籌碼穩定性補充，不納入 technical score 或 Daily Radar ranking。",
            }
        ],
    }
    graph_input = graph.invoke.call_args.args[0]
    assert "chip_stability_context" not in graph_input
    assert body["technical_profile"] is not None
    assert body["technical_profile"]["companion_context_refs"]["chip_stability_context"] == "tdcc_weekly_major_holders"
    assert "technical_profile" not in graph_input


def test_analyze_response_includes_phase1_observation_without_passing_it_to_graph(monkeypatch) -> None:
    """Phase 1 AVWAP projection is response evidence only, not graph/LLM input."""
    import ai_stock_sentinel.analysis.router as api_module

    monkeypatch.setattr(api_module, "_read_shared_context_for_symbol", lambda *a, **kw: None)
    monkeypatch.setattr(
        api_module,
        "_read_phase1_observation_for_analyze",
        lambda db, *, user_id, symbol, data_date, current_price=None: {
            "symbol": symbol,
            "data_date": data_date.isoformat(),
            "freshness": "fresh",
            "missing_reason": None,
            "anchors": {"swing_low_60d": {"avwap": 900.25}},
            "data_quality": {"estimated": False, "missing_reason": None},
        },
    )
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["phase1_observation"]["symbol"] == "2330.TW"
    assert body["phase1_observation"]["freshness"] == "fresh"
    assert body["phase1_observation"]["anchors"]["swing_low_60d"]["avwap"] == 900.25
    graph_input = graph.invoke.call_args.args[0]
    assert "phase1_observation" not in graph_input
    assert "phase1_avwap" not in graph_input


def test_analyze_phase1_observation_read_failure_is_nonblocking(monkeypatch) -> None:
    import ai_stock_sentinel.phase1_avwap.projection as projection_module

    monkeypatch.setattr(analysis_router, "_read_shared_context_for_symbol", lambda *a, **kw: None)

    def _raise(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(projection_module, "resolve_phase1_managed_universe", _raise)
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["analysis"] == "分析結果"
    assert body["phase1_observation"]["freshness"] == "missing"
    assert body["phase1_observation"]["missing_reason"] == "phase1_snapshot_read_failed"
    assert body["phase1_observation"]["data_quality"]["blocking"] is False


def test_analyze_response_includes_strategy_fields() -> None:
    """AnalyzeResponse 必須包含 strategy/confidence 欄位（值可為 None）。"""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
            "confidence_score": 65,
            "cross_validation_note": "三維共振，信心偏高",
            "strategy_type": "mid_term",
            "entry_zone": "現價附近分批買進",
            "stop_loss": "近20日低點 - 3% 或跌破 MA60",
            "holding_period": "1-3 個月",
            "action_plan_tag": "opportunity",
            "action_plan": {
                "action": "分批佈局（首筆 20-30%）",
                "defense_line": "近20日低點 - 3% 或跌破 MA60",
                "thesis_points": ["法人籌碼偏多"],
                "invalidation_conditions": ["跌破 MA20"],
            },
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    for field in ["confidence_score", "cross_validation_note", "strategy_type",
                  "entry_zone", "stop_loss", "holding_period",
                  "risk_state", "risk_state_label", "discipline_triggers",
                  "observation_conditions", "risk_control_reference",
                  "command_language_deprecated"]:
        assert field in body, f"Missing field '{field}' in response"
    assert body["confidence_score"] == 65
    assert body["strategy_type"] == "mid_term"
    assert body["risk_state"] == "setup_observation"
    assert body["risk_state_label"] == "可觀察 setup"
    assert body["observation_conditions"] == ["法人籌碼偏多"]
    assert body["discipline_triggers"] == ["跌破 MA20"]
    assert body["risk_control_reference"]["reference_type"] == "setup_risk_control_reference"
    assert body["command_language_deprecated"]["action_plan_action"] == "分批佈局（首筆 20-30%）"


def test_analyze_response_includes_extended_technical_indicators(monkeypatch: pytest.MonkeyPatch) -> None:
    """AnalyzeResponse keeps raw indicators and adds canonical technical_profile."""
    monkeypatch.setattr(analysis_router, "MARKET_CLOSE", analysis_router._time.min)
    closes = [100.0 + idx * 0.5 for idx in range(40)]
    snapshot = asdict(_SNAPSHOT)
    snapshot.update({
        "current_price": closes[-1],
        "recent_closes": closes,
        "recent_highs": [price + 1.0 for price in closes],
        "recent_lows": [price - 1.0 for price in closes],
        "recent_volumes": [1000 + idx * 10 for idx in range(40)],
    })
    graph = _make_graph(
        {
            "snapshot": snapshot,
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["is_final"] is True
    indicators = body["technical_indicators"]
    assert indicators["ma5"] is not None
    assert indicators["ma20"] is not None
    assert indicators["ma60"] is None
    assert indicators["high_20d"] is not None
    assert indicators["avg_volume_20"] == pytest.approx(sum(snapshot["recent_volumes"][-20:]) / 20)
    assert indicators["avg_volume_60"] is None
    assert indicators["low_20d"] is not None
    assert indicators["high_60d"] is None
    assert indicators["low_60d"] is None
    assert indicators["kd_k"] is not None
    assert indicators["kd_d"] is not None
    assert indicators["kd_signal"] in {"bullish_cross", "bearish_cross", "neutral"}
    assert indicators["kd_zone"] in {"oversold", "overbought", "neutral"}
    assert indicators["adx"] is not None
    assert indicators["adx_trend_strength"] in {"strong", "neutral", "weak"}
    assert indicators["adx_trend_direction"] in {"bullish", "bearish", "neutral"}
    assert indicators["obv"] is not None
    assert indicators["obv_signal"] in {
        "price_volume_confirm",
        "bearish_divergence",
        "bullish_divergence",
        "price_volume_weak",
        "neutral",
    }
    assert indicators["obv_trend_20d"] in {"rising", "falling", "flat"}
    assert indicators["obv_trend_mid_long"] is None
    assert indicators["obv_trend_mid_long_window"] is None
    profile = body["technical_profile"]
    assert profile["version"] == "technical-layer-v5"
    assert profile["primary_score_inputs"]["ma_structure"]["state"] in {
        "bullish_alignment",
        "above_ma20",
    }
    assert profile["risk_overheat_filters"]["rsi_state"]["impact"] <= 0
    assert profile["secondary_evidence"]["kd"]["impact"] in {-1, 0, 1}
    assert profile["score_summary"]["technical_score"] == round(
        50 + profile["score_summary"]["capped_total"] * (17 / 5)
    )
    assert profile["data_quality"]["lookback_days_available"] == 40
    assert "lookback_60d" in profile["data_quality"]["missing_fields"]


def test_extract_indicators_persists_canonical_volume_ratio() -> None:
    import ai_stock_sentinel.analysis.router as api_module

    closes = [100.0 + idx for idx in range(21)]
    volumes = [100.0] * 20 + [150.0]
    result = {
        "snapshot": {
            "current_price": closes[-1],
            "recent_closes": closes,
            "recent_highs": [price + 1.0 for price in closes],
            "recent_lows": [price - 1.0 for price in closes],
            "recent_volumes": volumes,
            "recent_volume_dates": ["2026-07-29"] * 20 + ["2026-07-30"],
            "fetched_at": "2026-07-30T05:00:00+00:00",
        },
    }

    indicators = api_module._extract_indicators(result, is_final=False)

    assert indicators["volume_ratio"] == pytest.approx(volumes[-1] / (sum(volumes[-20:]) / 20))
    assert indicators["avg_volume_20"] == pytest.approx(sum(volumes[:-1]) / 20)


def test_analyze_persists_intraday_average_volumes_with_actual_finality(monkeypatch) -> None:
    """General cache and daily log must exclude the unfinished current-day volume."""
    import ai_stock_sentinel.analysis.router as api_module

    closes = [100.0 + idx for idx in range(21)]
    volumes = [1_000.0 + idx * 10 for idx in range(20)] + [9_999.0]
    snapshot = {
        "symbol": "2330.TW",
        "current_price": closes[-1],
        "recent_closes": closes,
        "recent_highs": [price + 1.0 for price in closes],
        "recent_lows": [price - 1.0 for price in closes],
        "recent_volumes": volumes,
        "recent_volume_dates": ["2026-07-29"] * 20 + ["2026-07-30"],
        "fetched_at": "2026-07-30T05:00:00+00:00",
    }
    graph = _make_graph({
        "snapshot": snapshot,
        "analysis": "盤中分析",
        "signal_confidence": 55,
        "action_plan_tag": "neutral",
        "errors": [],
    })
    captured: dict[str, dict] = {}

    monkeypatch.setattr(api_module, "get_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "MARKET_CLOSE", api_module._time.max)
    monkeypatch.setattr(api_module, "resolve_symbol_name", lambda symbol: None)
    monkeypatch.setattr(api_module, "upsert_analysis_cache", lambda db, data: captured.setdefault("cache", data))

    response = _client_with_graph(graph).post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    expected_average = pytest.approx(sum(volumes[:-1]) / 20)
    assert captured["cache"]["is_final"] is False
    assert captured["cache"]["indicators"]["avg_volume_20"] == expected_average


# ---------------------------------------------------------------------------
# NQ-5: cleaned_news_quality in API response
# ---------------------------------------------------------------------------


def test_analyze_response_has_cleaned_news_quality_field() -> None:
    """AnalyzeResponse 必須包含 cleaned_news_quality 欄位（值可為 None）。"""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert "cleaned_news_quality" in body, "Missing 'cleaned_news_quality' in response"


def test_analyze_response_cleaned_news_quality_contains_score_and_flags() -> None:
    """當 cleaned_news_quality 非 None 時，必須包含 quality_score 與 quality_flags。"""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "cleaned_news_quality": {
                "quality_score": 65,
                "quality_flags": ["DATE_UNKNOWN"],
            },
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    quality = body["cleaned_news_quality"]
    assert quality is not None
    assert quality["quality_score"] == 65
    assert quality["quality_flags"] == ["DATE_UNKNOWN"]


def test_analyze_response_cleaned_news_quality_none_when_absent() -> None:
    """graph 未回傳 cleaned_news_quality 時，欄位應為 None。"""
    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "cleaned_news": None,
            "errors": [],
        }
    )
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["cleaned_news_quality"] is None


def test_analyze_response_has_news_display_field() -> None:
    """AnalyzeResponse 必須包含 news_display 欄位（值可為 None）。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "news_display" in response.json()


def test_analyze_response_news_display_contains_expected_fields() -> None:
    """news_display 非 None 時，應包含 title、date、source_url。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "news_display": {
            "title": "台積電 Q1 法說會",
            "date": "2026-03-05",
            "source_url": "https://example.com/news/1",
        },
        "errors": [],
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    display = body["news_display"]
    assert display["title"] == "台積電 Q1 法說會"
    assert display["date"] == "2026-03-05"
    assert display["source_url"] == "https://example.com/news/1"


# ---------------------------------------------------------------------------
# Session 2: action_plan_tag & institutional_flow_label
# ---------------------------------------------------------------------------


def test_api_response_includes_action_plan_tag_field() -> None:
    """AnalyzeResponse 必須包含 action_plan_tag 欄位。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "action_plan_tag": "opportunity",
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert "action_plan_tag" in body
    assert body["action_plan_tag"] == "opportunity"


def test_api_response_action_plan_tag_none_when_absent() -> None:
    """graph 未回傳 action_plan_tag 時，欄位應為 None。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert response.json()["action_plan_tag"] is None


def test_api_response_includes_institutional_flow_label_field() -> None:
    """institutional_flow 有 flow_label 且無 error 時，institutional_flow_label 應浮出。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": {
            "flow_label": "institutional_accumulation",
            "foreign_buy": 1000.0,
        },
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert "institutional_flow_label" in body
    assert body["institutional_flow_label"] == "institutional_accumulation"


def test_api_response_institutional_flow_label_none_when_error() -> None:
    """institutional_flow 含 error 欄位時，institutional_flow_label 應為 None。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": {
            "error": "INSTITUTIONAL_FETCH_ERROR",
        },
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert response.json()["institutional_flow_label"] is None


# ---------------------------------------------------------------------------
# Session 3: sentiment_label, action_plan, data_sources
# ---------------------------------------------------------------------------


def test_api_response_includes_sentiment_label_from_cleaned_news() -> None:
    """cleaned_news 有 sentiment_label 時，AnalyzeResponse.sentiment_label 應浮出。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": _CLEANED_NEWS,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert response.json()["sentiment_label"] == "positive"


def test_api_response_sentiment_label_is_none_when_cleaned_news_absent() -> None:
    """cleaned_news 為 None 時，sentiment_label 應為 None。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert response.json()["sentiment_label"] is None


def test_api_response_includes_action_plan_dict() -> None:
    """action_plan 在 state 有值時，AnalyzeResponse.action_plan 應回傳 dict。"""
    _action_plan = {
        "action": "觀望",
        "target_zone": "現價附近",
        "defense_line": "890",
        "momentum_expectation": "中性",
    }
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
        "action_plan": _action_plan,
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    body = response.json()
    assert body["action_plan"] == _action_plan


def test_api_response_data_sources_includes_yfinance_when_snapshot_present() -> None:
    """snapshot 有值時，data_sources 應包含 yfinance。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "yfinance" in response.json()["data_sources"]


def test_api_response_data_sources_includes_google_news_rss_when_raw_news_present() -> None:
    """raw_news_items 有值時，data_sources 應包含 google-news-rss。"""
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": [{"title": "新聞一", "url": None}],
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "google-news-rss" in response.json()["data_sources"]


def test_api_response_data_sources_uses_actual_fundamental_provider() -> None:
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
        "fundamental_data": {
            "symbol": "2330.TW",
            "source_provider": "OfficialCachedFundamental",
        },
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "official-cached-fundamental" in response.json()["data_sources"]
    assert "finmind-fundamental" not in response.json()["data_sources"]


def test_api_response_data_sources_includes_composite_fundamental_providers() -> None:
    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "cleaned_news": None,
        "errors": [],
        "institutional_flow": None,
        "raw_news_items": None,
        "fundamental_data": {
            "symbol": "2330.TW",
            "source_provider": "OfficialCachedFundamental+FinMindFundamental",
        },
    })
    client = _client_with_graph(graph)

    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert "official-cached-fundamental" in response.json()["data_sources"]
    assert "finmind-fundamental" in response.json()["data_sources"]


# ---------------------------------------------------------------------------
# Task 5: POST /analyze/position
# ---------------------------------------------------------------------------

_POSITION_SNAPSHOT = StockSnapshot(
    symbol="2330.TW",
    currency="TWD",
    current_price=1050.0,
    previous_close=1040.0,
    day_open=1040.0,
    day_high=1060.0,
    day_low=1035.0,
    volume=5000000,
    recent_closes=[1000.0, 1010.0, 1020.0, 1030.0, 1040.0, 1050.0],
    fetched_at="2026-03-10T00:00:00+00:00",
)

_POSITION_FINAL_STATE = {
    "snapshot": asdict(_POSITION_SNAPSHOT),
    "analysis": "持倉診斷結果",
    "analysis_detail": {
        "summary": "持倉安全",
        "risks": [],
        "technical_signal": "bullish",
        "institutional_flow": "accumulation",
        "sentiment_label": "positive",
        "tech_insight": "多頭排列",
        "inst_insight": "法人買超",
        "news_insight": "無重大利空",
        "final_verdict": "建議繼續持有",
        "fundamental_insight": None,
    },
    "entry_price": 980.0,
    "profit_loss_pct": 7.14,
    "position_status": "profitable_safe",
    "position_narrative": "目前獲利已脫離成本區，持股安全緩衝充足。",
    "trailing_stop": 980.0,
    "trailing_stop_reason": "獲利超過 5%，停損位上移至成本價保本",
    "recommended_action": "Hold",
    "exit_reason": None,
    "distance_to_trailing_stop_pct": 7.14,
    "distance_to_support_pct": 9.38,
    "unrealized_pnl": None,
    "holding_days": None,
    "cleaned_news": None,
    "errors": [],
    "confidence_score": 70,
    "institutional_flow": {"flow_label": "accumulation"},
}

_DISTRIBUTION_POSITION_FINAL_STATE = {
    **_POSITION_FINAL_STATE,
    "entry_price": 800.0,
    "profit_loss_pct": 31.25,
    "position_status": "profitable_safe",
    "recommended_action": "Trim",
    "exit_reason": "法人持續出貨，建議逢高分批減碼保護獲利",
    "institutional_flow": {"flow_label": "distribution"},
}


def test_shared_context_read_reports_missing_and_stale_without_blocking(monkeypatch) -> None:
    import ai_stock_sentinel.shared_context as shared_context_module

    monkeypatch.setattr(
        shared_context_module,
        "get_shared_background_context_trace_by_symbol",
        lambda db, *, symbols, consumer, **_kwargs: {
            symbols[0]: [
                {
                    "context_type": "weekly_major_holders",
                    "source": {"domain": "background_context", "provider": "fixture"},
                    "as_of_date": "2026-05-31",
                    "freshness": "stale",
                    "missing_reason": None,
                    "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-31",
                    "applicable_consumers": [consumer],
                    "payload": {"major_holder_ratio": 0.61},
                },
                {
                    "context_type": "full_margin",
                    "source": {
                        "domain": "background_context",
                        "provider": "shared_background_context_cache",
                        "status": "cache_miss",
                    },
                    "as_of_date": None,
                    "freshness": "missing",
                    "missing_reason": "context_cache_missing",
                    "replay_key": "background_context:2330.TW:full_margin:missing",
                    "applicable_consumers": [consumer],
                    "payload": {},
                },
            ]
        },
    )

    payload = shared_context_module.read_shared_context_for_symbol(
        MagicMock(),
        symbol="2330.TW",
        consumer="analyze",
    )

    assert payload["consumer"] == "analyze"
    assert payload["data_quality"]["status"] == "partial"
    assert payload["data_quality"]["blocking"] is False
    assert payload["data_quality"]["freshness_counts"]["stale"] == 1
    assert payload["data_quality"]["freshness_counts"]["missing"] == 1
    assert payload["data_quality"]["missing_reasons"] == ["context_cache_missing"]
    assert payload["caveats"][1]["missing_reason"] == "context_cache_missing"


def test_shared_context_read_failure_returns_nonblocking_caveat(monkeypatch) -> None:
    import ai_stock_sentinel.shared_context as shared_context_module

    def _raise(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(shared_context_module, "get_shared_background_context_trace_by_symbol", _raise)

    payload = shared_context_module.read_shared_context_for_symbol(
        MagicMock(),
        symbol="2330.TW",
        consumer="position_analysis",
    )

    assert payload["consumer"] == "position_analysis"
    assert payload["data_quality"]["status"] == "missing"
    assert payload["data_quality"]["blocking"] is False
    assert payload["caveats"][0]["missing_reason"] == "context_cache_read_failed"


# ---------------------------------------------------------------------------
# Full result cache persistence
# ---------------------------------------------------------------------------

def test_upsert_analysis_cache_stores_full_result() -> None:
    """upsert_analysis_cache should persist full_result when provided."""
    from unittest.mock import MagicMock

    db = MagicMock()
    data = {
        "symbol": "2330.TW",
        "signal_confidence": 55,
        "action_tag": "neutral",
        "recommended_action": "觀望",
        "indicators": {},
        "final_verdict": "分析結果",
        "is_final": False,
        "full_result": {"snapshot": {"symbol": "2330.TW"}, "analysis": "分析結果"},
    }

    upsert_analysis_cache(db, data)

    db.execute.assert_called_once()
    call_kwargs = db.execute.call_args
    params = call_kwargs[0][1]  # second positional arg is the params dict
    assert "full_result" in params
    assert params["full_result"] is not None


def _stored_technical_from_fetch_and_store(db: MagicMock) -> dict[str, Any]:
    params = db.execute.call_args[0][1]
    return json.loads(params["technical"])


def test_fetch_and_store_raw_data_adds_ohlcv_for_snapshot_technical() -> None:
    db = MagicMock()
    technical = {
        "current_price": 104.0,
        "day_open": 101.0,
        "recent_closes": [100.0, 102.0, 104.0],
        "recent_highs": [101.0, 103.0, 105.0],
        "recent_lows": [99.0, 101.0, 103.0],
        "recent_volumes": [1000, 1200, 1500],
    }

    fetch_and_store_raw_data(db, "2330.TW", technical=technical, institutional={}, fundamental={})

    stored = _stored_technical_from_fetch_and_store(db)
    assert stored["recent_closes"] == technical["recent_closes"]
    assert stored["ohlcv"] == {
        "open": 101.0,
        "high": 105.0,
        "low": 103.0,
        "close": 104.0,
        "volume": 1500.0,
    }
    assert "ohlcv" not in technical


def test_fetch_and_store_raw_data_preserves_existing_ohlcv() -> None:
    db = MagicMock()
    technical = {
        "current_price": 104.0,
        "recent_closes": [100.0, 102.0, 104.0],
        "ohlcv": {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10},
    }

    fetch_and_store_raw_data(db, "2330.TW", technical=technical, institutional={}, fundamental={})

    stored = _stored_technical_from_fetch_and_store(db)
    assert stored["ohlcv"] == technical["ohlcv"]


def test_fetch_and_store_raw_data_uses_volume_when_recent_volumes_missing() -> None:
    db = MagicMock()
    technical = {
        "current_price": 104.0,
        "day_open": 101.0,
        "volume": 9000,
        "recent_closes": [100.0, 102.0],
        "recent_highs": [101.0, 103.0],
        "recent_lows": [99.0, 101.0],
    }

    fetch_and_store_raw_data(db, "2330.TW", technical=technical, institutional={}, fundamental={})

    stored = _stored_technical_from_fetch_and_store(db)
    assert stored["ohlcv"] == {
        "open": 101.0,
        "high": 103.0,
        "low": 101.0,
        "close": 102.0,
        "volume": 9000.0,
    }


def test_cache_hit_returns_deterministic_fields_and_scrubs_retired_llm_payload(monkeypatch) -> None:
    """Historical cache rows must not revive retired LLM/news output."""
    from unittest.mock import MagicMock
    import ai_stock_sentinel.analysis.router as api_module
    from ai_stock_sentinel.analysis.calibration import (
        GENERAL_REPLAY_CACHE_KEY,
        build_general_analysis_replay_input,
    )
    from ai_stock_sentinel.db.session import get_db

    full = {
        "snapshot": {"symbol": "2330.TW", "current_price": 1865.0},
        "analysis": "完整分析內容",
        "signal_confidence": 37,
        "action_plan_tag": "neutral",
        "news_display_items": [{"title": "新聞標題"}],
        "fundamental_data": {"pe_ratio": 28.1},
        "is_final": False,
        "intraday_disclaimer": None,
        "errors": [],
    }
    full[GENERAL_REPLAY_CACHE_KEY] = build_general_analysis_replay_input(
        {
            "cleaned_news": {"sentiment_label": "positive", "sentiment_strength": 1.0},
            "institutional_flow": {"flow_label": "institutional_accumulation"},
            "technical_signal": "bullish",
            "cleaned_news_quality": {"quality_flags": []},
            "snapshot": {"current_price": 1865.0},
        }
    )

    from ai_stock_sentinel.config import STRATEGY_VERSION

    cache = MagicMock()
    cache.symbol = "2330.TW"
    cache.is_final = True
    cache.full_result = full
    cache.signal_confidence = 37
    cache.action_tag = "neutral"
    cache.recommended_action = None
    cache.final_verdict = "完整分析內容"
    cache.indicators = {}
    cache.analysis_is_final = True
    cache.strategy_version = STRATEGY_VERSION
    cache.record_date = api_module._today_taipei()

    captured_calibration: dict[str, object] = {}

    def fake_capture(db, **kwargs):
        captured_calibration["db"] = db
        captured_calibration.update(kwargs)

    monkeypatch.setattr(api_module, "get_analysis_cache", lambda db, symbol, analysis_type="general": cache)
    monkeypatch.setattr(api_module, "capture_general_analysis_calibration_sample", fake_capture)
    monkeypatch.setattr(api_module, "resolve_symbol_name", lambda symbol: "台積電" if symbol == "2330.TW" else None)

    fake_db = MagicMock()
    api.app.dependency_overrides[get_db] = lambda: fake_db

    graph = _make_graph({})  # should not be invoked
    client = _client_with_graph(graph)
    response = client.post("/analyze", json={"symbol": "2330.TW"})

    api.app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["analysis"] == ""
    assert body["analysis_detail"] is None
    assert body["fundamental_data"] == {"pe_ratio": 28.1}
    assert body["news_display_items"] == []
    assert body["cleaned_news"] is None
    assert body["sentiment_label"] is None
    assert body["snapshot"]["symbol"] == "2330.TW"
    assert body["symbol_name"] == "台積電"
    assert body["snapshot"]["name"] == "台積電"
    assert GENERAL_REPLAY_CACHE_KEY not in body
    assert captured_calibration["symbol"] == "2330.TW"
    assert captured_calibration["record_date"] == cache.record_date
    assert captured_calibration["replay_input"] == full[GENERAL_REPLAY_CACHE_KEY]
    captured_calibration["db"].commit.assert_called()


def test_final_cache_calibration_capture_retries_after_transient_failure(monkeypatch) -> None:
    import ai_stock_sentinel.analysis.router as api_module

    replay_input = {"schema_version": "general-analysis-replay-input-v1"}
    cache = MagicMock()
    cache.symbol = "2330.TW"
    cache.record_date = api_module._today_taipei()
    cache.strategy_version = "strategy-v1"
    cache.full_result = {
        "analysis": "完整分析內容",
        api_module.GENERAL_REPLAY_CACHE_KEY: replay_input,
    }
    fake_db = MagicMock()
    attempts = 0

    def transient_capture(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary database failure")

    monkeypatch.setattr(
        api_module,
        "capture_general_analysis_calibration_sample",
        transient_capture,
    )

    api_module._retry_general_analysis_calibration_capture_from_cache(fake_db, cache)
    api_module._retry_general_analysis_calibration_capture_from_cache(fake_db, cache)

    assert attempts == 2
    fake_db.rollback.assert_called_once()
    fake_db.commit.assert_called_once()


def test_cache_hit_replaces_symbol_placeholder_name(monkeypatch) -> None:
    """Old cache rows may store the symbol itself as the display name."""
    from unittest.mock import MagicMock
    import ai_stock_sentinel.analysis.router as api_module

    full = {
        "snapshot": {"symbol": "2330.TW", "name": "2330.TW", "current_price": 1865.0},
        "symbol_name": "2330.TW",
        "analysis": "完整分析內容",
        "news_display_items": [{"title": "新聞標題"}],
        "is_final": True,
        "intraday_disclaimer": None,
        "errors": [],
    }
    cache = MagicMock()
    cache.is_final = True
    cache.intraday_disclaimer = None
    cache.strategy_version = "strategy-v1"
    cache.final_verdict = "完整分析內容"
    cache.signal_confidence = None
    cache.action_tag = None

    monkeypatch.setattr(api_module, "resolve_symbol_name", lambda symbol: "台積電" if symbol == "2330.TW" else None)

    response = api_module._build_response_from_cache(cache, "2330.TW", full_result=full)

    assert response.symbol_name == "台積電"
    assert response.snapshot["name"] == "台積電"


def test_cache_hit_backfills_technical_profile_for_legacy_full_result() -> None:
    """Old cache rows may predate technical_profile but still have enough snapshot data."""
    from unittest.mock import MagicMock
    import ai_stock_sentinel.analysis.router as api_module

    closes = [100.0 + idx * 0.5 for idx in range(70)]
    full = {
        "snapshot": {
            "symbol": "2330.TW",
            "current_price": closes[-1],
            "recent_closes": closes,
            "recent_highs": [price + 1.0 for price in closes],
            "recent_lows": [price - 1.0 for price in closes],
            "recent_volumes": [1000 + idx * 10 for idx in range(70)],
            "fetched_at": "2026-06-23T06:30:00+00:00",
        },
        "analysis": "舊快取分析內容",
        "technical_indicators": {"ma5": 132.0},
        "technical_profile": None,
        "is_final": False,
        "intraday_disclaimer": None,
        "errors": [],
    }
    cache = MagicMock()
    cache.is_final = True
    cache.intraday_disclaimer = None
    cache.strategy_version = "strategy-v1"
    cache.final_verdict = "舊快取分析內容"
    cache.signal_confidence = None
    cache.action_tag = None

    response = api_module._build_response_from_cache(cache, "2330.TW", full_result=full)

    assert response.technical_indicators is not None
    assert response.technical_indicators.avg_volume_20 == pytest.approx(
        sum(full["snapshot"]["recent_volumes"][-20:]) / 20
    )
    assert response.technical_indicators.avg_volume_60 == pytest.approx(
        sum(full["snapshot"]["recent_volumes"][-60:]) / 60
    )
    assert response.technical_profile is not None
    assert response.technical_profile["version"] == "technical-layer-v5"
    assert response.technical_profile["data_quality"]["data_date"] == "2026-06-23"
    assert response.technical_profile["data_quality"]["is_final"] is True


def test_cache_hit_rebuilds_outdated_technical_profile() -> None:
    """Outdated cached profiles are replaced with the current canonical contract."""
    from unittest.mock import MagicMock
    import ai_stock_sentinel.analysis.router as api_module

    closes = [100.0 + idx * 0.5 for idx in range(70)]
    volumes = [1000 + idx * 10 for idx in range(70)]
    full = {
        "snapshot": {
            "symbol": "2330.TW",
            "current_price": closes[-1],
            "recent_closes": closes,
            "recent_highs": [price + 1.0 for price in closes],
            "recent_lows": [price - 1.0 for price in closes],
            "recent_volumes": volumes,
            "fetched_at": "2026-06-23T06:30:00+00:00",
        },
        "analysis": "舊快取分析內容",
        "technical_indicators": {
            "ma5": 132.0,
            "volatility_regime": "expansion",
            "technical_conflicts": ["cached composite judgment"],
        },
        "technical_profile": {
            "version": "technical-layer-v2",
            "primary_score_inputs": {
                "ma_alignment": "cached-ma-alignment",
                "rsi14": 999.0,
            },
            "score_summary": {
                "primary_score": 91,
                "secondary_score": 82,
                "risk_filter_score": -73,
            },
            "signal_conflicts": [
                {
                    "code": "cached_conflict",
                    "severity": "caution",
                    "message": "cached composite judgment",
                }
            ],
            "display_only": {},
            "data_quality": {
                "is_final": False,
                "missing_fields": ["avg_volume_20", "avg_volume_60", "legacy_field"],
            },
        },
        "is_final": False,
        "intraday_disclaimer": None,
        "errors": [],
    }
    cache = MagicMock()
    cache.is_final = True
    cache.intraday_disclaimer = None
    cache.strategy_version = "strategy-v1"
    cache.final_verdict = "舊快取分析內容"
    cache.signal_confidence = None
    cache.action_tag = None

    response = api_module._build_response_from_cache(cache, "2330.TW", full_result=full)

    assert response.technical_indicators is not None
    assert response.technical_profile is not None
    display_only = response.technical_profile["display_only"]
    assert display_only["avg_volume_20"] == pytest.approx(sum(volumes[-20:]) / 20)
    assert display_only["avg_volume_60"] == pytest.approx(sum(volumes[-60:]) / 60)
    assert response.technical_indicators.avg_volume_20 == display_only["avg_volume_20"]
    assert response.technical_indicators.avg_volume_60 == display_only["avg_volume_60"]
    assert "legacy_field" not in response.technical_profile["data_quality"]["missing_fields"]
    assert response.technical_profile["data_quality"]["is_final"] is True
    assert response.technical_profile["version"] == "technical-layer-v5"
    assert "ma_structure" in response.technical_profile["primary_score_inputs"]
    assert "temporal_evidence" in response.technical_profile
    assert "signal_conflicts" not in response.technical_profile
    assert "volatility_regime" not in response.technical_indicators.model_dump()
    assert "technical_conflicts" not in response.technical_indicators.model_dump()
    assert response.technical_profile["score_summary"]["technical_score"] <= 100


def test_cache_hit_strips_retired_technical_judgments_when_profile_cannot_rebuild() -> None:
    """Incomplete legacy snapshots must not leak retired composite judgments."""
    from unittest.mock import MagicMock
    import ai_stock_sentinel.analysis.router as api_module

    full = {
        "snapshot": {"symbol": "2330.TW", "current_price": 100.0},
        "analysis": "舊快取分析內容",
        "technical_indicators": {
            "ma5": 100.0,
            "volatility_regime": "expansion",
            "technical_conflicts": ["cached composite judgment"],
        },
        "technical_profile": {
            "version": "technical-layer-v2",
            "signal_conflicts": [{"message": "cached composite judgment"}],
            "temporal_evidence": {
                "ma20_slope": {"state": "rising", "impact": 0, "reason": "cached"},
                "volatility_regime": {"state": "expansion", "impact": 0, "reason": "cached"},
            },
        },
        "is_final": True,
        "errors": [],
    }
    cache = MagicMock()
    cache.is_final = True
    cache.intraday_disclaimer = None
    cache.strategy_version = "strategy-v1"
    cache.final_verdict = "舊快取分析內容"
    cache.signal_confidence = None
    cache.action_tag = None

    response = api_module._build_response_from_cache(cache, "2330.TW", full_result=full)

    assert response.technical_indicators is not None
    assert "volatility_regime" not in response.technical_indicators.model_dump()
    assert "technical_conflicts" not in response.technical_indicators.model_dump()
    assert response.technical_profile is not None
    assert "signal_conflicts" not in response.technical_profile
    assert "volatility_regime" not in response.technical_profile["temporal_evidence"]


def test_analyze_cache_is_called_with_full_result(monkeypatch) -> None:
    """POST /analyze should pass full_result to upsert_analysis_cache."""
    import ai_stock_sentinel.analysis.router as api_module
    from ai_stock_sentinel.db.session import get_db

    graph = _make_graph(
        {
            "snapshot": {"symbol": "2330.TW", "current_price": 100.0},
            "analysis": "分析結果",
            "signal_confidence": 55,
            "action_plan_tag": "neutral",
            "errors": [],
        }
    )

    captured = {}

    def fake_upsert(db, data):
        captured["data"] = data

    monkeypatch.setattr(api_module, "upsert_analysis_cache", fake_upsert)
    monkeypatch.setattr(api_module, "get_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "MARKET_CLOSE", api_module._time.min)
    monkeypatch.setattr(
        api_module,
        "capture_general_analysis_calibration_sample",
        lambda *a, **kw: None,
    )

    fake_db = MagicMock()
    api.app.dependency_overrides[get_db] = lambda: fake_db
    client = _client_with_graph(graph)
    client.post("/analyze", json={"symbol": "2330.TW"})
    api.app.dependency_overrides.pop(get_db, None)

    assert "full_result" in captured.get("data", {})
    full = captured["data"]["full_result"]
    assert full.get("analysis") == "分析結果"
    assert full.get("snapshot", {}).get("symbol") == "2330.TW"
    assert full[api_module.GENERAL_REPLAY_CACHE_KEY]["schema_version"] == (
        "general-analysis-replay-input-v1"
    )


def test_analyze_converges_risk_before_persisting_cache_and_calibration(monkeypatch):
    graph = _make_graph({
        "snapshot": {"symbol": "2330.TW", "name": "測試公司", "current_price": 100,
                     "recent_closes": list(range(81, 101))},
        "institutional_flow": {"flow_label": "institutional_accumulation"},
        "signal_confidence": 62, "strategy_type": "mid_term",
        "action_plan": {"conviction_level": "high"},
    })
    cache, capture = MagicMock(), MagicMock()
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(analysis_router, "upsert_analysis_cache", cache)
    monkeypatch.setattr(analysis_router, "capture_general_analysis_calibration_sample", capture)
    monkeypatch.setattr(analysis_router, "MARKET_CLOSE", analysis_router._time.min)
    monkeypatch.setattr(analysis_router, "_read_market_context", lambda db: {
        "market": {"index_breadth_divergence": True},
    })
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: {
        "freshness": "fresh", "anchors": {"swing_low_60d": {"available": True, "avwap": 96}},
    })

    def attach(response, *args, **kwargs):
        response.local_signals = {"fundamental": {"non_operating_earnings_reliance": True}}

    monkeypatch.setattr(analysis_router, "attach_local_signals", attach)
    body = _client_with_graph(graph).post("/analyze", json={"symbol": "2330.TW"}).json()
    graph.invoke.assert_called_once()
    data = cache.call_args.args[1]
    full = data["full_result"]
    replay = capture.call_args.kwargs["replay_input"]
    assert replay == full[analysis_router.GENERAL_REPLAY_CACHE_KEY]
    assert replay["red_flag_penalty"] == -20
    assert body["position_risk_plan"]["stop_loss_basis"] == "avwap"
    assert body["risk_state"] == "risk_elevated" and body["command_language_deprecated"]["suggested_position_size"] == "0%"
    assert data["indicators"]["conviction_level"] == "low"
    for result in (body, full, capture.call_args.kwargs["result"]):
        assert result["strategy_type"] == "defensive_wait"
        assert result["action_plan"]["conviction_level"] == "low"
        assert result["action_plan"]["max_position_pct"] == 0
        assert result["signal_confidence"] == result["confidence_score"] == data["signal_confidence"]
        assert result["red_flags"] == result["action_plan"]["red_flags"] == body["red_flags"]
    assert body["signal_confidence"] == 37 + {"bullish": 5, "bearish": -5, "sideways": 0}[replay["technical_signal"]]
    assert full.get("phase1_observation") is None


@pytest.mark.parametrize("initial_veto", [False, True])
@pytest.mark.parametrize("signals,code,points", [
    ({"fundamental": {"revenue_status": "available", "revenue_yoy_pct": -25}}, "revenue_severe_contraction", -12),
    ({"event_risk": {"is_disposal": True, "disposal_status": "active"}}, "disposal_stock", -15),
])
def test_same_day_cache_rechecks_veto_without_replacing_first_sample(monkeypatch, initial_veto, signals, code, points):
    from ai_stock_sentinel.config import STRATEGY_VERSION
    from ai_stock_sentinel.graph.nodes import preprocess_node, score_node, strategy_node

    closes = [93 + i / 10 + (0.5 if i % 2 else 0) for i in range(70)]
    state = {
        "snapshot": {"symbol": "2330.TW", "name": "測試公司", "current_price": closes[-1],
                     "recent_closes": closes},
        "institutional_flow": {"flow_label": "institutional_accumulation", "flow_strength": "strong"},
        "is_final": True,
    }
    state.update(preprocess_node(state))
    state.update(score_node(state))
    state.update(strategy_node(state))
    graph = _make_graph(state)
    client = _client_with_graph(graph)
    save, capture = MagicMock(), MagicMock()
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(analysis_router, "upsert_analysis_cache", save)
    monkeypatch.setattr(analysis_router, "capture_general_analysis_calibration_sample", capture)
    monkeypatch.setattr(analysis_router, "MARKET_CLOSE", analysis_router._time.min)
    monkeypatch.setattr(analysis_router, "_read_market_context", lambda db: None)
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: None)
    veto = initial_veto

    def attach(response, *args, **kwargs):
        if veto:
            response.local_signals = signals

    monkeypatch.setattr(analysis_router, "attach_local_signals", attach)
    first = client.post("/analyze", json={"symbol": "2330.TW"}).json()
    original = save.call_args.args[1]["full_result"]
    cached = MagicMock(symbol="2330.TW", strategy_version=STRATEGY_VERSION, analysis_is_final=True,
                       record_date=analysis_router._today_taipei(), signal_confidence=first["signal_confidence"],
                       action_tag=first["action_plan_tag"], recommended_action=None, final_verdict=None,
                       full_result=original)
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: cached)
    veto = not initial_veto
    second = client.post("/analyze", json={"symbol": "2330.TW"}).json()
    normal, blocked = (second, first) if initial_veto else (first, second)
    assert normal["red_flags"] == [] and normal["local_signals"] is None
    assert normal["strategy_type"] == state["strategy_type"] != "defensive_wait"
    assert normal["position_risk_plan"] == state["position_risk_plan"]
    assert normal["position_risk_plan"]["max_position_pct"] > 0
    assert blocked["local_signals"] == signals
    assert [(f["code"], f["severity"]) for f in blocked["red_flags"]] == [(code, "veto")]
    assert blocked["strategy_type"] == "defensive_wait" and blocked["risk_state"] == "risk_elevated"
    assert blocked["position_risk_plan"]["max_position_pct"] == blocked["action_plan"]["max_position_pct"] == 0
    assert blocked["command_language_deprecated"]["suggested_position_size"] == "0%"
    assert blocked["signal_confidence"] == normal["signal_confidence"] + points
    assert "_strategy_flow" not in first and "_strategy_flow" not in second
    assert capture.call_count == 2
    for call in capture.call_args_list:
        assert call.kwargs["result"]["signal_confidence"] == first["signal_confidence"]
        assert call.kwargs["replay_input"]["red_flag_penalty"] == (points if initial_veto else 0)
    graph.invoke.assert_called_once()
    save.assert_called_once()


def test_same_day_cached_veto_survives_local_sql_error_until_revenue_recovers(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from ai_stock_sentinel.analysis.application import local_signals
    from ai_stock_sentinel.config import STRATEGY_VERSION

    symbol = "2330.TW"
    closes = [93 + i / 10 + (0.5 if i % 2 else 0) for i in range(70)]
    graph = _make_graph({
        "snapshot": {"symbol": symbol, "name": "測試公司", "current_price": closes[-1], "recent_closes": closes},
        "institutional_flow": {"flow_label": "institutional_accumulation", "flow_strength": "strong"},
    })
    save, capture = MagicMock(), MagicMock()
    monkeypatch.setattr(analysis_router, "upsert_analysis_cache", save)
    monkeypatch.setattr(analysis_router, "capture_general_analysis_calibration_sample", capture)
    monkeypatch.setattr(analysis_router, "MARKET_CLOSE", analysis_router._time.min)
    for name in ("get_analysis_cache", "backfill_yesterday_indicators", "load_yesterday_context",
                 "fetch_and_store_raw_data", "_read_phase1_observation_for_analyze"):
        monkeypatch.setattr(analysis_router, name, MagicMock(return_value=None))
    monkeypatch.setattr(analysis_router, "_with_shared_and_chip_context", lambda response, *a, **kw: response)
    monkeypatch.setattr(analysis_router, "_read_market_context", lambda db: {"market": {"regime": "constructive"}})
    revenues = iter([-25, None, 12])

    def read_signals(db, **kwargs):
        yoy = next(revenues)
        if yoy is None:
            db.execute(text("SELECT * FROM missing_revenue_table"))
        return {symbol: {"fundamental": {"revenue_status": "available", "revenue_yoy_pct": yoy}}}

    monkeypatch.setattr(local_signals, "build_local_selection_signals", read_signals)
    request = analysis_router.AnalyzeRequest(symbol=symbol)
    with Session(create_engine("sqlite://")) as db:
        first = analysis_router.analyze(request, graph, db, _fake_user())
        original = save.call_args.args[1]["full_result"]
        cached = MagicMock(symbol=symbol, strategy_version=STRATEGY_VERSION, analysis_is_final=True,
                           record_date=analysis_router._today_taipei(), signal_confidence=first.signal_confidence,
                           action_tag=first.action_plan_tag, recommended_action=None, final_verdict=None,
                           full_result=original)
        monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: cached)
        failed = analysis_router.analyze(request, graph, db, _fake_user())
        recovered = analysis_router.analyze(request, graph, db, _fake_user())

    assert first.local_signals["fundamental"]["revenue_yoy_pct"] == -25
    assert [flag["code"] for flag in first.red_flags] == ["revenue_severe_contraction"]
    assert first.strategy_type == failed.strategy_type == "defensive_wait"
    assert first.position_risk_plan["max_position_pct"] == failed.action_plan["max_position_pct"] == 0
    assert failed.position_risk_plan == first.position_risk_plan
    assert failed.red_flags == first.red_flags and failed.signal_confidence == first.signal_confidence
    assert failed.local_signals is None and failed.market_context["regime"] == "constructive"
    assert sum("暫時無法更新" in item for item in failed.discipline_triggers) == 1
    assert recovered.local_signals["fundamental"]["revenue_yoy_pct"] == 12
    assert recovered.red_flags == [] and recovered.strategy_type != "defensive_wait"
    assert recovered.position_risk_plan["max_position_pct"] > 0
    assert not any("暫時無法更新" in item for item in recovered.discipline_triggers)
    assert all(call.kwargs["replay_input"]["red_flag_penalty"] == -12 for call in capture.call_args_list)
    graph.invoke.assert_called_once()
    save.assert_called_once()


def test_intraday_cache_refreshes_market_and_support_but_preserves_empty_or_unchanged_cache(monkeypatch):
    from ai_stock_sentinel.analysis.application import analysis_cache
    from ai_stock_sentinel.config import STRATEGY_VERSION

    full = {
        "snapshot": {"symbol": "2330.TW", "name": "測試公司", "current_price": 100},
        "signal_confidence": 71, "analysis": "舊快取", "news_display_items": [{"title": "舊新聞"}],
        "institutional_flow_label": "institutional_accumulation",
    }
    cache = MagicMock(symbol="2330.TW", strategy_version=STRATEGY_VERSION, analysis_is_final=False,
                      signal_confidence=71, action_tag="neutral", recommended_action=None, final_verdict=None,
                      full_result=full)
    current = {}
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: cache)
    monkeypatch.setattr(analysis_router, "_read_market_context", lambda db: current.get("market_data"))
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: current.get("phase"))
    monkeypatch.setattr(analysis_cache, "MARKET_CLOSE", analysis_router._time.max)
    graph = _make_graph({})
    client = _client_with_graph(graph)
    payload = {"symbol": "2330.TW"}
    current["market_data"] = {"market": {"regime": "risk_off"}}
    assert client.post("/analyze", json=payload).json()["signal_confidence"] == 71
    full["snapshot"]["recent_closes"] = [95.0] * 19 + [100.0]
    current.clear()
    assert client.post("/analyze", json=payload).json()["signal_confidence"] == 71
    current["phase"] = {"freshness": "fresh", "anchors": {"swing_low_60d": {"available": True, "avwap": 97}}}
    hit = client.post("/analyze", json=payload).json()
    assert hit["position_risk_plan"]["stop_loss_price"] == 97
    assert hit["position_risk_plan"]["stop_loss_basis"] == "avwap"
    assert hit["is_final"] is False and hit["intraday_disclaimer"]
    assert hit["analysis"] == "" and not hit["news_display_items"]
    current.clear()
    current["market_data"] = {"market": {"regime": "risk_off"}}
    market = client.post("/analyze", json=payload).json()
    assert market["signal_confidence"] == hit["signal_confidence"] - 5
    assert [flag["code"] for flag in market["red_flags"]] == ["market_breadth_or_risk_off"]
    assert market["position_risk_plan"]["stop_loss_basis"] == "ma20_buffer"
    cache.full_result = market
    monkeypatch.setattr(analysis_router, "_read_market_context", MagicMock(side_effect=RuntimeError("timeout")))
    failed = client.post("/analyze", json=payload).json()
    assert failed["market_context"] is None
    assert failed["position_risk_plan"] == market["position_risk_plan"]
    assert failed["signal_confidence"] == market["signal_confidence"]
    assert any("暫時無法更新" in item for item in failed["discipline_triggers"])
    cache.full_result = {**market, "snapshot": {"symbol": "2330.TW", "name": "測試公司", "current_price": 100}}
    partial = client.post("/analyze", json=payload).json()
    assert partial["position_risk_plan"] == market["position_risk_plan"]
    assert any("暫時無法更新" in item for item in partial["discipline_triggers"])
    cache.full_result = market

    def attach_veto(response, *args, **kwargs):
        response.local_signals = {"fundamental": {"is_loss_making": True}}

    monkeypatch.setattr(analysis_router, "attach_local_signals", attach_veto)
    blocked = client.post("/analyze", json=payload).json()
    assert {flag["code"] for flag in blocked["red_flags"]} == {"market_breadth_or_risk_off", "loss_making"}
    assert blocked["signal_confidence"] == market["signal_confidence"] - 15
    assert blocked["strategy_type"] == "defensive_wait"
    assert blocked["position_risk_plan"]["intraday_estimated_max_position_pct"] == 0

    def attach_disposal(response, *args, **kwargs):
        response.local_signals = {"event_risk": {"is_disposal": True}}

    monkeypatch.setattr(analysis_router, "attach_local_signals", attach_disposal)
    disposal = client.post("/analyze", json=payload).json()
    assert {flag["code"] for flag in disposal["red_flags"]} == {"market_breadth_or_risk_off", "disposal_stock"}
    assert disposal["signal_confidence"] == market["signal_confidence"] - 15
    assert disposal["strategy_type"] == "defensive_wait"
    assert disposal["position_risk_plan"]["intraday_estimated_max_position_pct"] == 0
    cache.full_result = {**full, "snapshot": {"symbol": "2330.TW", "name": "測試公司", "current_price": 100}}
    partial_disposal = client.post("/analyze", json=payload).json()
    assert partial_disposal["signal_confidence"] == 71 - 15
    assert partial_disposal["strategy_type"] == "defensive_wait"
    assert partial_disposal["position_risk_plan"]["intraday_estimated_max_position_pct"] == 0
    graph.invoke.assert_not_called()


def test_new_disposal_replaces_cached_attention_without_repeating_forecast_during_market_outage():
    from ai_stock_sentinel.analysis.application.analyze_stock import finalize_analysis
    from ai_stock_sentinel.analysis.schemas import AnalyzeResponse
    from ai_stock_sentinel.graph.nodes import preprocess_node, score_node, strategy_node

    old_risk = {"is_attention": True, "upcoming_ex_dividend": True, "days_to_ex_dividend": 0}
    cached = {
        "snapshot": {"symbol": "2330.TW", "recent_closes": [95.0] * 19 + [100.0]},
        "market_context": {"regime": "risk_off"}, "local_signals": {"event_risk": old_risk}, "is_final": True,
    }
    cached.update(preprocess_node(cached))
    cached.update(score_node(cached))
    cached.update(strategy_node(cached))
    assert cached["red_flag_penalty"] == -14
    contexts = AnalyzeResponse(local_signals={"event_risk": {**old_risk, "is_disposal": True}})
    result = finalize_analysis(cached, contexts, is_final=True, from_cache=True, failed_reads={"market_context"})
    assert result["red_flag_penalty"] == -24
    assert result["signal_confidence"] == cached["signal_confidence"] - 10
    assert sorted(f["code"] for f in result["red_flags"]) == [
        "disposal_stock", "market_breadth_or_risk_off", "upcoming_ex_dividend_10d",
    ]
    assert result["position_risk_plan"]["max_position_pct"] == 0
    failed = finalize_analysis(result, AnalyzeResponse(), is_final=True, from_cache=True,
                               failed_reads={"local_signals"})
    assert failed["position_risk_plan"] == result["position_risk_plan"]


def test_real_graph_replaces_wide_stop_penalty_with_fresh_anchor_and_survives_cache(monkeypatch):
    from ai_stock_sentinel.graph.builder import build_graph
    from ai_stock_sentinel.config import STRATEGY_VERSION

    crawler = MagicMock()
    stock = StockSnapshot(**{**asdict(_SNAPSHOT), "name": "測試公司", "recent_closes": [70.0] * 20 + [100.0]})
    crawler.fetch_basic_snapshot.return_value = stock
    graph = build_graph(
        crawler=crawler, institutional_fetcher=lambda _: {"flow_label": "institutional_accumulation"},
        fundamental_fetcher=lambda *_: {"pe_band": "expensive"},
    )
    cache, capture = MagicMock(), MagicMock()
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(analysis_router, "upsert_analysis_cache", cache)
    monkeypatch.setattr(analysis_router, "capture_general_analysis_calibration_sample", capture)
    monkeypatch.setattr(analysis_router, "MARKET_CLOSE", analysis_router._time.min)
    monkeypatch.setattr(analysis_router, "_read_market_context", lambda db: None)
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: {
        "freshness": "fresh", "anchors": {"high_volume_60d": {"available": True, "avwap": 93.5}},
    })
    client = _client_with_graph(graph)
    body = client.post("/analyze", json={"symbol": stock.symbol}).json()
    assert body["position_risk_plan"]["stop_loss_price"] == 93.5
    assert [item["code"] for item in body["red_flags"]] == ["expensive_valuation_overheated"]
    persisted = cache.call_args.args[1]
    cached = MagicMock(symbol=stock.symbol, strategy_version=STRATEGY_VERSION, analysis_is_final=True,
                       record_date=analysis_router._today_taipei(), signal_confidence=body["signal_confidence"],
                       action_tag=body["action_plan_tag"], recommended_action=None, final_verdict=None,
                       full_result=persisted["full_result"])
    monkeypatch.setattr(analysis_router, "get_analysis_cache", lambda *a, **kw: cached)
    hit = client.post("/analyze", json={"symbol": stock.symbol}).json()
    assert capture.call_count == 2
    assert all(call.kwargs["replay_input"]["red_flag_penalty"] == -5 for call in capture.call_args_list)
    for field in ("confidence_score", "signal_confidence", "red_flags", "position_risk_plan", "action_plan"):
        assert hit[field] == body[field]
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: {
        "freshness": "missing", "missing_reason": "phase1_snapshot_read_failed",
    })
    failed = client.post("/analyze", json={"symbol": stock.symbol}).json()
    assert failed["position_risk_plan"] == body["position_risk_plan"]
    assert any("暫時無法更新" in item for item in failed["discipline_triggers"])
    monkeypatch.setattr(analysis_router, "_read_phase1_observation_for_analyze", lambda *a, **kw: None)
    expired = client.post("/analyze", json={"symbol": stock.symbol}).json()
    assert expired["position_risk_plan"]["stop_loss_basis"] == "max_stop_cap"
    assert expired["signal_confidence"] == body["signal_confidence"] - 3
    assert capture.call_args.kwargs["replay_input"]["red_flag_penalty"] == -5
    crawler.fetch_basic_snapshot.assert_called_once()


def test_analyze_general_endpoint_reads_only_general_cache(monkeypatch) -> None:
    """POST /analyze must not accidentally read the position-analysis cache."""
    import ai_stock_sentinel.analysis.router as api_module

    calls: list[tuple[str, str]] = []

    def fake_get_analysis_cache(db: object, symbol: str, analysis_type: str = "general") -> None:
        calls.append((symbol, analysis_type))
        return None

    monkeypatch.setattr(api_module, "get_analysis_cache", fake_get_analysis_cache)
    monkeypatch.setattr(api_module, "backfill_yesterday_indicators", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "load_yesterday_context", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "upsert_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "fetch_and_store_raw_data", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "_read_shared_context_for_symbol", lambda *a, **kw: None)

    graph = _make_graph(
        {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "一般分析結果",
            "errors": [],
        }
    )
    client = _client_with_graph(graph)
    response = client.post("/analyze", json={"symbol": "2330.TW"})

    assert response.status_code == 200
    assert calls == [("2330.TW", "general")]
    assert "skip_ai" not in graph.invoke.call_args.args[0]


def test_analyze_non_persistent_uses_recent_raw_cache_without_symbol_check_or_rewrite(monkeypatch) -> None:
    """Non-persistent lookup reuses recent raw data and avoids analysis-cache writes."""
    import ai_stock_sentinel.analysis.router as api_module

    cached_snapshot = asdict(_SNAPSHOT) | {"name": "台積電"}
    cached_institutional = {"flow_state": "foreign_buying"}
    cached_fundamental = {"pe_ratio": 28.1}
    raw_cache = MagicMock()
    raw_cache.technical = cached_snapshot
    raw_cache.institutional = cached_institutional
    raw_cache.fundamental = cached_fundamental
    raw_cache.fetched_at = "2026-06-18T09:01:00+08:00"

    monkeypatch.setattr(api_module, "get_analysis_cache", lambda *a, **kw: pytest.fail("non-persistent lookup must bypass L1 analysis cache"))
    monkeypatch.setattr(api_module, "get_recent_raw_data", lambda db, symbol, max_age_seconds=600: raw_cache)
    monkeypatch.setattr(api_module, "_check_symbol_exists", lambda symbol: pytest.fail("raw cache hit must not validate symbol externally"))
    monkeypatch.setattr(api_module, "fetch_and_store_raw_data", lambda *a, **kw: pytest.fail("raw cache hit must not rewrite raw data"))
    monkeypatch.setattr(api_module, "upsert_analysis_cache", lambda *a, **kw: pytest.fail("non-persistent lookup must not write analysis cache"))
    monkeypatch.setattr(api_module, "backfill_yesterday_indicators", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "load_yesterday_context", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "_read_shared_context_for_symbol", lambda *a, **kw: None)
    monkeypatch.setattr(
        api_module,
        "fetch_taiwan_price_limits_with_deadline",
        lambda symbol: TaiwanPriceLimitSnapshot(
            status="limit_up",
            current_price=110.0,
            limit_up_price=110.0,
            limit_down_price=90.0,
        ),
    )

    graph = _make_graph(
        {
            "snapshot": cached_snapshot,
            "institutional_flow": cached_institutional,
            "fundamental_data": cached_fundamental,
            "analysis": "快查結果",
            "errors": [],
        }
    )
    client = _client_with_graph(graph)
    response = client.post("/analyze", json={"symbol": "2330.TW", "persist_result": False})

    assert response.status_code == 200
    graph_input = graph.invoke.call_args.args[0]
    assert "skip_ai" not in graph_input
    assert graph_input["snapshot"] == cached_snapshot
    assert graph_input["institutional_flow"] == cached_institutional
    assert graph_input["fundamental_data"] == cached_fundamental
    assert "price_limit_status" not in graph_input["snapshot"]
    assert response.json()["snapshot"]["name"] == "台積電"
    assert response.json()["snapshot"]["current_price"] == cached_snapshot["current_price"]
    assert response.json()["snapshot"]["market_current_price"] == 110.0
    assert response.json()["snapshot"]["market_current_price_source"] == "twse_mis"
    assert response.json()["snapshot"]["price_limit_quote_price"] == 110.0
    assert response.json()["snapshot"]["price_limit_status"] == "limit_up"
    assert response.json()["snapshot"]["limit_up_price"] == 110.0
    assert response.json()["snapshot"]["limit_down_price"] == 90.0
    assert response.json()["fundamental_data"] == cached_fundamental


# ---------------------------------------------------------------------------
# Backfill yesterday indicators
# ---------------------------------------------------------------------------

def test_analyze_calls_backfill_yesterday_indicators(monkeypatch) -> None:
    """POST /analyze 應在 graph.invoke 之前呼叫 backfill_yesterday_indicators。"""
    import ai_stock_sentinel.analysis.router as api_module
    from dataclasses import asdict

    called = {}

    def fake_backfill(db, symbol):
        called["symbol"] = symbol

    monkeypatch.setattr(api_module, "backfill_yesterday_indicators", fake_backfill)
    monkeypatch.setattr(api_module, "upsert_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "get_analysis_cache", lambda *a, **kw: None)

    graph = _make_graph({
        "snapshot": asdict(_SNAPSHOT),
        "analysis": "分析結果",
        "errors": [],
    })
    client = _client_with_graph(graph)
    client.post("/analyze", json={"symbol": "2330.TW"})

    assert called.get("symbol") == "2330.TW"


def test_analyze_injects_prev_context(monkeypatch) -> None:
    """POST /analyze 應在 graph.invoke 前讀取昨日上下文並注入 prev_context。"""
    import ai_stock_sentinel.analysis.router as api_module
    from dataclasses import asdict

    prev_ctx = {
        "prev_action_tag": "Trim",
        "prev_confidence": 74.0,
        "prev_rsi": 73.8,
        "prev_ma_alignment": "bullish",
    }
    captured_state = {}

    original_invoke = None

    def fake_backfill(db, symbol):
        pass

    def fake_load_yesterday_context(symbol, db):
        return prev_ctx

    monkeypatch.setattr(api_module, "backfill_yesterday_indicators", fake_backfill)
    monkeypatch.setattr(api_module, "load_yesterday_context", fake_load_yesterday_context)
    monkeypatch.setattr(api_module, "upsert_analysis_cache", lambda *a, **kw: None)
    monkeypatch.setattr(api_module, "get_analysis_cache", lambda *a, **kw: None)

    graph = MagicMock()
    graph.invoke.side_effect = lambda state: (
        captured_state.update(state) or {
            "snapshot": asdict(_SNAPSHOT),
            "analysis": "分析結果",
            "errors": [],
        }
    )
    client = _client_with_graph(graph)
    client.post("/analyze", json={"symbol": "2330.TW"})

    assert captured_state.get("prev_context") == prev_ctx
