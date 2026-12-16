from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from test_daily_radar_local_selection_signals import LOCAL_SELECTION_MODELS

from ai_stock_sentinel.data_sources.fundamental.interface import FundamentalData

from ai_stock_sentinel import api
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.daily_radar import dependencies, pipeline_support, run_router
from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.daily_radar.background_context import BackgroundContextPayload
from ai_stock_sentinel.daily_radar.institutional_archive_universe import (
    ArchivedInstitutionalUniverseProvider,
)
from ai_stock_sentinel.daily_radar.institutional_flow import (
    InstitutionalFlowRow,
    InstitutionalReport,
)
from ai_stock_sentinel.daily_radar.institutional_flow_provider import (
    OfficialInstitutionalReportError,
)
from ai_stock_sentinel.daily_radar.institutional_flow_repository import (
    archive_institutional_report,
)
from ai_stock_sentinel.daily_radar.institutional_universe_provider import (
    TwseRwdInstitutionalUniverseProvider,
)
from ai_stock_sentinel.daily_radar.market_session import MarketSessionProviderError, MarketSessionResult
from ai_stock_sentinel.daily_radar.name_backfill import get_daily_radar_symbol_name_resolver
from ai_stock_sentinel.daily_radar.repository import upsert_shared_background_context
from ai_stock_sentinel.daily_radar.universe import (
    DailyRadarUniverseEntry,
    DailyRadarUniverseProvider,
    InstitutionalLeaderRow,
)
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate,
    DailyRadarPreparedRun,
    DailyRadarRun,
    Phase1AvwapSnapshot,
    SharedBackgroundContext,
    StockAnalysisCache,
    StockRawData,
    TaiwanDailyBar,
    TaiwanInstitutionalFlow,
    TaiwanInstitutionalReportSnapshot,
    User,
    UserPortfolio,
    UserWatchlist,
)
from ai_stock_sentinel.db.session import Base, get_db
from ai_stock_sentinel.phase1_avwap.calculator import DailyPriceBar
from ai_stock_sentinel.phase1_avwap.provider import ArchiveFirstDailyPriceProvider


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


def _client() -> TestClient:
    app = FastAPI()

    @app.post("/test/internal/daily-radar")
    def protected_route(_: None = Depends(require_daily_radar_internal_auth)) -> dict[str, str]:
        return {"status": "ok"}

    return TestClient(app)


def test_daily_radar_internal_auth_fails_closed_without_configured_token(
    monkeypatch,
) -> None:
    monkeypatch.delenv("DAILY_RADAR_INTERNAL_TOKEN", raising=False)

    response = _client().post(
        "/test/internal/daily-radar",
        headers={"X-Internal-Token": "test-token"},
    )

    assert response.status_code == 503


def test_daily_radar_internal_auth_rejects_missing_token(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = _client().post("/test/internal/daily-radar")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_daily_radar_internal_auth_rejects_wrong_token(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = _client().post(
        "/test/internal/daily-radar",
        headers={"Authorization": "Bearer wrong-token"},
    )

    assert response.status_code == 403


def test_daily_radar_internal_auth_accepts_bearer_token(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = _client().post(
        "/test/internal/daily-radar",
        headers={"Authorization": "Bearer test-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_daily_radar_internal_auth_accepts_x_internal_token(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = _client().post(
        "/test/internal/daily-radar",
        headers={"X-Internal-Token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_symbol_metadata_resolver_reads_official_industry_classification() -> None:
    from ai_stock_sentinel.data_sources.symbol_metadata import SymbolMetadataResolver

    def fake_get(url: str, **_kwargs):
        if url.endswith("/exchangeReport/STOCK_DAY_ALL"):
            return [{"Code": "2330", "Name": "台積電"}]
        if url.endswith("/opendata/t187ap03_L"):
            return [{"公司代號": "2330", "公司簡稱": "台積電", "產業別": "24"}]
        if url.endswith("/tpex_mainboard_daily_close_quotes"):
            return [{"SecuritiesCompanyCode": "6488", "SecuritiesCompanyName": "環球晶"}]
        if url.endswith("/mopsfin_t187ap03_O"):
            return [
                {
                    "SecuritiesCompanyCode": "6488",
                    "CompanyAbbreviation": "環球晶",
                    "SecuritiesIndustryCode": "24",
                }
            ]
        raise AssertionError(f"unexpected URL: {url}")

    resolver = SymbolMetadataResolver(request_get=fake_get)

    assert resolver.resolve_industry("2330.TW") == "半導體業"
    assert resolver.resolve_industry("6488.TWO") == "半導體業"


def test_fetch_fundamental_data_adds_official_industry_to_serialized_contract(
    monkeypatch,
) -> None:
    from ai_stock_sentinel.data_sources.fundamental import tools as fundamental_tools

    provider = SimpleNamespace(
        fetch=lambda _symbol, _current_price: FundamentalData(
            symbol="2330.TW",
            ttm_eps=40,
        )
    )
    monkeypatch.setattr(
        fundamental_tools,
        "FinMindFundamentalProvider",
        lambda: provider,
    )
    monkeypatch.setattr(
        fundamental_tools,
        "resolve_symbol_industry",
        lambda _symbol: "半導體業",
    )

    result = fundamental_tools.fetch_fundamental_data("2330.TW", 1000)

    assert result["industry"] == "半導體業"


def test_daily_radar_industry_failure_log_does_not_expose_symbol(caplog) -> None:
    def raise_provider_error(_symbol: str) -> str | None:
        raise RuntimeError("provider unavailable")

    assert pipeline_support._safe_resolve_industry(
        "2330.TW",
        resolver=raise_provider_error,
    ) is None
    assert "2330" not in caplog.text


class FakeUniverseProvider:
    name = "twse_rwd"

    def __init__(
        self,
        *,
        same_day: list[InstitutionalLeaderRow] | None = None,
        recent: list[InstitutionalLeaderRow] | None = None,
    ) -> None:
        self.same_day = same_day if same_day is not None else [InstitutionalLeaderRow("2330.TW", 1, 91.0)]
        self.recent = recent if recent is not None else []
        self.calls: list[dict[str, Any]] = []

    def same_day_institutional_leaders(self, *, run_date: date, market: str, limit: int) -> list[InstitutionalLeaderRow]:
        self.calls.append({"track": "same_day", "run_date": run_date, "market": market, "limit": limit})
        return self.same_day[:limit]

    def recent_accumulation_leaders(self, *, run_date: date, market: str, limit: int) -> list[InstitutionalLeaderRow]:
        self.calls.append({"track": "recent", "run_date": run_date, "market": market, "limit": limit})
        return self.recent[:limit]


class FakeBatchTechnicalFetcher:
    def __init__(self, payloads: dict[str, dict[str, Any]] | None = None) -> None:
        self.payloads = payloads or {}
        self.calls: list[tuple[list[str], date]] = []

    def fetch(self, symbols: list[str], *, run_date: date) -> dict[str, dict[str, Any]]:
        self.calls.append((list(symbols), run_date))
        return {symbol: self.payloads.get(symbol) or _technical_payload(symbol, run_date) for symbol in symbols}


class FakePhase1AvwapDailyPriceProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, date]] = []

    def fetch_history(self, symbol: str, *, start_date: date, end_date: date) -> list[DailyPriceBar]:
        self.calls.append((symbol, start_date, end_date))
        return [
            DailyPriceBar(date(2026, 5, 27), 900, 910, 890, 905, 1000, 905000),
            DailyPriceBar(date(2026, 5, 28), 906, 920, 900, 918, 1000, 918000),
            DailyPriceBar(end_date, 920, 930, 910, 925, 1000, 925000),
        ]


class RaisingPhase1AvwapDailyPriceProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, date]] = []

    def fetch_history(self, symbol: str, *, start_date: date, end_date: date) -> list[DailyPriceBar]:
        self.calls.append((symbol, start_date, end_date))
        raise RuntimeError("simulated AVWAP outage")


class MissingPhase1AvwapDailyPriceProvider:
    source_provider = "test"
    source_dataset = "test_daily_price"

    def __init__(self) -> None:
        self.calls: list[tuple[str, date, date]] = []

    def fetch_history(self, symbol: str, *, start_date: date, end_date: date) -> list[DailyPriceBar]:
        self.calls.append((symbol, start_date, end_date))
        return [DailyPriceBar(date(2026, 5, 30), 900, 910, 890, 905, 1000, 905000)]


class FakeMarketIndexContextProvider:
    def __init__(self, context: dict[str, Any] | None = None) -> None:
        self.context = context or _market_context()
        self.calls: list[dict[str, Any]] = []

    def build(self, *, run_date: date, market: str) -> dict[str, Any]:
        self.calls.append({"run_date": run_date, "market": market})
        return dict(self.context)


class RaisingUniverseProvider(FakeUniverseProvider):
    def __init__(self, message: str = "simulated FinMind outage") -> None:
        super().__init__()
        self.message = message

    def same_day_institutional_leaders(self, *, run_date: date, market: str, limit: int) -> list[InstitutionalLeaderRow]:
        raise RuntimeError(self.message)


class RaisingBatchTechnicalFetcher(FakeBatchTechnicalFetcher):
    def fetch(self, symbols: list[str], *, run_date: date) -> dict[str, dict[str, Any]]:
        self.calls.append((list(symbols), run_date))
        raise RuntimeError("simulated yfinance outage")


class EmptyBatchTechnicalFetcher(FakeBatchTechnicalFetcher):
    def fetch(self, symbols: list[str], *, run_date: date) -> dict[str, dict[str, Any]]:
        self.calls.append((list(symbols), run_date))
        return {}


class FakeBackgroundChipContextProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def fetch(
        self,
        *,
        symbols: list[str],
        context_types: list[str],
        run_date: date,
        market: str,
    ) -> list[BackgroundContextPayload]:
        self.calls.append(
            {
                "symbols": list(symbols),
                "context_types": list(context_types),
                "run_date": run_date,
                "market": market,
            }
        )
        return [
            BackgroundContextPayload(
                symbol=symbol,
                context_type=context_type,
                applicable_consumers=("daily_radar",),
                source={"domain": "background_context", "provider": "fixture_provider"},
                as_of_date=run_date,
                freshness="fresh",
                payload={"label": f"{context_type}_fixture"},
                missing_reason=None,
                replay_key=f"background_context:{symbol}:{context_type}:{run_date.isoformat()}",
            )
            for symbol in symbols
            for context_type in context_types
        ]


class BaselineZeroBackgroundChipContextProvider(FakeBackgroundChipContextProvider):
    def fetch(
        self,
        *,
        symbols: list[str],
        context_types: list[str],
        run_date: date,
        market: str,
    ) -> list[BackgroundContextPayload]:
        self.calls.append(
            {
                "symbols": list(symbols),
                "context_types": list(context_types),
                "run_date": run_date,
                "market": market,
            }
        )
        payloads: list[BackgroundContextPayload] = []
        for symbol in symbols:
            for context_type in context_types:
                payload = {"label": f"{context_type}_fixture"}
                if context_type == "full_margin":
                    payload = {
                        "latest_margin_balance": 1_200,
                        "latest_short_balance": 0,
                        "margin_balance_delta": 1_200,
                        "margin_balance_delta_pct": None,
                        "margin_balance_delta_pct_unavailable_reason": "baseline_zero",
                        "short_balance_delta": 0,
                        "short_balance_delta_pct": None,
                    }
                payloads.append(
                    BackgroundContextPayload(
                        symbol=symbol,
                        context_type=context_type,
                        applicable_consumers=("daily_radar",),
                        source={"domain": "background_context", "provider": "fixture_provider"},
                        as_of_date=run_date,
                        freshness="fresh",
                        payload=payload,
                        missing_reason=None,
                        replay_key=(
                            f"background_context:{symbol}:{context_type}:{run_date.isoformat()}"
                        ),
                    )
                )
        return payloads


class FakeInstitutionalFlowProvider:
    def __init__(
        self,
        *,
        fail_market: str | None = None,
        unexpected_market: str | None = None,
    ) -> None:
        self.fail_market = fail_market
        self.unexpected_market = unexpected_market
        self.calls: list[tuple[str, date]] = []

    def fetch_market(self, *, market: str, trade_date: date) -> InstitutionalReport:
        self.calls.append((market, trade_date))
        if market == self.fail_market:
            raise OfficialInstitutionalReportError("fixture_failed", market=market)
        if market == self.unexpected_market:
            raise RuntimeError("unexpected fixture failure")
        symbol = "2330.TW" if market == "TW" else "6488.TWO"
        return InstitutionalReport(
            market=market,
            trade_date=trade_date,
            source_provider="fixture",
            source_dataset=f"fixture_{market}",
            rows=(
                InstitutionalFlowRow(
                    symbol=symbol,
                    market=market,
                    name="fixture",
                    trade_date=trade_date,
                    foreign_net_shares=1000,
                    investment_trust_net_shares=200,
                    dealer_net_shares=100,
                    total_net_shares=1300,
                ),
            ),
        )


class RaisingBackgroundChipContextProvider:
    def fetch(
        self,
        *,
        symbols: list[str],
        context_types: list[str],
        run_date: date,
        market: str,
    ) -> list[BackgroundContextPayload]:
        raise RuntimeError("simulated chip context outage")


class FakeMarketSessionProvider:
    def __init__(self, status: Literal["open", "closed"] = "open") -> None:
        self.status = status
        self.calls: list[tuple[date, str]] = []

    def resolve(self, *, run_date: date, market: str) -> MarketSessionResult:
        self.calls.append((run_date, market))
        return MarketSessionResult(
            status=self.status,
            run_date=run_date,
            market=market,
            provider="twse",
            dataset="MI_INDEX",
        )


class RaisingMarketSessionProvider(FakeMarketSessionProvider):
    def resolve(self, *, run_date: date, market: str) -> MarketSessionResult:
        raise MarketSessionProviderError("twse_market_session_request_failed")


def _clear_daily_radar_api_overrides() -> None:
    for dependency in (
        get_db,
        dependencies.get_daily_radar_universe_provider,
        dependencies.get_daily_radar_technical_fetcher,
        dependencies.get_daily_radar_market_context_provider,
        dependencies.get_daily_radar_market_session_provider,
        dependencies.get_daily_radar_background_chip_context_provider,
        dependencies.get_taiwan_institutional_report_provider,
        dependencies.get_phase1_avwap_daily_price_provider,
        get_daily_radar_symbol_name_resolver,
    ):
        api.app.dependency_overrides.pop(dependency, None)


def _api_client(
    monkeypatch,
    db_session: Session,
    run: SimpleNamespace | None = None,
    *,
    universe_provider: DailyRadarUniverseProvider | None = None,
    technical_fetcher: FakeBatchTechnicalFetcher | None = None,
    market_context_provider: FakeMarketIndexContextProvider | None = None,
    market_session_provider: FakeMarketSessionProvider | RaisingMarketSessionProvider | None = None,
    background_context_provider: FakeBackgroundChipContextProvider | RaisingBackgroundChipContextProvider | None = None,
    institutional_flow_provider: FakeInstitutionalFlowProvider | None = None,
    phase1_avwap_provider: (
        FakePhase1AvwapDailyPriceProvider
        | ArchiveFirstDailyPriceProvider
        | RaisingPhase1AvwapDailyPriceProvider
        | MissingPhase1AvwapDailyPriceProvider
        | None
    ) = None,
    raise_server_exceptions: bool = True,
    run_error: Exception | None = None,
) -> TestClient:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    captured: dict[str, Any] = {}
    provider = universe_provider or FakeUniverseProvider()
    fetcher = technical_fetcher or FakeBatchTechnicalFetcher()
    context_provider = market_context_provider or FakeMarketIndexContextProvider()
    session_provider = market_session_provider or FakeMarketSessionProvider()
    chip_context_provider = background_context_provider or FakeBackgroundChipContextProvider()
    institutional_archive_provider = institutional_flow_provider or FakeInstitutionalFlowProvider()
    phase1_provider = phase1_avwap_provider or FakePhase1AvwapDailyPriceProvider()

    def fake_run_daily_radar(run_date: date, market: str, **kwargs: Any) -> SimpleNamespace:
        captured["run_date"] = run_date
        captured["market"] = market
        captured.update(kwargs)
        if run_error is not None:
            raise run_error
        return run or _daily_radar_run(run_date=run_date, market=market)

    monkeypatch.setattr(run_router, "run_daily_radar", fake_run_daily_radar)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: date(2026, 6, 1))
    monkeypatch.setattr(
        pipeline_support,
        "resolve_symbol_industry",
        lambda symbol: "半導體業" if symbol in {"2330.TW", "2454.TW"} else None,
    )
    api.app.dependency_overrides[get_db] = lambda: db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_universe_provider] = lambda: provider
    api.app.dependency_overrides[dependencies.get_daily_radar_technical_fetcher] = lambda: fetcher
    api.app.dependency_overrides[dependencies.get_daily_radar_market_context_provider] = lambda: context_provider
    api.app.dependency_overrides[dependencies.get_daily_radar_market_session_provider] = lambda: session_provider
    api.app.dependency_overrides[
        dependencies.get_daily_radar_background_chip_context_provider
    ] = lambda: chip_context_provider
    api.app.dependency_overrides[
        dependencies.get_taiwan_institutional_report_provider
    ] = lambda: institutional_archive_provider
    api.app.dependency_overrides[dependencies.get_phase1_avwap_daily_price_provider] = lambda: phase1_provider
    client = TestClient(api.app, raise_server_exceptions=raise_server_exceptions)
    client.captured_daily_radar_call = captured  # type: ignore[attr-defined]
    client.fake_universe_provider = provider  # type: ignore[attr-defined]
    client.fake_technical_fetcher = fetcher  # type: ignore[attr-defined]
    client.fake_market_context_provider = context_provider  # type: ignore[attr-defined]
    client.fake_market_session_provider = session_provider  # type: ignore[attr-defined]
    client.fake_background_context_provider = chip_context_provider  # type: ignore[attr-defined]
    client.fake_institutional_flow_provider = institutional_archive_provider  # type: ignore[attr-defined]
    client.fake_phase1_avwap_provider = phase1_provider  # type: ignore[attr-defined]
    return client


def _daily_radar_run(
    *,
    run_date: date = date(2026, 6, 1),
    market: str = "TW",
    status: str = "completed",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        run_date=run_date,
        market=market,
        status=status,
        universe_count=8,
        prefilter_count=4,
        candidate_count=3,
        errors=[{"code": "prefilter_rejected", "symbol": "9999.TW"}],
        started_at=datetime(2026, 6, 1, 1, 2, 3, tzinfo=timezone.utc),
        finished_at=datetime(2026, 6, 1, 1, 2, 4, tzinfo=timezone.utc),
    )


def _technical_payload(symbol: str, run_date: date) -> dict[str, Any]:
    return {
        "name": f"{symbol} fixture",
        "ohlcv": {
            "open": 100.0,
            "high": 108.0,
            "low": 98.0,
            "close": 106.0,
            "previous_close": 102.0,
            "volume": 4_000_000,
            "avg_volume_20": 2_000_000,
        },
        "indicators": {
            "ma5": 104.0,
            "ma20": 101.0,
            "ma60": 96.0,
            "rsi14": 62.0,
            "bias20": 4.95,
            "volume_ratio": 2.0,
            "missing_trading_days_60": 0,
            "mfi14": 64.0,
            "macd": 1.2,
            "macd_signal": 0.8,
            "macd_histogram": 0.4,
            "macd_hist_pct": 0.4 / 106.0 * 100,
            "kd_k": 72.0,
            "kd_d": 65.0,
            "atr14": 3.2,
            "support_level": 95.0,
            "resistance_level": 110.0,
            "obv": 12_000_000,
            "obv_trend": "rising",
        },
        "technical_profile": {
            "version": "technical-layer-v5",
            "formula_versions": {
                "metrics": "technical-metrics-v5",
                "layering": "technical-layer-v5",
            },
            "data_quality": {
                "ohlcv_aligned": True,
                "price_level_basis": "ohlc_high_low",
                "price_level_completed_bars_only": True,
                "price_level_missing_reason": None,
            },
        },
        "price_history": [{"date": run_date.isoformat(), "close": 106.0}],
        "data_dates": {
            "ohlcv": run_date.isoformat(),
            "technical_indicators": run_date.isoformat(),
            "technical_profile": run_date.isoformat(),
        },
    }


def _market_context() -> dict[str, Any]:
    return {
        "record_date": "2026-05-29",
        "data_dates": {"market_index": "2026-05-29"},
        "market": {
            "index_symbol": "TAIEX",
            "yfinance_symbol": "^TWII",
            "regime": "constructive",
            "freshness": "fresh",
            "data_date": "2026-05-29",
            "close": 21872.0,
            "previous_close": 21640.0,
            "ma20": 21480.0,
            "ma60": 20920.0,
            "above_ma20": True,
            "above_ma60": True,
            "volatility_state": "normal",
            "market_risk_flags": [],
        },
    }


def _completed_segmented_step_statuses(run_date=date(2026,6,1)) -> dict[str, dict[str, Any]]:
    return {
        "market-session": {"status":"open","market":"TW","run_date":str(run_date),"provider":"twse","dataset":"MI_INDEX"},
        "refresh-institutional-flows": {"status": "completed"},
        "refresh-avwap": {"status": "completed"},
        "refresh-lending": {"status": "completed"},
        "refresh-full-margin": {"status": "completed"},
        "refresh-ohlcv": {"status": "completed"},
        "refresh-market-context": {"status": "completed"},
    }

def _persist_raw_data(
    session: Session,
    *,
    symbol: str = "2330.TW",
    record_date: date = date(2026, 6, 1),
    is_final: bool = True,
    technical: dict[str, Any] | None = None,
) -> StockRawData:
    row = StockRawData(
        symbol=symbol,
        record_date=record_date,
        technical=technical or {"name": symbol, "ohlcv": {}, "indicators": {}},
        institutional={"institutional_flow": {}},
        fundamental={"margin": {}},
        raw_data_is_final=is_final,
    )
    session.add(row)
    session.commit()
    return row


def _persist_required_institutional_archive(
    session: Session,
    *,
    run_date: date = date(2026, 6, 1),
    include_market_bars: bool = True,
) -> None:
    provider = FakeInstitutionalFlowProvider()
    for market in ("TW", "TWO"):
        archive_institutional_report(
            session,
            provider.fetch_market(market=market, trade_date=run_date),
        )
    if include_market_bars:
        _persist_exploration_bar(session, "2330.TW", run_date)
        _persist_exploration_bar(session, "6488.TWO", run_date)
    session.commit()


def _persist_exploration_bar(session: Session, symbol: str, day: date, index: int = 0) -> None:
    from ai_stock_sentinel.db.models import TaiwanDailyBar
    existing = session.scalar(select(TaiwanDailyBar).where(TaiwanDailyBar.symbol == symbol, TaiwanDailyBar.trade_date == day))
    if existing is not None:
        return
    session.add(TaiwanDailyBar(
        symbol=symbol, market="TWO" if symbol.endswith(".TWO") else "TW", trade_date=day,
        name=symbol, open=50+index*.5, high=51+index*.5, low=49+index*.5, close=50+index*.5,
        volume=20_000_000, amount=1_000_000_000, dataset="taiwan_market_daily_ohlcv",
        adjustment_mode="unadjusted", source_provider="official", source_dataset="fixture", is_final=True,
    ))


def test_prepare_explores_market_archive_outside_institutional_leaders(monkeypatch, daily_radar_db_session):
    run_date = date(2026, 6, 1)
    _persist_required_institutional_archive(daily_radar_db_session, run_date=run_date)
    days = []
    day = run_date
    while len(days) < 70:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    for index, day in enumerate(reversed(days)):
        _persist_exploration_bar(daily_radar_db_session, "1234.TW", day, index)
        _persist_exploration_bar(daily_radar_db_session, "6488.TWO", day)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session, universe_provider=FakeUniverseProvider(same_day=[InstitutionalLeaderRow("2330.TW", 1, 91.0)]))
    try:
        response = client.post("/internal/daily-radar/prepare-universe", json={"run_date": run_date.isoformat()}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 200
    assert "1234.TW" in response.json()["selected_symbols"]
    assert "6488.TWO" in response.json()["selected_symbols"]
    prepared = daily_radar_db_session.query(DailyRadarPreparedRun).one()
    exploration = prepared.step_statuses["prepare-universe"]["market_exploration"]
    assert exploration["discovered_symbol_count"] == 2
    assert exploration["track_counts"] == {"market_trend": 1, "market_price_volume": 0,
                                            "market_bottoming_squeeze": 0, "market_support_retest": 1}
    assert exploration["trust_early_accumulation"]["status"] == "insufficient_institutional_history"


def test_prepare_requires_current_archive_for_both_markets(monkeypatch, daily_radar_db_session):
    _persist_required_institutional_archive(daily_radar_db_session, include_market_bars=False)
    client = _api_client(monkeypatch, daily_radar_db_session, universe_provider=FakeUniverseProvider(same_day=[InstitutionalLeaderRow("2330.TW", 1, 91.0)]))
    try:
        response = client.post("/internal/daily-radar/prepare-universe", json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "market_exploration_archive_incomplete"


@pytest.mark.parametrize("missing_market", ["TW", "TWO", "both"])
def test_prepare_rejects_missing_historical_market_archive(monkeypatch, daily_radar_db_session, missing_market):
    from ai_stock_sentinel.daily_radar.market_exploration import load_market_exploration
    run_date, missing_day = date(2026, 6, 1), date(2026, 5, 29)
    _persist_required_institutional_archive(daily_radar_db_session, run_date=run_date)
    # This independently observed trading date must survive even when both bar archives are absent.
    _persist_required_institutional_archive(daily_radar_db_session, run_date=missing_day, include_market_bars=False)
    if missing_market != "TW" and missing_market != "both":
        _persist_exploration_bar(daily_radar_db_session, "2330.TW", missing_day)
    if missing_market != "TWO" and missing_market != "both":
        _persist_exploration_bar(daily_radar_db_session, "6488.TWO", missing_day)
    daily_radar_db_session.commit()
    expected = ["TW", "TWO"] if missing_market == "both" else [missing_market]
    client = _api_client(monkeypatch, daily_radar_db_session, universe_provider=FakeUniverseProvider(same_day=[InstitutionalLeaderRow("2330.TW", 1, 91.0)]))
    try:
        response = client.post("/internal/daily-radar/prepare-universe", json={"run_date": run_date.isoformat()}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 409
    assert response.json()["detail"]["missing_market_dates"] == {missing_day.isoformat(): expected}
    assert daily_radar_db_session.query(DailyRadarPreparedRun).count() == 0
    entries, audit = load_market_exploration(daily_radar_db_session, run_date=run_date, required=False)
    assert entries == []
    assert audit["status"] == "unavailable"
    assert audit["missing_market_dates"] == {missing_day.isoformat(): expected}


def test_official_turnover_historical_archive_gap_cannot_fall_back_to_estimated_eligibility(daily_radar_db_session):
    from ai_stock_sentinel.daily_radar.market_exploration import attach_official_turnover
    from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_fixture_records
    from ai_stock_sentinel.daily_radar.prefilter import prefilter_record
    fixture = next(row for row in load_daily_radar_fixture_records(Path(__file__).parent / "fixtures" / "daily_radar") if row["symbol"] == "2330.TW")
    run_date = date.fromisoformat(fixture["record_date"])
    _persist_required_institutional_archive(daily_radar_db_session, run_date=run_date)
    days, day = [], run_date
    while len(days) < 21:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    for day in days:
        _persist_exploration_bar(daily_radar_db_session, "2330.TW", day)
        if day != days[3]:
            _persist_exploration_bar(daily_radar_db_session, "6488.TWO", day)
    row = _persist_raw_data(daily_radar_db_session, record_date=run_date, technical={"ohlcv": fixture["ohlcv"]})
    assert prefilter_record(fixture)["prefilter_status"] == "accepted"
    attach_official_turnover(daily_radar_db_session, [row], run_date=run_date)
    context = row.technical["ohlcv"]["turnover_context"]
    assert context["missing_market_dates"] == {days[3].isoformat(): ["TWO"]}
    assert row.technical["ohlcv"]["avg_turnover_value_million"] is None
    result = prefilter_record(fixture | {"ohlcv": row.technical["ohlcv"]})
    assert result["prefilter_status"] == "rejected"
    assert "data_gap" in {reason["code"] for reason in result["prefilter_reasons"]}


def test_missing_raw_symbol_turnover_keeps_missing_current_session_in_provenance(daily_radar_db_session):
    from ai_stock_sentinel.daily_radar.market_exploration import attach_official_turnover
    run_date, prior_day = date(2026, 6, 1), date(2026, 5, 29)
    _persist_exploration_bar(daily_radar_db_session, "2330.TW", prior_day)
    _persist_exploration_bar(daily_radar_db_session, "6488.TWO", prior_day)
    row = _persist_raw_data(daily_radar_db_session, symbol="1234.TW", record_date=run_date)
    attach_official_turnover(daily_radar_db_session, [row], run_date=run_date)
    context = row.technical["ohlcv"]["turnover_context"]
    assert context["missing_market_dates"] == {run_date.isoformat(): ["TW", "TWO"]}
    assert context["source_dates"] == [prior_day.isoformat(), run_date.isoformat()]
    assert row.technical["ohlcv"]["avg_turnover_value_million"] is None


def test_nonfinal_market_rows_keep_date_without_institutional_calendar_anchor(daily_radar_db_session):
    from ai_stock_sentinel.daily_radar.market_exploration import load_market_exploration
    run_date, prior_day = date(2026, 6, 1), date(2026, 5, 29)
    _persist_required_institutional_archive(daily_radar_db_session, run_date=run_date)
    for symbol in ("2330.TW", "6488.TWO"):
        _persist_exploration_bar(daily_radar_db_session, symbol, prior_day)
    daily_radar_db_session.flush()
    for row in daily_radar_db_session.scalars(select(TaiwanDailyBar).where(TaiwanDailyBar.trade_date == prior_day)):
        row.is_final = False
    daily_radar_db_session.commit()
    entries, audit = load_market_exploration(daily_radar_db_session, run_date=run_date, required=False)
    assert entries == []
    assert audit["missing_market_dates"] == {prior_day.isoformat(): ["TW", "TWO"]}


@pytest.mark.parametrize("status", ["open", "closed"])
def test_daily_radar_market_session_endpoint_returns_provider_status(
    monkeypatch,
    daily_radar_db_session: Session,
    status: Literal["open", "closed"],
) -> None:
    provider = FakeMarketSessionProvider(status)
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        market_session_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/market-session",
            json={"run_date": "2026-07-10", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": status,
        "run_date": "2026-07-10",
        "market": "TW",
        "provider": "twse",
        "dataset": "MI_INDEX",
    }
    assert provider.calls == [(date(2026, 7, 10), "TW")]


def test_daily_radar_market_session_endpoint_does_not_convert_provider_errors_to_closed(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        market_session_provider=RaisingMarketSessionProvider(),
    )

    try:
        response = client.post(
            "/internal/daily-radar/market-session",
            json={"run_date": "2026-07-10", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "twse_market_session_request_failed"


def test_daily_radar_institutional_flow_refresh_archives_both_markets_before_universe(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    provider = FakeInstitutionalFlowProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        institutional_flow_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/refresh-institutional-flows",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["step"] == "refresh-institutional-flows"
    assert body["markets_attempted"] == ["TW", "TWO"]
    assert body["markets_completed"] == ["TW", "TWO"]
    assert body["records_written"] == 2
    assert body["errors"] == []
    assert daily_radar_db_session.query(TaiwanInstitutionalReportSnapshot).count() == 2
    assert daily_radar_db_session.query(TaiwanInstitutionalFlow).count() == 2
    assert daily_radar_db_session.query(DailyRadarPreparedRun).count() == 0


def test_daily_radar_institutional_flow_refresh_commits_partial_success(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        institutional_flow_provider=FakeInstitutionalFlowProvider(fail_market="TWO"),
    )

    try:
        response = client.post(
            "/internal/daily-radar/refresh-institutional-flows",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["markets_completed"] == ["TW"]
    assert body["records_written"] == 1
    assert body["errors"] == [
        {
            "code": "fixture_failed",
            "market": "TWO",
            "trade_date": "2026-06-01",
            "error_type": "OfficialInstitutionalReportError",
        }
    ]
    assert daily_radar_db_session.query(TaiwanInstitutionalReportSnapshot).one().market == "TW"


def test_daily_radar_institutional_flow_refresh_rolls_back_unexpected_failure(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        institutional_flow_provider=FakeInstitutionalFlowProvider(
            unexpected_market="TWO"
        ),
        raise_server_exceptions=False,
    )

    try:
        response = client.post(
            "/internal/daily-radar/refresh-institutional-flows",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "institutional_flow_archive_refresh_failed",
        "error_type": "RuntimeError",
    }
    assert daily_radar_db_session.query(TaiwanInstitutionalReportSnapshot).count() == 0


def test_daily_radar_institutional_flow_backfill_is_bounded_and_idempotent(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    provider = FakeInstitutionalFlowProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        institutional_flow_provider=provider,
    )
    payload = {
        "start_date": "2026-05-29",
        "end_date": "2026-06-01",
        "market": "TW",
    }

    try:
        first = client.post(
            "/internal/daily-radar/backfill-institutional-flows",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
        second = client.post(
            "/internal/daily-radar/backfill-institutional-flows",
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert first.status_code == 200
    assert first.json()["status"] == "completed"
    assert first.json()["dates_completed"] == ["2026-05-29", "2026-06-01"]
    assert first.json()["skipped_dates"] == ["2026-05-30", "2026-05-31"]
    assert first.json()["records_written"] == 4
    assert second.status_code == 200
    assert second.json()["dates_reused"] == ["2026-05-29", "2026-06-01"]
    assert second.json()["dates_attempted"] == []
    assert second.json()["records_written"] == 0
    assert sorted(provider.calls) == [
        ("TW", date(2026, 5, 29)),
        ("TW", date(2026, 6, 1)),
        ("TWO", date(2026, 5, 29)),
        ("TWO", date(2026, 6, 1)),
    ]


def test_daily_radar_institutional_flow_backfill_rejects_future_range(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/backfill-institutional-flows",
            json={
                "start_date": "2026-06-01",
                "end_date": "2026-06-02",
                "market": "TW",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == (
        "institutional_flow_backfill_range_invalid"
    )


def test_daily_radar_institutional_universe_replay_is_read_only(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    for run_date in (
        date(2026, 5, 26),
        date(2026, 5, 27),
        date(2026, 5, 28),
        date(2026, 5, 29),
        date(2026, 6, 1),
    ):
        _persist_required_institutional_archive(
            daily_radar_db_session,
            run_date=run_date,
        )
    client = _api_client(monkeypatch, daily_radar_db_session)
    snapshot_count = daily_radar_db_session.query(
        TaiwanInstitutionalReportSnapshot
    ).count()

    try:
        response = client.post(
            "/internal/daily-radar/institutional-universe-replay",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    report = response.json()["report"]
    assert report["calibration_gate"]["history_complete"] is True
    assert report["calibration_gate"]["auto_apply_scoring_change"] is False
    assert report["human_approval_boundary"][
        "updates_live_universe_or_scoring"
    ] is False
    assert (
        daily_radar_db_session.query(TaiwanInstitutionalReportSnapshot).count()
        == snapshot_count
    )


def test_daily_radar_institutional_universe_replay_requires_current_archive(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/institutional-universe-replay",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "institutional_archive_current_date_unavailable",
        "market": "TW",
        "query_date": "2026-06-01",
    }


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/internal/daily-radar/backfill-institutional-flows",
            {"start_date": "2026-06-01", "end_date": "2026-06-01"},
        ),
        (
            "/internal/daily-radar/institutional-universe-replay",
            {"run_date": "2026-06-01"},
        ),
    ],
)
def test_daily_radar_institutional_archive_maintenance_requires_internal_auth(
    monkeypatch,
    daily_radar_db_session: Session,
    path: str,
    payload: dict[str, str],
) -> None:
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(path, json=payload)
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 401


def test_daily_radar_institutional_universe_replay_rejects_future_date(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/institutional-universe-replay",
            json={"run_date": "2026-06-02", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "institutional_universe_replay_date_in_future"
    }


def test_daily_radar_refresh_market_context_fails_closed_and_blocks_scoring(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    provider = FakeMarketIndexContextProvider(
        {
            "record_date": "2026-06-01",
            "data_dates": {},
            "market": {
                "index_symbol": "TAIEX",
                "regime": "unknown",
                "freshness": "missing",
                "data_date": None,
                "missing_reason": "market_index_ohlcv_missing",
            },
        }
    )
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        market_context_provider=provider,
    )

    try:
        refreshed = client.post(
            "/internal/daily-radar/refresh-market-context",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
        scoring = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "failed"
    assert refreshed.json()["errors"] == [
        {
            "code": "daily_radar_market_context_incomplete",
            "freshness": "missing",
            "missing_reason": "market_index_ohlcv_missing",
        }
    ]
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-market-context"]["status"] == "failed"
    assert scoring.status_code == 409
    assert scoring.json()["detail"]["incomplete_steps"] == ["refresh-market-context"]


def test_refresh_market_context_freezes_exchange_breadth(monkeypatch, daily_radar_db_session):
    day = date(2026, 5, 29)
    prepared = DailyRadarPreparedRun(
        run_date=day, market="TW", selected_symbols=["2330.TW"], universe=[], symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    for lag in range(20):
        _persist_exploration_bar(daily_radar_db_session, "6488.TWO", day - timedelta(days=lag), lag)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session,
                         market_context_provider=FakeMarketIndexContextProvider(_market_context()))
    try:
        response = client.post("/internal/daily-radar/refresh-market-context",
                               json={"run_date": str(day), "market": "TW"},
                               headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.json()["status"] == "completed"
    daily_radar_db_session.refresh(prepared)
    market = prepared.market_context["market"]
    assert market["breadth"]["TWO"]["pct_above_ma20"] == 0
    assert market["index_breadth_divergence"] is True
    assert "index_breadth_divergence" in market["market_risk_flags"]


def test_daily_radar_refresh_market_context_preserves_valid_existing_context_on_outage(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    existing_context = _market_context()
    existing_context["record_date"] = "2026-06-01"
    existing_context["data_dates"] = {"market_index": "2026-06-01"}
    existing_context["market"]["data_date"] = "2026-06-01"
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        market_context=existing_context,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    missing_context = {
        "record_date": "2026-06-01",
        "data_dates": {},
        "market": {
            "index_symbol": "TAIEX",
            "regime": "unknown",
            "freshness": "missing",
            "data_date": None,
            "missing_reason": "market_index_fetch_failed",
        },
        "provider_trace": {"provider": "yfinance", "fallback_triggered": True},
    }
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        market_context_provider=FakeMarketIndexContextProvider(missing_context),
    )

    try:
        response = client.post(
            "/internal/daily-radar/refresh-market-context",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["records_written"] == 0
    daily_radar_db_session.refresh(prepared)
    assert prepared.market_context == existing_context
    assert prepared.step_statuses["refresh-market-context"]["reused_existing_context"] is True


def test_daily_radar_one_shot_run_persists_discovery_audit(monkeypatch, daily_radar_db_session: Session) -> None:
    from ai_stock_sentinel.daily_radar.presenter import public_run_response
    from ai_stock_sentinel.daily_radar.service import run_daily_radar

    day = date(2026, 5, 29)
    _persist_required_institutional_archive(daily_radar_db_session, run_date=day)
    days = []
    current = day
    while len(days) < 70:
        if current.weekday() < 5:
            days.append(current)
        current -= timedelta(days=1)
    for index, bar_day in enumerate(reversed(days)):
        for symbol in ("2330.TW", "6488.TWO", "1234.TW"):
            _persist_exploration_bar(daily_radar_db_session, symbol, bar_day, index if symbol == "1234.TW" else 0)
    for symbol in ("2330.TW", "1234.TW"):
        raw = _persist_raw_data(daily_radar_db_session, symbol=symbol, record_date=day,
                                technical=_technical_payload(symbol, day))
        raw.institutional = {"institutional_flow": {
            "three_party_net_shares": 1_000_000, "consecutive_positive_days": 3,
            "flow_state": "buying", "net_flow_to_avg_volume": 0.5,
        }, "data_dates": {"institutional_flow": str(day)}}
        raw.fundamental = {"margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.1},
                           "data_dates": {"margin": str(day)}}
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session,
                         background_context_provider=BaselineZeroBackgroundChipContextProvider())
    monkeypatch.setattr(run_router, "run_daily_radar", run_daily_radar)
    try:
        response = client.post("/internal/daily-radar/run", json={"run_date": str(day), "market": "TW"},
                               headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 200
    assert response.json()["status"] in {"completed", "stale_data"}, response.json()["errors"]
    assert response.json()["candidate_count"] > 0, response.json()
    daily_radar_db_session.expire_all()
    run = daily_radar_db_session.get(DailyRadarRun, response.json()["run_id"])
    assert all("peer_strength" in c.input_snapshot["replay_input"]["record"]["selection_signals"]
               for c in run.candidates)
    assert public_run_response(run, bucket=None, limit=1).market_context["breadth"]["all"]["ma60_sample_count"] == 3
    summary = public_run_response(run, bucket=None, limit=1).pool_summary.discovery_summary
    assert summary is not None
    assert summary.run_date == day
    assert summary.scanned_symbol_count == 3
    assert summary.eligible_symbol_count == 3
    assert summary.discovered_symbol_count == 3
    assert summary.track_counts["market_trend"] == 1
    assert summary.track_counts == {"market_trend": 1, "market_price_volume": 0,
                                     "market_bottoming_squeeze": 0, "market_support_retest": 2}


def test_daily_radar_run_endpoint_accepts_authenticated_explicit_run_date(monkeypatch, daily_radar_db_session: Session) -> None:
    raw_row = _persist_raw_data(daily_radar_db_session, record_date=date(2026, 5, 29))
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-05-29", "market": "US"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    assert captured["run_date"] == date(2026, 5, 29)
    assert captured["market"] == "US"
    assert captured["session"] is daily_radar_db_session
    assert captured["cache_rows"] == [raw_row]
    assert client.fake_market_context_provider.calls == [{"run_date": date(2026, 5, 29), "market": "US"}]  # type: ignore[attr-defined]
    assert captured["market_context"] == _market_context()
    assert captured["allow_fixture_fallback"] is False
    assert response.json() == {
        "run_id": 42,
        "run_date": "2026-05-29",
        "market": "US",
        "status": "completed",
        "universe_count": 8,
        "prefilter_count": 4,
        "candidate_count": 3,
        "errors": [{"code": "prefilter_rejected", "symbol": "9999.TW"}],
        "started_at": "2026-06-01T01:02:03Z",
        "finished_at": "2026-06-01T01:02:04Z",
    }


def test_daily_radar_run_endpoint_refreshes_daily_chip_context_before_cache_read(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    raw_row = _persist_raw_data(daily_radar_db_session, record_date=date(2026, 5, 29))
    upsert_shared_background_context(
        daily_radar_db_session,
        symbol="2330.TW",
        context_type="weekly_major_holders",
        applicable_consumers=["daily_radar"],
        source={"domain": "background_context", "provider": "fixture_cache"},
        as_of_date=date(2026, 5, 25),
        freshness="fresh",
        payload={"top_holders_stable": True},
        replay_key="background_context:2330.TW:weekly_major_holders:2026-05-25",
    )
    upsert_shared_background_context(
        daily_radar_db_session,
        symbol="2330.TW",
        context_type="weekly_major_holders",
        applicable_consumers=["daily_radar"],
        source={"domain": "background_context", "provider": "future_fixture_cache"},
        as_of_date=date(2026, 6, 2),
        freshness="fresh",
        payload={"top_holders_stable": False, "future_only": True},
        replay_key="background_context:2330.TW:weekly_major_holders:2026-06-02",
    )
    daily_radar_db_session.commit()
    chip_context_provider = FakeBackgroundChipContextProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        background_context_provider=chip_context_provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-05-29", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert chip_context_provider.calls == [
        {
            "symbols": ["2330.TW"],
            "context_types": ["lending", "full_margin"],
            "run_date": date(2026, 5, 29),
            "market": "TW",
        }
    ]
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    assert captured["cache_rows"] == [raw_row]
    contexts = captured["background_contexts_by_symbol"]["2330.TW"]
    weekly_context = next(context for context in contexts if context["context_type"] == "weekly_major_holders")
    assert weekly_context["freshness"] == "fresh"
    assert weekly_context["payload"] == {"top_holders_stable": True}
    assert weekly_context["as_of_date"] == "2026-05-25"
    lending_context = next(context for context in contexts if context["context_type"] == "lending")
    assert lending_context["freshness"] == "fresh"
    assert lending_context["payload"] == {"label": "lending_fixture"}
    full_margin_context = next(context for context in contexts if context["context_type"] == "full_margin")
    assert full_margin_context["freshness"] == "fresh"
    assert full_margin_context["payload"] == {"label": "full_margin_fixture"}


def test_daily_radar_run_endpoint_degrades_when_daily_chip_context_refresh_fails(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    raw_row = _persist_raw_data(daily_radar_db_session, record_date=date(2026, 5, 29))
    raw_row.fundamental = {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": "2026-05-29"},
    }
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        background_context_provider=RaisingBackgroundChipContextProvider(),
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-05-29", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    assert captured["cache_rows"] == [raw_row]
    contexts = captured["background_contexts_by_symbol"]["2330.TW"]
    lending_context = next(context for context in contexts if context["context_type"] == "lending")
    assert lending_context["freshness"] == "missing"
    assert lending_context["missing_reason"] == "context_cache_missing"
    daily_radar_db_session.refresh(raw_row)
    assert raw_row.fundamental == {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": "2026-05-29"},
    }


def test_daily_radar_run_endpoint_skips_daily_chip_context_refresh_for_non_tw_market(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 5, 29))
    chip_context_provider = FakeBackgroundChipContextProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        background_context_provider=chip_context_provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-05-29", "market": "US"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert chip_context_provider.calls == []


def test_daily_radar_run_endpoint_defaults_body_to_backend_today_and_tw(monkeypatch, daily_radar_db_session: Session) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 6, 1))
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run",
            headers={"X-Internal-Token": "test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert client.captured_daily_radar_call["run_date"] == date(2026, 6, 1)  # type: ignore[attr-defined]
    assert client.captured_daily_radar_call["market"] == "TW"  # type: ignore[attr-defined]
    assert response.json()["run_date"] == "2026-06-01"
    assert response.json()["market"] == "TW"


def test_daily_radar_run_endpoint_preserves_stale_data_status(monkeypatch, daily_radar_db_session: Session) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 6, 1))
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        run=_daily_radar_run(status="stale_data"),
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "stale_data"


def test_daily_radar_run_endpoint_refreshes_phase1_avwap_for_selected_symbols(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 6, 1))
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    provider = client.fake_phase1_avwap_provider  # type: ignore[attr-defined]
    assert provider.calls == [("2330.TW", date(2026, 2, 1), date(2026, 6, 1))]
    snapshot = daily_radar_db_session.query(Phase1AvwapSnapshot).filter_by(symbol="2330.TW").one()
    assert snapshot.data_date == date(2026, 6, 1)
    assert snapshot.freshness == "fresh"
    assert snapshot.payload["anchors"]["swing_low_60d"]["available"] is True


def test_daily_radar_run_endpoint_continues_when_phase1_avwap_refresh_fails(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 6, 1))
    phase1_provider = RaisingPhase1AvwapDailyPriceProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        phase1_avwap_provider=phase1_provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert phase1_provider.calls == [("2330.TW", date(2026, 2, 1), date(2026, 6, 1))]
    assert daily_radar_db_session.query(Phase1AvwapSnapshot).all() == []


def test_daily_radar_prepare_universe_endpoint_persists_capped_selected_symbols(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    provider = FakeUniverseProvider(
        same_day=[
            InstitutionalLeaderRow("2330.TW", 1, 91.0),
            InstitutionalLeaderRow("2454.TW", 2, 88.0),
            InstitutionalLeaderRow("2317.TW", 3, 77.0),
        ],
    )
    client = _api_client(monkeypatch, daily_radar_db_session, universe_provider=provider)

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW", "max_symbols": 2},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "prepared"
    assert body["symbol_count"] == 2
    assert body["selected_symbols"] == ["2330.TW", "2454.TW"]
    prepared = daily_radar_db_session.query(DailyRadarPreparedRun).one()
    assert prepared.run_date == date(2026, 6, 1)
    assert prepared.selected_symbols == ["2330.TW", "2454.TW"]
    assert prepared.universe[0]["primary_track"] == "same_day_institutional"
    assert prepared.step_statuses["refresh-institutional-flows"]["status"] == "completed"
    assert set(
        prepared.step_statuses["refresh-institutional-flows"]["markets"]
    ) == {"TW", "TWO"}


def test_daily_radar_universe_cap_remains_250_after_track_expansion() -> None:
    universe = [
        DailyRadarUniverseEntry(
            symbol=f"{1000 + index}.TW",
            rank=index + 1,
            primary_track="foreign_same_day",
            tracks=("foreign_same_day",),
        )
        for index in range(300)
    ]

    capped = pipeline_support._capped_daily_radar_universe(
        universe,
        max_symbols=dependencies.DAILY_RADAR_MAX_UNIVERSE_SYMBOLS,
    )

    assert len(capped) == 250
    assert capped[-1].symbol == "1249.TW"


def test_daily_radar_prepare_universe_uses_segmented_archive_tracks_for_both_markets(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    provider = ArchivedInstitutionalUniverseProvider(daily_radar_db_session)
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    prepared = daily_radar_db_session.query(DailyRadarPreparedRun).one()
    assert prepared.selected_symbols == ["2330.TW", "6488.TWO"]
    assert prepared.universe[0]["tracks"] == ["foreign_same_day", "trust_same_day"]
    assert prepared.universe[1]["tracks"] == ["foreign_same_day", "trust_same_day"]
    assert prepared.universe[0]["track_metrics"]["foreign_same_day"]["actor"] == "foreign"
    assert prepared.universe[0]["track_metrics"]["trust_same_day"]["actor"] == "trust"


def test_daily_radar_prepare_universe_reports_archive_integrity_error(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    flow = (
        daily_radar_db_session.query(TaiwanInstitutionalFlow)
        .filter_by(symbol="2330.TW")
        .one()
    )
    flow.foreign_net_shares = 999
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=ArchivedInstitutionalUniverseProvider(
            daily_radar_db_session
        ),
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "daily_radar_universe_provider_failed",
        "message": "Daily Radar universe provider request failed.",
        "error_type": "institutional_archive_snapshot_payload_hash_mismatch",
        "provider": "institutional_archive",
    }


def test_daily_radar_run_projects_segmented_same_day_and_recent_archive_tracks(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    historical_provider = FakeInstitutionalFlowProvider()
    for market in ("TW", "TWO"):
        archive_institutional_report(
            daily_radar_db_session,
            historical_provider.fetch_market(
                market=market,
                trade_date=date(2026, 5, 29),
            ),
        )
    daily_radar_db_session.commit()
    _persist_required_institutional_archive(daily_radar_db_session)
    provider = ArchivedInstitutionalUniverseProvider(daily_radar_db_session)
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    rows_by_symbol = {row.symbol: row for row in captured["cache_rows"]}
    institutional = rows_by_symbol["2330.TW"].institutional
    assert institutional["institutional_universe_tracks"] == [
        "foreign_same_day",
        "trust_same_day",
        "foreign_recent_accumulation",
        "trust_recent_accumulation",
    ]
    assert institutional["same_day_actor"] == "mixed"
    assert institutional["same_day_net_buy"] == pytest.approx(1200.0)
    assert institutional["foreign_same_day_net_shares"] == pytest.approx(1000.0)
    assert institutional["trust_same_day_net_shares"] == pytest.approx(200.0)
    assert institutional["foreign_net_shares"] == pytest.approx(1000.0)
    assert institutional["investment_trust_net_shares"] == pytest.approx(200.0)
    assert institutional["foreign_cumulative_net_shares"] == pytest.approx(2000.0)
    assert institutional["trust_cumulative_net_shares"] == pytest.approx(400.0)
    assert institutional["foreign_consecutive_buy_days"] == 2
    assert institutional["trust_consecutive_buy_days"] == 2
    assert institutional["consecutive_positive_days"] == 2
    assert institutional["source_provider"] == "taiwan_institutional_flow_archive"


def test_daily_radar_prepare_universe_requires_complete_institutional_archive(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    provider = FakeUniverseProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "daily_radar_institutional_archive_incomplete",
        "message": (
            "Daily Radar institutional archive is incomplete; "
            "prepare-universe is blocked."
        ),
        "run_date": "2026-06-01",
        "required_markets": ["TW", "TWO"],
        "missing_markets": ["TW", "TWO"],
    }
    assert provider.calls == []


def test_daily_radar_prepare_universe_reports_only_missing_institutional_market(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    provider = FakeUniverseProvider()
    institutional_provider = FakeInstitutionalFlowProvider()
    archive_institutional_report(
        daily_radar_db_session,
        institutional_provider.fetch_market(
            market="TW",
            trade_date=date(2026, 6, 1),
        ),
    )
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"]["missing_markets"] == ["TWO"]
    assert provider.calls == []
    assert daily_radar_db_session.query(DailyRadarPreparedRun).count() == 0


def test_daily_radar_prepare_universe_rejects_empty_completed_snapshot(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    snapshot = (
        daily_radar_db_session.query(TaiwanInstitutionalReportSnapshot)
        .filter_by(market="TWO")
        .one()
    )
    snapshot.row_count = 0
    daily_radar_db_session.commit()
    provider = FakeUniverseProvider()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"]["missing_markets"] == ["TWO"]
    assert provider.calls == []


def test_daily_radar_prepare_universe_reports_official_provider_failure_as_503(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    def timeout_get(url: str, *, params: dict[str, str], timeout: int):
        raise TimeoutError("temporary TWSE timeout")

    provider = TwseRwdInstitutionalUniverseProvider(request_get=timeout_get)
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        raise_server_exceptions=False,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW", "max_symbols": 2},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "code": "daily_radar_universe_provider_failed",
            "message": "Daily Radar universe provider request failed.",
            "error_type": "TimeoutError",
            "provider": "twse_rwd",
        }
    }
    assert daily_radar_db_session.query(DailyRadarPreparedRun).count() == 0


def test_daily_radar_prepare_universe_maps_protocol_provider_timeout_to_503(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_required_institutional_archive(daily_radar_db_session)
    provider = FakeUniverseProvider()

    def timeout_same_day(*, run_date: date, market: str, limit: int):
        raise TimeoutError("alternate provider timeout")

    provider.same_day_institutional_leaders = timeout_same_day  # type: ignore[method-assign]
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        raise_server_exceptions=False,
    )

    try:
        response = client.post(
            "/internal/daily-radar/prepare-universe",
            json={"run_date": "2026-06-01", "market": "TW", "max_symbols": 2},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "daily_radar_universe_provider_failed",
        "message": "Daily Radar universe provider request failed.",
        "error_type": "TimeoutError",
        "provider": "twse_rwd",
    }


def test_daily_radar_refresh_avwap_endpoint_uses_prepared_symbols(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-avwap",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["step"] == "refresh-avwap"
    assert body["symbol_count"] == 1
    provider = client.fake_phase1_avwap_provider  # type: ignore[attr-defined]
    assert provider.calls == [("2330.TW", date(2026, 2, 1), date(2026, 6, 1))]


def test_daily_radar_refresh_avwap_includes_active_tw_pins_without_blocking_selected(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    daily_radar_db_session.add_all([
        User(id=1, google_sub="user-1", email="user@example.com", name="User"),
        User(id=2, google_sub="user-2", email="inactive@example.com", is_active=False),
    ])
    daily_radar_db_session.flush()
    daily_radar_db_session.add(
        UserPortfolio(
            user_id=1,
            symbol="2449.TW",
            entry_price=334.5,
            quantity=50,
            entry_date=date(2026, 6, 22),
            is_active=True,
        )
    )
    daily_radar_db_session.add(UserWatchlist(user_id=1, symbol="3035.TW", sort_order=1))
    daily_radar_db_session.add(UserWatchlist(user_id=1, symbol="AAPL", sort_order=2))
    daily_radar_db_session.add(UserWatchlist(user_id=1, symbol="6488.TWO", sort_order=3))
    daily_radar_db_session.add(UserWatchlist(user_id=2, symbol="2303.TW"))
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    class PartialProvider(FakePhase1AvwapDailyPriceProvider):
        def fetch_history(self, symbol, *, start_date, end_date):
            bars = super().fetch_history(symbol, start_date=start_date, end_date=end_date)
            return bars[:-1] if symbol == "6488.TWO" else bars

    client = _api_client(monkeypatch, daily_radar_db_session, phase1_avwap_provider=PartialProvider())

    try:
        response = client.post(
            "/internal/daily-radar/refresh-avwap",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["symbol_count"] == 3
    assert body["status"] == "completed"
    assert body["fetched_symbols"] == ["2330.TW"]
    assert body["missing_symbols"] == []
    assert body["missing_symbol_reasons"] == {}
    assert body["skipped_symbols"] == []
    assert body["skipped_symbol_reasons"] == {}
    daily_radar_db_session.refresh(prepared)
    step = prepared.step_statuses["refresh-avwap"]
    assert step["skipped_symbol_reasons"] == {}
    assert step["status"] == "completed"
    assert step["missing_symbol_reasons"] == body["missing_symbol_reasons"]
    assert step["sentinel_symbol_count"] == 2
    assert step["sentinel_missing_count"] == 1
    assert step["sentinel_missing_reason_counts"] == {"daily_price_row_missing_for_data_date": 1}
    snapshots = {s.symbol: s for s in daily_radar_db_session.scalars(
        select(Phase1AvwapSnapshot).where(Phase1AvwapSnapshot.data_date == prepared.run_date)
    )}
    assert snapshots["3035.TW"].freshness == "fresh"
    assert snapshots["6488.TWO"].missing_reason == "daily_price_row_missing_for_data_date"
    provider = client.fake_phase1_avwap_provider  # type: ignore[attr-defined]
    assert provider.calls == [
        ("2330.TW", date(2026, 2, 1), date(2026, 6, 1)),
        ("3035.TW", date(2026, 2, 1), date(2026, 6, 1)),
        ("6488.TWO", date(2026, 2, 1), date(2026, 6, 1)),
    ]


def test_avwap_publication_readiness_hides_fetched_reused_missing_and_skipped_pins(
    monkeypatch, daily_radar_db_session: Session,
) -> None:
    import json

    from ai_stock_sentinel.daily_radar.readiness import read_readiness
    from ai_stock_sentinel.phase1_avwap.provider import InsufficientListedHistory

    db = daily_radar_db_session
    day = date(2026, 6, 1)
    private_pins = ("3035.TW", "6488.TWO", "2303.TW")
    db.add(User(id=1, google_sub="owner", email="owner@example.com"))
    db.flush()
    db.add_all(UserWatchlist(user_id=1, symbol=s) for s in ("2330.TW", *private_pins))
    db.add(DailyRadarPreparedRun(run_date=day, market="TW", selected_symbols=["2330.TW"],
                                 universe=[], symbol_count=1))
    db.commit()

    class PartialProvider(FakePhase1AvwapDailyPriceProvider):
        def fetch_history(self, symbol, *, start_date, end_date):
            if symbol == "2303.TW":
                raise InsufficientListedHistory("insufficient_listed_history")
            bars = super().fetch_history(symbol, start_date=start_date, end_date=end_date)
            return bars[:-1] if symbol == "6488.TWO" else bars

    provider = PartialProvider()
    client = _api_client(monkeypatch, db, phase1_avwap_provider=provider)
    try:
        for expected_field in ("fetched_symbols", "reused_symbols"):
            response = client.post(
                "/internal/daily-radar/refresh-avwap", json={"run_date": str(day), "market": "TW"},
                headers={"Authorization": "Bearer test-token"},
            )
            assert response.status_code == 200
            report = read_readiness(db, run_date=day, scope="publication", include_optional_avwap=True)
            assert report["requested_run_date"] == report["effective_run_date"] == str(day)
            step = report["auxiliary"]["refresh-avwap"]
            assert step["status"] == "completed"
            assert step[expected_field] == response.json()[expected_field] == ["2330.TW"]
            assert step["sentinel_symbol_count"] == 3
            assert step["sentinel_missing_count"] == 1
            assert step["sentinel_missing_reason_counts"] == {"daily_price_row_missing_for_data_date": 1}
            report_json = json.dumps(report)
            for symbol in private_pins:
                assert symbol not in response.text
                assert symbol not in report_json
    finally:
        _clear_daily_radar_api_overrides()

    snapshots = {s.symbol: s for s in db.scalars(
        select(Phase1AvwapSnapshot).where(Phase1AvwapSnapshot.data_date == day)
    )}
    assert snapshots["3035.TW"].freshness == "fresh"
    assert [s for s, *_ in provider.calls].count("3035.TW") == 1
    assert snapshots["6488.TWO"].missing_reason == "daily_price_row_missing_for_data_date"
    assert snapshots["2303.TW"].missing_reason == "insufficient_listed_history"


@pytest.mark.parametrize("endpoint", ["refresh-avwap", "run"])
def test_avwap_only_reads_local_bars_for_extra_pins(monkeypatch, daily_radar_db_session, caplog, endpoint):
    from ai_stock_sentinel.daily_radar.repository import get_latest_daily_radar_run
    from ai_stock_sentinel.daily_radar.service import run_daily_radar

    db = daily_radar_db_session
    day = date(2026, 5, 29)
    db.add(User(id=1, google_sub="user-1", email="user@example.com"))
    db.flush()
    db.add_all(UserWatchlist(user_id=1, symbol=s) for s in ("2330.TW", "6488.two"))
    if endpoint == "refresh-avwap":
        db.add(DailyRadarPreparedRun(run_date=day, market="TW", selected_symbols=["2330.TW"],
                                     universe=[], symbol_count=1))
    # Real scoring requires both markets for its turnover calendar. Keep the pin absent.
    for i in range(60):
        bar_day = day - timedelta(days=i + i // 5 * 2)
        _persist_exploration_bar(db, "2330.TW", bar_day)
        _persist_exploration_bar(db, "8299.TWO", bar_day)
    raw = _persist_raw_data(db, record_date=day, technical=_technical_payload("2330.TW", day))
    raw.institutional = {"institutional_flow": {
        "three_party_net_shares": 1_000_000, "consecutive_positive_days": 3,
        "flow_state": "buying", "net_flow_to_avg_volume": 0.5,
    }, "data_dates": {"institutional_flow": str(day)}}
    raw.fundamental = {"margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.1},
                       "data_dates": {"margin": str(day)}}
    db.commit()
    fallback = FakePhase1AvwapDailyPriceProvider()
    provider = ArchiveFirstDailyPriceProvider(db, fallback_provider=fallback, provider_mode="archive_first")
    client = _api_client(monkeypatch, db, phase1_avwap_provider=provider,
                         universe_provider=FakeUniverseProvider(same_day=[
                             InstitutionalLeaderRow("2330.TW", 1, 91.0, actor="foreign", net_buy=1_000_000),
                         ]),
                         background_context_provider=BaselineZeroBackgroundChipContextProvider())
    monkeypatch.setattr(run_router, "run_daily_radar", run_daily_radar)
    try:
        response = client.post(f"/internal/daily-radar/{endpoint}", json={"run_date": str(day), "market": "TW"},
                               headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 200
    assert response.json()["status"] == "completed", response.json().get("errors")
    assert fallback.calls == []
    snapshots = {s.symbol: s for s in db.scalars(select(Phase1AvwapSnapshot))}
    assert snapshots["2330.TW"].freshness == "fresh"
    assert snapshots["6488.TWO"].missing_reason == "daily_price_history_unavailable"
    if endpoint == "refresh-avwap":
        assert response.json()["missing_symbol_reasons"] == {}
        assert "6488.TWO" not in response.text
    else:
        published = get_latest_daily_radar_run(db, market="TW")
        assert published.run_date == day and published.id == response.json()["run_id"]
        assert [candidate.symbol for candidate in published.candidates] == ["2330.TW"]
        assert "missing_count=1" in caplog.text and "daily_price_history_unavailable" in caplog.text
        assert "6488.TWO" not in caplog.text


def test_avwap_pipeline_reports_counts_for_short_stale_and_unsupported_symbols(daily_radar_db_session, caplog):
    db = daily_radar_db_session
    day = date(2026, 6, 1)
    db.add(User(id=1, google_sub="user-1", email="user@example.com"))
    db.flush()
    db.add_all(UserWatchlist(user_id=1, symbol=s) for s in ("6488.TWO", "2454.TW", "2317.TW"))
    for i in range(60):
        _persist_exploration_bar(db, "6488.TWO", day - timedelta(days=i + 1))
        _persist_exploration_bar(db, "2317.TW", day - timedelta(days=i))
        if i < 59:
            _persist_exploration_bar(db, "2454.TW", day - timedelta(days=i))
    db.commit()
    fallback = FakePhase1AvwapDailyPriceProvider()
    with caplog.at_level("INFO", logger=pipeline_support.__name__):
        pipeline_support._refresh_phase1_avwap_for_daily_radar(
            db, symbols=["AAPL"], run_date=day,
            provider=ArchiveFirstDailyPriceProvider(db, fallback_provider=fallback, provider_mode="archive_first"))
    assert fallback.calls == []
    snapshots = {s.symbol: s for s in db.scalars(select(Phase1AvwapSnapshot))}
    assert snapshots["2317.TW"].freshness == "fresh"
    assert all(snapshots[s].missing_reason == "daily_price_history_unavailable" for s in ("6488.TWO", "2454.TW"))
    assert "missing_count=2" in caplog.text and "'daily_price_history_unavailable': 2" in caplog.text
    assert "skipped_count=1" in caplog.text and "'unsupported_phase1_avwap_market': 1" in caplog.text
    assert not any(s in caplog.text for s in ("6488.TWO", "2454.TW", "2317.TW", "AAPL"))


@pytest.mark.parametrize("stage", ["collect_phase1_avwap_refresh", "persist_phase1_avwap_refresh"])
def test_optional_avwap_errors_do_not_log_pin_symbols(monkeypatch, daily_radar_db_session, caplog, stage):
    def fail(*args):
        raise RuntimeError("private symbol 6488.TWO")

    monkeypatch.setattr(pipeline_support, stage, fail)
    pipeline_support._refresh_phase1_avwap_for_daily_radar(
        daily_radar_db_session, symbols=["6488.TWO"], run_date=date(2026, 6, 1),
        provider=FakePhase1AvwapDailyPriceProvider())
    assert "RuntimeError" in caplog.text and "6488.TWO" not in caplog.text


@pytest.mark.parametrize("job", ["refresh-avwap", "repair-avwap-and-rescore"])
def test_avwap_workflow_logs_reason_counts_without_pin_symbols(job):
    import json
    import subprocess
    import yaml

    workflow = yaml.safe_load((Path(__file__).parents[2] / ".github/workflows/daily-radar.yml").read_text())
    script = next(step["run"] for step in workflow["jobs"][job]["steps"] if "run" in step)
    avwap_script = script.split("/internal/daily-radar/refresh-avwap", 1)[-1]
    jq_filter = avwap_script.split("jq -r '", 1)[1].split("'", 1)[0]
    fixture = {
        "missing_symbols": ["6488.TWO", "2454.TW"], "skipped_symbols": ["2317.TW"],
        "missing_symbol_reasons": dict.fromkeys(["6488.TWO", "2454.TW"], "daily_price_history_unavailable"),
        "skipped_symbol_reasons": {"2317.TW": "insufficient_listed_history"},
        "detail": "6488.TWO",
    }
    output = subprocess.run(["jq", "-r", jq_filter], input=json.dumps(fixture),
                            text=True, capture_output=True, check=True).stdout
    assert not any(s in output for s in ("6488.TWO", "2454.TW", "2317.TW"))
    assert 'missing_reason_counts: {"daily_price_history_unavailable":2}' in output
    assert 'skipped_reason_counts: {"insufficient_listed_history":1}' in output


def test_daily_radar_refresh_avwap_endpoint_reports_missing_symbol_reasons(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    provider = MissingPhase1AvwapDailyPriceProvider()
    client = _api_client(monkeypatch, daily_radar_db_session, phase1_avwap_provider=provider)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-avwap",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["missing_symbols"] == ["2330.TW"]
    assert body["missing_symbol_reasons"] == {"2330.TW": "daily_price_row_missing_for_data_date"}
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-avwap"]["missing_symbol_reasons"] == {
        "2330.TW": "daily_price_row_missing_for_data_date"
    }


def test_daily_radar_refresh_lending_reuses_same_day_fresh_cache(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    upsert_shared_background_context(
        daily_radar_db_session,
        symbol="2330.TW",
        context_type="lending",
        applicable_consumers=("daily_radar",),
        source={"domain": "background_context", "provider": "fixture_provider"},
        as_of_date=date(2026, 6, 1),
        freshness="fresh",
        payload={"label": "cached_lending"},
        replay_key="background_context:2330.TW:lending:2026-06-01",
    )
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-lending",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["records_written"] == 0
    assert response.json()["reused_symbols"] == ["2330.TW"]
    provider = client.fake_background_context_provider  # type: ignore[attr-defined]
    assert provider.calls == []
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-lending"]["status"] == "completed"


def test_daily_radar_refresh_lending_rejects_stale_market_dataset(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    class StaleLendingProvider:
        def fetch(
            self,
            *,
            symbols: list[str],
            context_types: list[str],
            run_date: date,
            market: str,
        ) -> list[BackgroundContextPayload]:
            return [
                BackgroundContextPayload(
                    symbol=symbol,
                    context_type="lending",
                    applicable_consumers=("daily_radar",),
                    source={"provider": "official"},
                    as_of_date=date(2026, 5, 29),
                    freshness="stale",
                    payload={"data_dates": ["2026-05-29"]},
                    missing_reason="source_stale",
                    replay_key=f"background_context:{symbol}:lending:2026-05-29",
                )
                for symbol in symbols
            ]

    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        background_context_provider=StaleLendingProvider(),  # type: ignore[arg-type]
    )

    try:
        refreshed = client.post(
            "/internal/daily-radar/refresh-lending",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
        scoring = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "failed"
    assert refreshed.json()["missing_symbols"] == ["2330.TW"]
    assert refreshed.json()["missing_symbol_reasons"] == {"2330.TW": "source_stale"}
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-lending"]["status"] == "failed"
    assert scoring.status_code == 409
    assert scoring.json()["detail"]["incomplete_steps"] == ["refresh-lending"]


def test_daily_radar_refresh_full_margin_rejects_incomplete_same_day_payload(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    class IncompleteMarginProvider:
        def fetch(
            self,
            *,
            symbols: list[str],
            context_types: list[str],
            run_date: date,
            market: str,
        ) -> list[BackgroundContextPayload]:
            return [
                BackgroundContextPayload(
                    symbol=symbol,
                    context_type="full_margin",
                    applicable_consumers=("daily_radar",),
                    source={"provider": "fallback"},
                    as_of_date=run_date,
                    freshness="fresh",
                    payload={"margin_balance_delta_pct": None},
                    missing_reason=None,
                    replay_key=f"background_context:{symbol}:full_margin:{run_date.isoformat()}",
                )
                for symbol in symbols
            ]

    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        background_context_provider=IncompleteMarginProvider(),  # type: ignore[arg-type]
    )

    try:
        refreshed = client.post(
            "/internal/daily-radar/refresh-full-margin",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
        scoring = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "failed"
    assert refreshed.json()["missing_symbol_reasons"] == {
        "2330.TW": "context_payload_incomplete"
    }
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-full-margin"]["status"] == "failed"
    cached = daily_radar_db_session.scalar(
        select(SharedBackgroundContext).where(
            SharedBackgroundContext.symbol == "2330.TW",
            SharedBackgroundContext.context_type == "full_margin",
        )
    )
    assert cached is not None
    assert cached.freshness == "missing"
    assert cached.missing_reason == "context_payload_incomplete"
    assert cached.payload == {}
    assert scoring.status_code == 409
    assert scoring.json()["detail"]["incomplete_steps"] == ["refresh-full-margin"]


def test_managed_raw_fetch_does_not_hold_a_read_transaction(monkeypatch, daily_radar_db_session):
    session = daily_radar_db_session
    session.add(StockAnalysisCache(symbol="2330.TW", record_date=date(2026, 6, 1),
                                   analysis_type="general", analysis_is_final=True))
    session.commit()
    class Fetcher(FakeBatchTechnicalFetcher):
        def fetch(self, symbols, *, run_date):
            assert not session.in_transaction()
            return super().fetch(symbols, run_date=run_date)
    client = _api_client(monkeypatch, session, technical_fetcher=Fetcher())
    try:
        response = client.post("/internal/daily-radar/refresh-managed-raw-data",
            json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.json()["status"] == "completed"
    assert response.json()["records_written"] == 1
    assert response.json()["missing_record_count"] == 0


@pytest.mark.parametrize("mode", ["official_first", "official_only"])
def test_ohlcv_official_market_fetch_does_not_hold_transaction(monkeypatch, daily_radar_db_session, mode):
    session = daily_radar_db_session
    session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 1), market="TW",
        selected_symbols=["2330.TW"], universe=[], symbol_count=1))
    session.commit()
    calls = []
    class MarketProvider:
        def fetch_market(self, *, market, trade_date):
            assert not session.in_transaction()
            calls.append((market, trade_date))
            return []
    monkeypatch.setenv("DAILY_RADAR_TW_OHLCV_PROVIDER_MODE", mode)
    client = _api_client(monkeypatch, session)
    api.app.dependency_overrides[dependencies.get_taiwan_market_bar_provider] = lambda: MarketProvider()
    try:
        response = client.post("/internal/daily-radar/refresh-ohlcv",
            json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
    finally:
        api.app.dependency_overrides.pop(dependencies.get_taiwan_market_bar_provider, None)
        _clear_daily_radar_api_overrides()
    assert response.json()["status"] == "completed"
    assert calls == [("TW", date(2026, 6, 1)), ("TWO", date(2026, 6, 1))]


def test_ohlcv_fetch_releases_read_transaction_and_survives_lost_idle_connection(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'refresh.db'}", pool_pre_ping=True,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 1), market="TW",
            selected_symbols=["2330.TW"], universe=[], symbol_count=1))
        session.commit()
        old_connection = session.connection().connection.driver_connection

        class Fetcher(FakeBatchTechnicalFetcher):
            def fetch(self, symbols, *, run_date):
                assert not session.in_transaction(), "network I/O must not retain a DB transaction"
                old_connection.close()  # Simulate the connection disappearing during HTTP I/O.
                return super().fetch(symbols, run_date=run_date)

        client = _api_client(monkeypatch, session, technical_fetcher=Fetcher())
        try:
            response = client.post("/internal/daily-radar/refresh-ohlcv",
                json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
        finally:
            _clear_daily_radar_api_overrides()
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        assert session.scalar(select(StockRawData)).raw_data_is_final is True
        assert session.scalar(select(DailyRadarPreparedRun)).step_statuses["refresh-ohlcv"]["status"] == "completed"
    engine.dispose()


@pytest.mark.parametrize("changed_field", ["selected_symbols", "universe"])
def test_ohlcv_rejects_inputs_changed_during_fetch(monkeypatch, daily_radar_db_session, changed_field):
    session = daily_radar_db_session
    prepared = DailyRadarPreparedRun(run_date=date(2026, 6, 1), market="TW",
        selected_symbols=["2330.TW"], universe=[], symbol_count=1)
    session.add(prepared)
    session.commit()

    class Fetcher(FakeBatchTechnicalFetcher):
        def fetch(self, symbols, *, run_date):
            with Session(session.get_bind()) as concurrent:
                row = concurrent.scalar(select(DailyRadarPreparedRun))
                setattr(row, changed_field, ["2454.TW"] if changed_field == "selected_symbols"
                        else [{"symbol": "2330.TW", "tracks": ["changed"]}])
                concurrent.commit()
            return super().fetch(symbols, run_date=run_date)

    client = _api_client(monkeypatch, session, technical_fetcher=Fetcher())
    try:
        response = client.post("/internal/daily-radar/refresh-ohlcv",
            json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "daily_radar_prepared_run_changed"
    assert session.scalar(select(StockRawData)) is None
    session.refresh(prepared)
    assert "refresh-ohlcv" not in (prepared.step_statuses or {})


def test_ohlcv_rolls_back_raw_rows_when_step_persistence_fails(monkeypatch, daily_radar_db_session):
    from ai_stock_sentinel.daily_radar import refresh_router
    session = daily_radar_db_session
    session.add(DailyRadarPreparedRun(run_date=date(2026, 6, 1), market="TW",
        selected_symbols=["2330.TW"], universe=[], symbol_count=1))
    session.commit()
    def fail(*args, **kwargs):
        raise RuntimeError("step persistence failed")
    monkeypatch.setattr(refresh_router, "update_daily_radar_prepared_step_status", fail)
    client = _api_client(monkeypatch, session, raise_server_exceptions=False)
    try:
        response = client.post("/internal/daily-radar/refresh-ohlcv",
            json={"run_date": "2026-06-01"}, headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 500
    assert session.scalar(select(StockRawData)) is None


def test_daily_radar_refresh_ohlcv_updates_prepared_universe_technical_tracks(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    daily_radar_db_session.refresh(prepared)
    assert "price_volume" in prepared.universe[0]["tracks"]
    assert prepared.universe[0]["track_metrics"]["price_volume"]["matched"] is True
    assert prepared.step_statuses["refresh-ohlcv"]["status"] == "completed"


@pytest.mark.parametrize("diagnostic_source", ["fetcher", "stored"])
def test_refresh_ohlcv_preserves_successful_recovery_diagnostics(
    monkeypatch, daily_radar_db_session: Session, diagnostic_source,
) -> None:
    run_date = date(2026, 10, 20)
    prepared = DailyRadarPreparedRun(run_date=run_date, market="TW", selected_symbols=["2330.TW"],
                                     universe=[], symbol_count=1)
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    diagnostic = {"requested_run_date": run_date.isoformat(), "actual_data_date": run_date.isoformat(),
                  "attempts": [{"stage": "raw_adjustment", "reason": "accepted"}]}
    payload = _technical_payload("2330.TW", run_date)
    payload["refresh_diagnostics"] = diagnostic
    fetcher = FakeBatchTechnicalFetcher({"2330.TW": payload})
    if diagnostic_source == "fetcher":
        fetcher.diagnostics = {"2330.TW": diagnostic}
    client = _api_client(monkeypatch, daily_radar_db_session, technical_fetcher=fetcher)
    try:
        response = client.post("/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["missing_symbols"] == []
    detail = response.json()["symbol_diagnostics"]["2330.TW"]
    assert detail["attempts"] == diagnostic["attempts"]
    assert detail["actual_data_date"] == run_date.isoformat()
    assert detail["is_final"] is True
    assert detail["missing_fields"] == []
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-ohlcv"]["symbol_diagnostics"] == response.json()["symbol_diagnostics"]


def test_daily_radar_refresh_ohlcv_fails_when_provider_data_still_lags_run_date(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    stale_payload = _technical_payload("2330.TW", run_date - timedelta(days=1))
    fetcher = FakeBatchTechnicalFetcher({"2330.TW": stale_payload})
    client = _api_client(monkeypatch, daily_radar_db_session, technical_fetcher=fetcher)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["missing_symbols"] == ["2330.TW"]
    assert response.json()["missing_symbol_reasons"] == {
        "2330.TW": "technical_data_dates_not_run_date"
    }
    diagnostic = response.json()["symbol_diagnostics"]["2330.TW"]
    assert diagnostic["requested_run_date"] == run_date.isoformat()
    assert diagnostic["data_dates"]["ohlcv"] == (run_date-timedelta(days=1)).isoformat()
    assert diagnostic["is_final"] is False
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-ohlcv"]["status"] == "failed"
    assert prepared.step_statuses["refresh-ohlcv"]["symbol_diagnostics"] == response.json()["symbol_diagnostics"]


def test_current_short_history_reaches_prefilter_without_blocking_healthy_symbols(
    monkeypatch, daily_radar_db_session: Session,
) -> None:
    from ai_stock_sentinel.daily_radar.raw_data import _build_technical_payload
    from ai_stock_sentinel.daily_radar.service import run_daily_radar
    from tests.test_daily_radar_raw_data import _recovery_frame

    run_date = date(2026, 9, 15)
    prepared = DailyRadarPreparedRun(
        run_date=run_date, market='TW', selected_symbols=['2330.TW', '3718.TWO'],
        universe=[], symbol_count=2, market_context={'regime': 'bullish'},
        step_statuses={step: {'status': 'completed'}
                       for step in dependencies.DAILY_RADAR_REQUIRED_REFRESH_STEPS},
    )
    prepared.step_statuses["market-session"] = {"status":"open","market":"TW","run_date":str(run_date),"provider":"twse","dataset":"MI_INDEX"}
    daily_radar_db_session.add(prepared)
    for symbol in prepared.selected_symbols:
        _seed_current_margin(daily_radar_db_session, run_date,
                             {"latest_margin_balance": 100, "margin_balance_delta_pct": 1.0}, symbol)
    daily_radar_db_session.commit()
    short = _build_technical_payload('3718.TWO', _recovery_frame(periods=9), run_date=run_date)
    client = _api_client(monkeypatch, daily_radar_db_session,
                        technical_fetcher=FakeBatchTechnicalFetcher({'3718.TWO': short}))
    monkeypatch.setattr(run_router, 'run_daily_radar', run_daily_radar)
    try:
        response = client.post('/internal/daily-radar/refresh-ohlcv',
            json={'run_date': run_date.isoformat()}, headers={'Authorization': 'Bearer test-token'})
        assert response.status_code == 200
        assert response.json()['status'] == 'completed'
        assert response.json()['missing_symbols'] == []
        assert response.json()['skipped_symbol_reasons'] == {'3718.TWO': 'insufficient_technical_history'}
        healthy = daily_radar_db_session.scalar(select(StockRawData).where(
            StockRawData.symbol == '2330.TW', StockRawData.record_date == run_date))
        healthy.institutional = {'institutional_flow': {
            'three_party_net_shares': 1_000_000, 'consecutive_positive_days': 3,
            'flow_state': 'buying', 'net_flow_to_avg_volume': 0.5,
        }, 'data_dates': {'institutional_flow': run_date.isoformat()}}
        healthy.fundamental = {'margin': {'margin_delta_pct': 1.0, 'margin_to_volume': 0.1},
                               'data_dates': {'margin': run_date.isoformat()}}
        daily_radar_db_session.commit()
        scoring = client.post('/internal/daily-radar/run-scoring',
            json={'run_date': run_date.isoformat()}, headers={'Authorization': 'Bearer test-token'})
        assert scoring.status_code == 200
        assert not daily_radar_db_session.scalars(select(DailyRadarCandidate).where(
            DailyRadarCandidate.symbol == '3718.TWO')).all()
        run = daily_radar_db_session.get(DailyRadarRun, scoring.json()['run_id'])
        assert daily_radar_db_session.scalars(select(DailyRadarCandidate).where(
            DailyRadarCandidate.run_id == run.id, DailyRadarCandidate.symbol == '2330.TW')).all()
        assert any(error.get('symbol') == '3718.TWO' for error in run.errors)
        assert prepared.selected_symbols == ['2330.TW', '3718.TWO']
    finally:
        _clear_daily_radar_api_overrides()


def test_daily_radar_refresh_ohlcv_refetches_existing_final_row_with_stale_dates(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    stale_row = _persist_raw_data(
        daily_radar_db_session,
        record_date=run_date,
        technical=_technical_payload("2330.TW", run_date - timedelta(days=1)),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    fetcher = FakeBatchTechnicalFetcher()
    client = _api_client(monkeypatch, daily_radar_db_session, technical_fetcher=fetcher)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert fetcher.calls == [(["2330.TW"], run_date)]
    daily_radar_db_session.refresh(stale_row)
    assert stale_row.technical["data_dates"] == {
        "ohlcv": run_date.isoformat(),
        "technical_indicators": run_date.isoformat(),
        "technical_profile": run_date.isoformat(),
    }


def test_daily_radar_refresh_ohlcv_does_not_infer_missing_provider_dates(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    undated_payload = _technical_payload("2330.TW", run_date)
    undated_payload.pop("data_dates")
    fetcher = FakeBatchTechnicalFetcher({"2330.TW": undated_payload})
    client = _api_client(monkeypatch, daily_radar_db_session, technical_fetcher=fetcher)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["missing_symbol_reasons"] == {
        "2330.TW": "technical_record_missing_or_incomplete"
    }


def test_daily_radar_repair_workflow_refreshes_ohlcv_before_avwap_scoring_and_managed_data() -> None:
    workflow = (
        Path(__file__).parents[2] / ".github" / "workflows" / "daily-radar.yml"
    ).read_text(encoding="utf-8")
    refresh_ohlcv_job = workflow.split("  refresh-ohlcv:", 1)[1].split(
        "  refresh-managed-raw-data:", 1
    )[0]
    repair_job = workflow.split("  repair-avwap-and-rescore:", 1)[1]
    managed_repair_block = repair_job.split('managed_response_file="$(mktemp)"', 1)[1]

    assert "missing_symbols_count" in refresh_ohlcv_job
    assert "missing_symbol_reasons" in refresh_ohlcv_job
    assert repair_job.index("/internal/daily-radar/refresh-ohlcv") < repair_job.index(
        "/internal/daily-radar/refresh-avwap"
    )
    assert repair_job.index("/internal/daily-radar/refresh-avwap") < repair_job.index(
        "/internal/daily-radar/run-scoring"
    )
    assert repair_job.index("/internal/daily-radar/run-scoring") < repair_job.index(
        "/internal/daily-radar/refresh-managed-raw-data"
    )
    assert "managed_repair_completed=true" in repair_job
    assert 'if [[ "$managed_repair_completed" != "true" ]]' in repair_job
    assert "target_symbol_count" in repair_job
    assert "missing_record_count" in repair_job
    assert '.status == "completed" and .missing_record_count == 0' in repair_job
    assert "missing_symbols" not in managed_repair_block
    assert "selected_symbols" not in managed_repair_block
    assert ".symbol" not in managed_repair_block
    assert repair_job.index('if [[ ! "$ohlcv_http_status"') < repair_job.index(
        "jq --raw-output '"
    )


@pytest.mark.parametrize('failed_step,failure_kind,exit_code,completed,notifiable', [
    ('', '', 0, True, True),
    ('refresh-full-margin', 'payload', 1, False, False),
    ('refresh-ohlcv', 'payload', 1, False, False),
    ('refresh-avwap', 'http', 1, True, True),
    ('run-scoring', 'http', 1, False, False),
    ('run-scoring', 'stale', 0, True, False),
    ('run-scoring', 'wrong_date', 0, True, False),
    ('run-scoring', 'wrong_market', 0, True, False),
    ('refresh-ohlcv', 'transport', 1, False, False),
    ('refresh-managed-raw-data', 'payload', 1, True, True),
    ('validation', 'payload', 0, True, True),
])
def test_repair_shell_recovers_independent_steps_and_preserves_failure(
    tmp_path, failed_step, failure_kind, exit_code, completed, notifiable,
):
    import os
    import json
    import subprocess
    import textwrap
    from types import SimpleNamespace
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[2] / '.github/workflows/daily-radar.yml').read_text())
    steps = workflow['jobs']['repair-avwap-and-rescore']['steps']
    repair = next(step for step in steps if 'run' in step)
    script = repair['run']
    # 執行真正的 workflow shell；所有 HTTP 都在本機替換，無憑證與網路存取。
    mock_curl = r'''
curl() {
    local endpoint="" output="" step="" status=completed http=200
    local day=2026-09-15 market_field=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -o) output="$2"; shift 2 ;;
            -X) endpoint="$3"; shift 3 ;;
            *) shift ;;
        esac
    done
    step="${endpoint##*/}"
    printf '%s\n' "$step" >> "$CALL_LOG"
    if [[ "$step" == "$FAILED_STEP" ]]; then
        case "$FAILURE_KIND" in
            payload) status=failed ;;
            http) http=503 ;;
            transport) return 7 ;;
            stale) status=stale_data ;;
            wrong_date) day=2026-09-14 ;;
            wrong_market) market_field=',"market":"US"' ;;
        esac
    fi
    printf '{"status":"%s","run_date":"%s","missing_record_count":0%s}' "$status" "$day" "$market_field" > "$output"
    printf '%s' "$http"
}
'''
    output = tmp_path / 'outputs'
    output.touch()
    env = {**os.environ, 'ZEABUR_BACKEND_URL': 'https://backend.invalid', 'GITHUB_OUTPUT': str(output),
           'DAILY_RADAR_INTERNAL_TOKEN': 'test-only', 'DAILY_RADAR_RUN_DATE': '2026-09-15',
           'CALL_LOG': str(tmp_path / 'calls'), 'FAILED_STEP': failed_step,
           'FAILURE_KIND': failure_kind, 'TMPDIR': str(tmp_path), 'RUNNER_TEMP': str(tmp_path)}
    result = subprocess.run(['bash', '-c', textwrap.dedent(mock_curl) + '\npython() { printf \"validation\\n\" >> \"$CALL_LOG\"; [[ "$FAILED_STEP" != "validation" ]]; }\n' + script],
                            env=env, capture_output=True, text=True, timeout=10)
    calls = (tmp_path / 'calls').read_text().splitlines()
    expected = ['refresh-full-margin', 'refresh-ohlcv', 'refresh-avwap']
    if failed_step not in {'refresh-full-margin', 'refresh-ohlcv'}:
        expected.append('run-scoring')
    expected.append('refresh-managed-raw-data')
    assert calls == expected, result.stdout + result.stderr
    assert result.returncode == exit_code, result.stdout + result.stderr
    outputs = output.read_text().splitlines()
    assert ('scoring_repair_completed=true' in outputs) == completed
    assert ('scoring_repair_notifiable=true' in outputs) == notifiable
    assert repair['id'] == 'repair'
    notify = next(step for step in steps if step.get('name') == 'Notify Discord after repair scoring')
    assert notify['if'] == "always() && steps.repair.outputs.scoring_repair_notifiable == 'true'"


def test_daily_radar_refresh_managed_raw_data_covers_recent_analysis_without_exposing_symbols(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    daily_radar_db_session.add_all(
        [
            prepared,
            UserPortfolio(
                symbol="2330.TW",
                entry_price=100,
                quantity=1,
                entry_date=date(2026, 5, 1),
                is_active=True,
            ),
            StockAnalysisCache(
                symbol="2454.TW",
                record_date=run_date,
                analysis_type="general",
                analysis_is_final=True,
            ),
        ]
    )
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-managed-raw-data",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
        repeated = client.post(
            "/internal/daily-radar/refresh-managed-raw-data",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": "completed",
        "step": "refresh-managed-raw-data",
        "run_date": run_date.isoformat(),
        "market": "TW",
        "target_symbol_count": 1,
        "active_symbol_count": 0,
        "recent_analysis_symbol_count": 1,
        "overlap_symbol_count": 0,
        "selected_overlap_count": 0,
        "reused_record_count": 0,
        "records_written": 1,
        "missing_record_count": 0,
        "deferred_recent_symbol_count": 0,
        "error_codes": [],
    }
    assert "2330" not in response.text
    assert "2454" not in response.text
    assert repeated.json()["reused_record_count"] == 1
    assert repeated.json()["records_written"] == 0
    assert len(client.fake_technical_fetcher.calls) == 1  # type: ignore[attr-defined]
    rows = daily_radar_db_session.scalars(
        select(StockRawData).where(StockRawData.record_date == run_date)
    ).all()
    assert {row.symbol for row in rows} == {"2454.TW"}
    assert all(row.raw_data_is_final for row in rows)
    assert all(row.fundamental["industry"] == "半導體業" for row in rows)
    daily_radar_db_session.refresh(prepared)
    managed_status = prepared.step_statuses["refresh-managed-raw-data"]
    assert managed_status["status"] == "completed"
    assert managed_status["required_for_scoring"] is False
    assert "2330" not in str(managed_status)
    assert "2454" not in str(managed_status)
    assert prepared.selected_symbols == ["2330.TW"]


def test_daily_radar_refresh_managed_raw_data_failure_is_privacy_safe_and_optional(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
    )
    daily_radar_db_session.add_all(
        [
            prepared,
            StockAnalysisCache(symbol="2454.TW", record_date=run_date, analysis_type="general", analysis_is_final=True),
        ]
    )
    daily_radar_db_session.commit()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        technical_fetcher=EmptyBatchTechnicalFetcher(),
    )

    try:
        response = client.post(
            "/internal/daily-radar/refresh-managed-raw-data",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
        unsupported_market = client.post(
            "/internal/daily-radar/refresh-managed-raw-data",
            json={"run_date": run_date.isoformat(), "market": "US"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["missing_record_count"] == 1
    assert response.json()["error_codes"] == ["managed_raw_data_incomplete"]
    assert "2454" not in response.text
    assert unsupported_market.status_code == 422
    daily_radar_db_session.refresh(prepared)
    assert prepared.step_statuses["refresh-managed-raw-data"]["status"] == "failed"
    assert (
        "refresh-managed-raw-data"
        not in dependencies.DAILY_RADAR_REQUIRED_REFRESH_STEPS
    )


def test_daily_radar_refresh_ohlcv_projects_fresh_full_margin_cache_into_raw_rows(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    daily_radar_db_session.add(prepared)
    upsert_shared_background_context(
        daily_radar_db_session,
        symbol="2330.TW",
        context_type="full_margin",
        applicable_consumers=("daily_radar",),
        source={"domain": "background_context", "provider": "fixture_provider"},
        as_of_date=run_date,
        freshness="fresh",
        payload={
            "latest_margin_balance": 1_200,
            "latest_short_balance": 80,
            "margin_balance_delta": 200,
            "margin_balance_delta_pct": 2.0,
            "short_balance_delta": 30,
            "short_balance_delta_pct": 0.5,
        },
        replay_key="background_context:2330.TW:full_margin:2026-06-01",
    )
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    row = daily_radar_db_session.query(StockRawData).filter_by(symbol="2330.TW", record_date=run_date).one()
    assert row.fundamental["margin"]["margin_delta_pct"] == 2.0
    assert row.fundamental["margin"]["margin_to_volume"] == 0.3
    assert row.fundamental["data_dates"]["margin"] == run_date.isoformat()


def test_daily_radar_refresh_ohlcv_preserves_margin_without_fresh_full_margin_context(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    prepared = DailyRadarPreparedRun(
        run_date=run_date,
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            }
        ],
        symbol_count=1,
    )
    row = _persist_raw_data(
        daily_radar_db_session,
        record_date=run_date,
        technical=_technical_payload("2330.TW", run_date),
    )
    row.fundamental = {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": run_date.isoformat()},
    }
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": run_date.isoformat(), "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    daily_radar_db_session.refresh(row)
    assert row.fundamental == {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": run_date.isoformat()},
    }


def test_daily_radar_refresh_ohlcv_prunes_unsupported_prepared_symbols(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW", "0050.TW", "07652U.TW"],
        universe=[
            {
                "symbol": "2330.TW",
                "rank": 1,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 91.0}},
            },
            {
                "symbol": "0050.TW",
                "rank": 2,
                "primary_track": "same_day_institutional",
                "tracks": ["same_day_institutional"],
                "track_metrics": {"same_day_institutional": {"score": 85.0}},
            },
            {
                "symbol": "07652U.TW",
                "rank": 3,
                "primary_track": "recent_accumulation",
                "tracks": ["recent_accumulation"],
                "track_metrics": {"recent_accumulation": {"score": 80.0}},
            },
        ],
        symbol_count=3,
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    fetcher = FakeBatchTechnicalFetcher()
    client = _api_client(monkeypatch, daily_radar_db_session, technical_fetcher=fetcher)

    try:
        response = client.post(
            "/internal/daily-radar/refresh-ohlcv",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["skipped_symbol_reasons"] == {
        "0050.TW": "unsupported_daily_radar_symbol",
        "07652U.TW": "unsupported_daily_radar_symbol",
    }
    assert fetcher.calls == [(["2330.TW"], date(2026, 6, 1))]
    daily_radar_db_session.refresh(prepared)
    assert prepared.selected_symbols == ["2330.TW"]
    assert prepared.symbol_count == 1
    assert [entry["symbol"] for entry in prepared.universe] == ["2330.TW"]
    assert prepared.step_statuses["refresh-ohlcv"]["status"] == "completed"
    assert prepared.step_statuses["refresh-ohlcv"]["skipped_symbol_reasons"] == {
        "0050.TW": "unsupported_daily_radar_symbol",
        "07652U.TW": "unsupported_daily_radar_symbol"
    }


def test_daily_radar_run_scoring_requires_completed_refresh_steps(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        market_context=_market_context(),
        step_statuses={
            "refresh-avwap": {"status": "completed"},
            "refresh-market-context": {"status": "completed"},
            "market-session": {"status":"open","market":"TW","run_date":"2026-06-01","provider":"twse","dataset":"MI_INDEX"},
        },
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "daily_radar_refresh_steps_incomplete"
    assert detail["incomplete_steps"] == [
        "refresh-institutional-flows",
        "refresh-lending",
        "refresh-full-margin",
        "refresh-ohlcv",
    ]


def _seed_current_margin(db, day, payload, symbol="2330.TW"):
    upsert_shared_background_context(db, symbol=symbol, context_type="full_margin",
        applicable_consumers=("daily_radar",), source={"provider": "fixture"},
        as_of_date=day, freshness="fresh", payload=payload, replay_key=f"margin:{symbol}:{day}")


@pytest.mark.parametrize("current_margin", [True, False])
def test_daily_radar_run_scoring_allows_failed_optional_avwap_step(
    monkeypatch, current_margin,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=date(2026, 6, 1),
        technical=_technical_payload("2330.TW", date(2026, 6, 1)),
    )
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        market_context=_market_context(),
        step_statuses={
            "refresh-institutional-flows": {"status": "completed"},
            "refresh-avwap": {
                "status": "failed",
                "missing_symbols": ["2330.TW"],
                "missing_symbol_reasons": {"2330.TW": "daily_price_row_missing_for_data_date"},
            },
            "refresh-lending": {"status": "completed"},
            "refresh-full-margin": {"status": "completed"},
            "refresh-ohlcv": {"status": "completed"},
            "refresh-market-context": {"status": "completed"},
            "market-session": {"status":"open","market":"TW","run_date":"2026-06-01","provider":"twse","dataset":"MI_INDEX"},
        },
    )
    if current_margin:
        _seed_current_margin(daily_radar_db_session, prepared.run_date,
                             {"latest_margin_balance": 42, "margin_balance_delta_pct": 0.5})
    else:
        _seed_current_margin(daily_radar_db_session, prepared.run_date, {
            "applicability": "not_applicable", "eligibility": {
                "source_url": "https://www.twse.com.tw/exchangeReport/TWT93U", "symbol": "2330.TW",
                "reason": "official_credit_trading_ineligible", "credit_status": "Y",
                "report_date": str(prepared.run_date), "evaluated_for": str(prepared.run_date)}})
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    if not current_margin:
        assert response.status_code == 409
        assert response.json()["detail"]["missing_symbols_by_step"] == {"refresh-full-margin": ["2330.TW"]}
        assert response.json()["detail"]["missing_symbol_reasons"]["refresh-full-margin"]["2330.TW"] == (
            "twse_margin_eligibility_requires_recheck")
        return
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    assert captured["records"][0]["margin"]["margin_balance"] == 42


def test_daily_radar_scoring_attaches_prepared_discovery_audit(monkeypatch, daily_radar_db_session: Session) -> None:
    day = date(2026, 6, 1)
    _persist_raw_data(daily_radar_db_session, symbol="2330.TW", record_date=day,
                      technical=_technical_payload("2330.TW", day))
    audit = {"run_date": str(day), "scanned_symbol_count": 1800,
             "eligible_symbol_count": 100, "discovered_symbol_count": 40}
    steps = {step: {"status": "completed"} for step in (
        "refresh-institutional-flows", "refresh-lending", "refresh-full-margin", "refresh-ohlcv", "refresh-market-context",
    )}
    steps["market-session"] = {"status":"open","market":"TW","run_date":str(day),"provider":"twse","dataset":"MI_INDEX"}
    steps["prepare-universe"] = {"status": "completed", "market_exploration": audit}
    _seed_current_margin(daily_radar_db_session, day, {"margin_balance_delta_pct": 0})
    daily_radar_db_session.add(DailyRadarPreparedRun(
        run_date=day, market="TW", selected_symbols=["2330.TW"], universe=[], symbol_count=1,
        market_context=_market_context(), step_statuses=steps,
    ))
    daily_radar_db_session.commit()
    run = _daily_radar_run(run_date=day)
    run.candidates = [SimpleNamespace(symbol="2330.TW", input_snapshot={})]
    client = _api_client(monkeypatch, daily_radar_db_session, run=run)
    try:
        response = client.post("/internal/daily-radar/run-scoring", json={"run_date": str(day), "market": "TW"},
                               headers={"Authorization": "Bearer test-token"})
    finally:
        _clear_daily_radar_api_overrides()
    assert response.status_code == 200
    assert run.candidates[0].input_snapshot["pool_discovery_summary"]["scanned_symbol_count"] == 1800


def test_daily_radar_run_scoring_rejects_incomplete_selected_rows(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=date(2026, 6, 1),
        technical={"name": "2330.TW", "ohlcv": {}, "indicators": {}},
    )
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        market_context=_market_context(),
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "daily_radar_raw_data_incomplete",
        "run_date": "2026-06-01",
        "missing_symbols": ["2330.TW"],
    }
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]


def test_daily_radar_run_scoring_rejects_empty_selected_universe(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=[],
        universe=[],
        symbol_count=0,
        market_context=_market_context(),
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "daily_radar_selected_universe_empty",
        "run_date": "2026-06-01",
    }
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]


def test_daily_radar_run_scoring_requires_prepared_market_context(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    prepared = DailyRadarPreparedRun(
        run_date=date(2026, 6, 1),
        market="TW",
        selected_symbols=["2330.TW"],
        universe=[],
        symbol_count=1,
        step_statuses=_completed_segmented_step_statuses(),
    )
    daily_radar_db_session.add(prepared)
    daily_radar_db_session.commit()
    client = _api_client(monkeypatch, daily_radar_db_session)

    try:
        response = client.post(
            "/internal/daily-radar/run-scoring",
            json={"run_date": "2026-06-01", "market": "TW"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert "market context is not prepared" in response.json()["detail"]


def test_daily_radar_run_endpoint_rejects_missing_token_on_real_route(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = TestClient(api.app).post("/internal/daily-radar/run")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_daily_radar_chip_context_update_endpoint_requires_internal_auth(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    response = TestClient(api.app).post("/internal/daily-radar/chip-context/update")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_daily_radar_chip_context_update_endpoint_writes_cache_records(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    provider = FakeBackgroundChipContextProvider()
    monkeypatch.setattr(dependencies, "_backend_today", lambda: date(2026, 6, 2))
    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_background_chip_context_provider] = lambda: provider

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/chip-context/update",
            json={
                "run_date": "2026-06-02",
                "market": "TW",
                "symbols": ["2330.TW", "2330.TW", "2454.TW"],
                "context_types": ["weekly_major_holders", "lending"],
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": "completed",
        "run_date": "2026-06-02",
        "market": "TW",
        "symbol_count": 2,
        "context_types": ["weekly_major_holders", "lending"],
        "records_written": 4,
        "errors": [],
    }
    assert provider.calls == [
        {
            "symbols": ["2330.TW", "2454.TW"],
            "context_types": ["weekly_major_holders", "lending"],
            "run_date": date(2026, 6, 2),
            "market": "TW",
        }
    ]
    rows = daily_radar_db_session.query(SharedBackgroundContext).all()
    assert {(row.symbol, row.context_type, row.freshness) for row in rows} == {
        ("2330.TW", "weekly_major_holders", "fresh"),
        ("2330.TW", "lending", "fresh"),
        ("2454.TW", "weekly_major_holders", "fresh"),
        ("2454.TW", "lending", "fresh"),
    }


def test_daily_radar_weekly_chip_context_update_uses_latest_candidates_only_when_symbols_omitted(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    provider = FakeBackgroundChipContextProvider()
    user = User(google_sub="user-1", email="user@example.com", name="User")
    other_user = User(google_sub="user-2", email="other@example.com", name="Other")
    daily_radar_db_session.add_all([user, other_user])
    daily_radar_db_session.flush()
    daily_radar_db_session.add_all(
        [
            UserPortfolio(
                user_id=user.id,
                symbol="2330.TW",
                entry_price=Decimal("900.00"),
                quantity=1,
                entry_date=date(2026, 6, 1),
                is_active=True,
            ),
            UserPortfolio(
                user_id=other_user.id,
                symbol="2303.TW",
                entry_price=Decimal("50.00"),
                quantity=1,
                entry_date=date(2026, 6, 1),
                is_active=True,
            ),
            UserPortfolio(
                user_id=user.id,
                symbol="9999.TW",
                entry_price=Decimal("10.00"),
                quantity=1,
                entry_date=date(2026, 1, 1),
                is_active=False,
            ),
            UserWatchlist(user_id=user.id, symbol="2454.TW", sort_order=1),
            UserWatchlist(user_id=other_user.id, symbol="2330.TW", sort_order=1),
        ]
    )
    run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 2))
    _persist_daily_radar_candidate(daily_radar_db_session, run, symbol="2317.TW", score=88)
    _persist_daily_radar_candidate(daily_radar_db_session, run, symbol="2330.TW", score=86)
    daily_radar_db_session.commit()

    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_background_chip_context_provider] = lambda: provider

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/chip-context/update",
            json={
                "run_date": "2026-06-02",
                "market": "TW",
                "context_types": ["weekly_major_holders"],
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": "completed",
        "run_date": "2026-06-02",
        "market": "TW",
        "symbol_count": 2,
        "context_types": ["weekly_major_holders"],
        "records_written": 2,
        "errors": [],
    }
    assert provider.calls == [
        {
            "symbols": ["2317.TW", "2330.TW"],
            "context_types": ["weekly_major_holders"],
            "run_date": date(2026, 6, 2),
            "market": "TW",
        }
    ]
    rows = daily_radar_db_session.query(SharedBackgroundContext).all()
    assert {row.symbol for row in rows} == {"2317.TW", "2330.TW"}
    for row in rows:
        assert row.context_type == "weekly_major_holders"
        assert row.payload == {"label": "weekly_major_holders_fixture"}
        assert "user_id" not in row.payload
        assert "quantity" not in row.payload
        assert "entry_price" not in row.payload


def test_daily_radar_chip_context_update_keeps_daily_contexts_on_latest_candidates_when_context_types_default(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    provider = FakeBackgroundChipContextProvider()
    user = User(google_sub="user-1", email="user@example.com", name="User")
    daily_radar_db_session.add(user)
    daily_radar_db_session.flush()
    daily_radar_db_session.add_all(
        [
            UserPortfolio(
                user_id=user.id,
                symbol="2330.TW",
                entry_price=Decimal("900.00"),
                quantity=1,
                entry_date=date(2026, 6, 1),
                is_active=True,
            ),
            UserWatchlist(user_id=user.id, symbol="2454.TW", sort_order=1),
        ]
    )
    run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 2))
    _persist_daily_radar_candidate(daily_radar_db_session, run, symbol="2317.TW", score=88)
    _persist_daily_radar_candidate(daily_radar_db_session, run, symbol="2330.TW", score=86)
    daily_radar_db_session.commit()

    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_background_chip_context_provider] = lambda: provider

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/chip-context/update",
            json={
                "run_date": "2026-06-02",
                "market": "TW",
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": "completed",
        "run_date": "2026-06-02",
        "market": "TW",
        "symbol_count": 2,
        "context_types": ["weekly_major_holders", "lending", "full_margin"],
        "records_written": 6,
        "errors": [],
    }
    assert provider.calls == [{
        "symbols": ["2317.TW", "2330.TW"],
        "context_types": ["weekly_major_holders", "lending", "full_margin"],
        "run_date": date(2026, 6, 2), "market": "TW",
    }]
    rows = daily_radar_db_session.query(SharedBackgroundContext).all()
    assert {
        row.symbol
        for row in rows
        if row.context_type == "weekly_major_holders"
    } == {"2330.TW", "2317.TW"}
    assert {
        row.symbol
        for row in rows
        if row.context_type in {"lending", "full_margin"}
    } == {"2317.TW", "2330.TW"}


def test_daily_radar_weekly_chip_context_update_reports_symbol_source_failures(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    from ai_stock_sentinel.daily_radar import background_context as background_context_module

    provider = FakeBackgroundChipContextProvider()

    def raise_candidates(_session: Session, *, market: str) -> list[str]:
        raise RuntimeError("radar candidates unavailable")
    monkeypatch.setattr(background_context_module, "_latest_daily_radar_symbols", raise_candidates)
    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_background_chip_context_provider] = lambda: provider

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/chip-context/update",
            json={
                "run_date": "2026-06-02",
                "market": "TW",
                "context_types": ["weekly_major_holders"],
            },
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["symbol_count"] == 0
    assert body["records_written"] == 0
    assert sorted(body["errors"], key=lambda error: error["code"], reverse=True) == [
        {"code": "no_selected_symbols", "message": "No selected symbols were available for context update."},
        {
            "code": "background_context_symbol_source_failed",
            "source": "latest_daily_radar_candidates",
            "message": "radar candidates unavailable",
            "error_type": "RuntimeError",
        }
    ]
    assert provider.calls == []


def test_daily_radar_chip_context_update_endpoint_records_provider_failure(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")

    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[dependencies.get_daily_radar_background_chip_context_provider] = (
        lambda: RaisingBackgroundChipContextProvider()
    )

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/chip-context/update",
            json={"run_date": "2026-06-02", "symbols": ["2330.TW"]},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["records_written"] == 0
    assert body["errors"][0]["code"] == "background_context_provider_failed"


@pytest.fixture()
def daily_radar_db_session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[
            DailyRadarRun.__table__,
            DailyRadarPreparedRun.__table__,
            DailyRadarCandidate.__table__,
            *(model.__table__ for model in LOCAL_SELECTION_MODELS),
            StockAnalysisCache.__table__,
            TaiwanInstitutionalReportSnapshot.__table__,
            TaiwanInstitutionalFlow.__table__,
            User.__table__,
            UserPortfolio.__table__,
            UserWatchlist.__table__,
        ],
    )
    with Session(engine) as session:
        yield session


@pytest.fixture()
def public_daily_radar_client(daily_radar_db_session: Session, monkeypatch) -> TestClient:
    monkeypatch.delenv("DAILY_RADAR_INTERNAL_TOKEN", raising=False)

    monkeypatch.setattr(dependencies, "_backend_today", lambda: date(2026, 6, 3))
    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    try:
        yield TestClient(api.app)
    finally:
        _clear_daily_radar_api_overrides()


def _persist_daily_radar_run(
    session: Session,
    *,
    run_date: date,
    status: str = "completed",
    market: str = "TW",
    created_at: datetime | None = None,
) -> DailyRadarRun:
    created = created_at or datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    run = DailyRadarRun(
        run_date=run_date,
        market=market,
        status=status,
        started_at=created,
        finished_at=created if status != "running" else None,
        universe_count=8,
        prefilter_count=4,
        candidate_count=0,
        errors=[] if status in {"completed", "stale_data"} else [{"code": "fixture_status"}],
        created_at=created,
    )
    session.add(run)
    session.flush()
    return run


def _persist_daily_radar_candidate(
    session: Session,
    run: DailyRadarRun,
    *,
    symbol: str,
    score: int,
    name: str | None = None,
    primary_bucket: str = "institutional_accumulation",
    secondary_buckets: list[str] | None = None,
    background_context_labels: list[dict[str, Any]] | None = None,
) -> DailyRadarCandidate:
    input_snapshot: dict[str, Any] = {
        "symbol": symbol,
        "close": 980,
        "market_context": {"index_symbol": "TAIEX", "trend_state": "above_ma20"},
    }
    if background_context_labels is not None:
        input_snapshot["background_context_labels"] = background_context_labels
    candidate = DailyRadarCandidate(
        run_id=run.id,
        symbol=symbol,
        name=name if name is not None else f"{symbol} fixture",
        primary_bucket=primary_bucket,
        secondary_buckets=secondary_buckets or ["price_volume_strengthening"],
        observation_score=score,
        bucket_scores={primary_bucket: score, "price_volume_strengthening": max(score - 10, 0)},
        risk_labels=["data_gap"] if score < 80 else [],
        matched_rules=[
            {
                "rule_id": "fixture_rule",
                "label": "Fixture observation rule",
                "details": {"score": score},
            }
        ],
        explanation="Rule-based observation summary for public API tests.",
        repeat_status="new",
        score_breakdown={"observation_score": score, "bucket_scores": {primary_bucket: score}},
        input_snapshot=input_snapshot,
        data_dates={"ohlcv": run.run_date.isoformat(), "institutional_flow": run.run_date.isoformat()},
    )
    session.add(candidate)
    session.flush()
    run.candidate_count = len(run.candidates)
    session.flush()
    return candidate


def test_internal_daily_radar_name_backfill_endpoint_updates_cloud_database_rows(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 16))
    candidate = _persist_daily_radar_candidate(
        daily_radar_db_session,
        run,
        symbol="2330.TW",
        name="2330.TW",
        score=88,
    )
    raw_row = _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=date(2026, 6, 16),
        technical={"name": "2330.TW", "ohlcv": {"close": 100.0}, "indicators": {}},
    )
    daily_radar_db_session.commit()
    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[get_daily_radar_symbol_name_resolver] = lambda: lambda symbol: {
        "2330.TW": "台積電"
    }.get(symbol)

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/name-backfill",
            json={"limit": 100},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json() == {
        "status": "completed",
        "dry_run": False,
        "scanned": 1,
        "updated_candidates": 1,
        "updated_raw_rows": 1,
        "unresolved_symbols": [],
    }
    daily_radar_db_session.refresh(candidate)
    daily_radar_db_session.refresh(raw_row)
    assert candidate.name == "台積電"
    assert raw_row.technical["name"] == "台積電"


def test_internal_daily_radar_name_backfill_endpoint_dry_run_does_not_write(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 16))
    candidate = _persist_daily_radar_candidate(
        daily_radar_db_session,
        run,
        symbol="2330.TW",
        name="2330.TW",
        score=88,
    )
    raw_row = _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=date(2026, 6, 16),
        technical={"name": "2330.TW", "ohlcv": {"close": 100.0}, "indicators": {}},
    )
    daily_radar_db_session.commit()
    api.app.dependency_overrides[get_db] = lambda: daily_radar_db_session
    api.app.dependency_overrides[get_daily_radar_symbol_name_resolver] = lambda: lambda _symbol: "台積電"

    try:
        response = TestClient(api.app).post(
            "/internal/daily-radar/name-backfill",
            json={"dry_run": True},
            headers={"X-Internal-Token": "test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert response.json()["updated_candidates"] == 1
    assert response.json()["updated_raw_rows"] == 1
    daily_radar_db_session.refresh(candidate)
    daily_radar_db_session.refresh(raw_row)
    assert candidate.name == "2330.TW"
    assert raw_row.technical["name"] == "2330.TW"


def test_daily_radar_run_endpoint_backfills_missing_selected_rows_and_passes_cache_rows(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    fetcher = FakeBatchTechnicalFetcher()
    provider = FakeUniverseProvider(
        same_day=[
            InstitutionalLeaderRow(
                "2330.TW",
                1,
                91.0,
                actor="foreign",
                net_buy=24_680.0,
                concentration=0.11,
                source_dates=("2026-06-01",),
            )
        ],
        recent=[
            InstitutionalLeaderRow(
                "2317.TW",
                1,
                1_000_000.5,
                actor="institutional",
                cumulative_net_buy=12_345.0,
                concentration=0.18,
                consecutive_buy_days=4,
                source_dates=("2026-05-27", "2026-05-28", "2026-05-29", "2026-06-01"),
                flow_state="consistent_accumulation",
            )
        ],
    )
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        technical_fetcher=fetcher,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert fetcher.calls == [(["2330.TW", "2317.TW"], date(2026, 6, 1))]
    captured = client.captured_daily_radar_call  # type: ignore[attr-defined]
    assert [row.symbol for row in captured["cache_rows"]] == ["2330.TW", "2317.TW"]
    assert captured["cache_rows"][0].technical["ohlcv"]["close"] == 106.0
    same_day_institutional = captured["cache_rows"][0].institutional
    assert same_day_institutional["same_day_actor"] == "foreign"
    assert same_day_institutional["same_day_net_buy"] == pytest.approx(24_680.0)
    assert same_day_institutional["foreign_net_shares"] == pytest.approx(24_680.0)
    assert "investment_trust_net_shares" not in same_day_institutional
    recent_institutional = captured["cache_rows"][1].institutional
    assert recent_institutional["flow_label"] == "institutional_accumulation"
    assert recent_institutional["flow_state"] == "consistent_accumulation"
    assert recent_institutional["institutional_universe_tracks"] == ["recent_accumulation"]
    assert recent_institutional["recent_accumulation_rank"] == 1
    assert recent_institutional["consecutive_buy_days"] == 4
    assert recent_institutional["consecutive_positive_days"] == 4
    assert recent_institutional["cumulative_net_buy"] == pytest.approx(12_345.0)
    assert recent_institutional["net_buy_cumulative"] == pytest.approx(12_345.0)
    assert recent_institutional["three_party_net_shares"] == pytest.approx(12_345.0)
    assert recent_institutional["recent_concentration"] == pytest.approx(0.18)
    assert recent_institutional["net_flow_to_avg_volume"] == pytest.approx(0.18)
    assert recent_institutional["recent_source_dates"] == ["2026-05-27", "2026-05-28", "2026-05-29", "2026-06-01"]
    assert recent_institutional["data_dates"]["institutional_flow"] == "2026-06-01"
    assert "foreign_net_cumulative" not in recent_institutional
    assert "foreign_net_shares" not in recent_institutional
    assert "investment_trust_net_shares" not in recent_institutional


def test_daily_radar_run_endpoint_fetches_all_missing_selected_symbols_in_one_batch(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=date(2026, 6, 1),
        technical=_technical_payload("2330.TW", date(2026, 6, 1)),
    )
    fetcher = FakeBatchTechnicalFetcher()
    provider = FakeUniverseProvider(
        same_day=[
            InstitutionalLeaderRow(
                "2330.TW",
                1,
                91.0,
                actor="foreign",
                net_buy=24_680.0,
                concentration=0.11,
                source_dates=("2026-06-01",),
            ),
            InstitutionalLeaderRow("2454.TW", 2, 82.0),
        ],
        recent=[InstitutionalLeaderRow("2317.TW", 1, 1_000_000.5)],
    )
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        technical_fetcher=fetcher,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert fetcher.calls == [(["2454.TW", "2317.TW"], date(2026, 6, 1))]
    assert [row.symbol for row in client.captured_daily_radar_call["cache_rows"]] == [  # type: ignore[attr-defined]
        "2330.TW",
        "2454.TW",
        "2317.TW",
    ]
    cached_institutional = client.captured_daily_radar_call["cache_rows"][0].institutional  # type: ignore[attr-defined]
    assert cached_institutional["same_day_actor"] == "foreign"
    assert cached_institutional["same_day_net_buy"] == pytest.approx(24_680.0)
    assert cached_institutional["foreign_net_shares"] == pytest.approx(24_680.0)
    assert cached_institutional["institutional_flow"]["same_day_net_buy"] == pytest.approx(24_680.0)
    backfilled_institutional = client.captured_daily_radar_call["cache_rows"][1].institutional  # type: ignore[attr-defined]
    assert "technical_record_missing" not in {
        metrics.get("reason")
        for metrics in backfilled_institutional["universe_track_metrics"].values()
        if isinstance(metrics, dict)
    }


def test_daily_radar_run_endpoint_does_not_fallback_to_incomplete_final_rows(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    _persist_raw_data(
        daily_radar_db_session,
        symbol="2330.TW",
        record_date=run_date,
        technical={"name": "2330.TW", "ohlcv": {}, "indicators": {}},
    )
    provider = FakeUniverseProvider(
        same_day=[
            InstitutionalLeaderRow(
                "2330.TW",
                1,
                91.0,
                actor="foreign",
                net_buy=24_680.0,
                source_dates=(run_date.isoformat(),),
            )
        ]
    )
    fetcher = EmptyBatchTechnicalFetcher()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        technical_fetcher=fetcher,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": run_date.isoformat()},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "daily_radar_raw_data_incomplete",
        "run_date": run_date.isoformat(),
        "missing_symbols": ["2330.TW"],
    }
    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]


def test_daily_radar_run_endpoint_adds_local_cache_daily_trigger_tracks_without_extra_fetch(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    run_date = date(2026, 6, 1)
    daily_radar_db_session.add(
        StockRawData(
            symbol="2454.TW",
            record_date=run_date,
            technical=_technical_payload("2454.TW", run_date),
            institutional={},
            fundamental={"margin": {}},
            raw_data_is_final=True,
        )
    )
    daily_radar_db_session.commit()
    fetcher = FakeBatchTechnicalFetcher()
    provider = FakeUniverseProvider(same_day=[InstitutionalLeaderRow("2330.TW", 1, 91.0)], recent=[])
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        technical_fetcher=fetcher,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 200
    assert fetcher.calls == [(["2330.TW"], run_date)]
    captured_rows = client.captured_daily_radar_call["cache_rows"]  # type: ignore[attr-defined]
    assert [row.symbol for row in captured_rows] == ["2330.TW", "2454.TW"]
    trigger_payload = captured_rows[1].institutional
    assert trigger_payload["universe_primary_track"] == "price_volume"
    assert trigger_payload["institutional_universe_tracks"] == ["price_volume"]
    assert trigger_payload["flow_state"] == "technical_trigger"
    assert trigger_payload["universe_track_metrics"]["price_volume"]["matched"] is True
    assert trigger_payload["universe_track_metrics"]["support_retake"]["matched"] is False
    assert trigger_payload["scores"]["price_volume"] > 0


def test_daily_radar_run_endpoint_returns_409_for_empty_universe_and_does_not_call_service(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    provider = FakeUniverseProvider(same_day=[], recent=[])
    fetcher = FakeBatchTechnicalFetcher()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        technical_fetcher=fetcher,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 409
    assert response.json() == {"detail": "Daily Radar universe is empty for TW on 2026-06-01."}
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]
    assert fetcher.calls == []


def test_daily_radar_run_endpoint_returns_json_503_when_universe_provider_fails(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    sensitive_url = "https://api.finmindtrade.com/api/v4/data?token=secret-token"
    provider = RaisingUniverseProvider(sensitive_url)
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        universe_provider=provider,
        raise_server_exceptions=False,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "detail": {
            "code": "daily_radar_run_failed",
            "message": "Daily Radar run failed before completion. Check backend logs for the root cause.",
            "stage": "universe_selection",
            "error_type": "RuntimeError",
        }
    }
    assert sensitive_url not in response.text
    assert "secret-token" not in response.text
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]


def test_daily_radar_run_endpoint_returns_json_503_when_raw_data_backfill_fails(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    fetcher = RaisingBatchTechnicalFetcher()
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        technical_fetcher=fetcher,
        raise_server_exceptions=False,
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "detail": {
            "code": "daily_radar_run_failed",
            "message": "Daily Radar run failed before completion. Check backend logs for the root cause.",
            "stage": "raw_data_backfill",
            "error_type": "RuntimeError",
        }
    }
    assert fetcher.calls == [(["2330.TW"], date(2026, 6, 1))]
    assert client.captured_daily_radar_call == {}  # type: ignore[attr-defined]


def test_daily_radar_run_endpoint_returns_json_503_when_service_fails_before_completion(
    monkeypatch,
    daily_radar_db_session: Session,
) -> None:
    _persist_raw_data(daily_radar_db_session, record_date=date(2026, 6, 1))
    client = _api_client(
        monkeypatch,
        daily_radar_db_session,
        raise_server_exceptions=False,
        run_error=RuntimeError("simulated service pre-run failure"),
    )

    try:
        response = client.post(
            "/internal/daily-radar/run",
            json={"run_date": "2026-06-01"},
            headers={"Authorization": "Bearer test-token"},
        )
    finally:
        _clear_daily_radar_api_overrides()

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "detail": {
            "code": "daily_radar_run_failed",
            "message": "Daily Radar run failed before completion. Check backend logs for the root cause.",
            "stage": "daily_radar_service",
            "error_type": "RuntimeError",
        }
    }


def test_public_latest_daily_radar_returns_latest_completed_run_without_internal_token(
    public_daily_radar_client: TestClient,
    daily_radar_db_session: Session,
) -> None:
    older = _persist_daily_radar_run(
        daily_radar_db_session,
        run_date=date(2026, 6, 1),
        created_at=datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc),
    )
    _persist_daily_radar_candidate(daily_radar_db_session, older, symbol="2330.TW", score=82)
    latest = _persist_daily_radar_run(
        daily_radar_db_session,
        run_date=date(2026, 6, 2),
        created_at=datetime(2026, 6, 2, 9, 0, tzinfo=timezone.utc),
    )
    _persist_daily_radar_candidate(daily_radar_db_session, latest, symbol="2454.TW", score=88)
    _persist_daily_radar_candidate(
        daily_radar_db_session,
        latest,
        symbol="2317.TW",
        score=93,
        background_context_labels=[
            {
                "context_type": "weekly_major_holders",
                "label": "大戶持股集中背景",
                "source": {"domain": "background_context", "provider": "fixture_cache"},
                "as_of_date": "2026-05-31",
                "freshness": "fresh",
                "missing_reason": None,
                "replay_key": "background_context:2317.TW:weekly_major_holders:2026-05-31",
                "applicable_consumers": ["daily_radar"],
            },
            {
                "context_type": "full_margin",
                "label": "完整融資融券背景資料未更新",
                "source": {"domain": "background_context", "provider": "fixture_cache"},
                "as_of_date": None,
                "freshness": "missing",
                "missing_reason": "context_cache_missing",
                "replay_key": "background_context:2317.TW:full_margin:missing",
                "applicable_consumers": ["daily_radar"],
            },
        ],
    )
    _persist_daily_radar_run(
        daily_radar_db_session,
        run_date=date(2026, 6, 3),
        status="running",
        created_at=datetime(2026, 6, 3, 9, 0, tzinfo=timezone.utc),
    )
    daily_radar_db_session.commit()

    response = public_daily_radar_client.get("/daily-radar/latest")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_date"] == "2026-06-02"
    assert payload["status"] == "completed"
    assert payload["data_dates"] == {"ohlcv": "2026-06-02", "institutional_flow": "2026-06-02"}
    assert payload["market_context"] == {"index_symbol": "TAIEX", "trend_state": "above_ma20"}
    assert [candidate["symbol"] for candidate in payload["candidates"]] == ["2317.TW", "2454.TW"]
    first = payload["candidates"][0]
    assert first["bucket_scores"] == {"institutional_accumulation": 93, "price_volume_strengthening": 83}
    assert first["input_snapshot"]["symbol"] == "2317.TW"
    assert first["data_dates"]["ohlcv"] == "2026-06-02"
    assert [label["context_type"] for label in first["background_context_labels"]] == [
        "weekly_major_holders",
        "full_margin",
    ]
    assert first["background_context_labels"][0]["freshness"] == "fresh"
    assert first["background_context_labels"][1]["freshness"] == "missing"
    assert first["background_context_labels"][1]["missing_reason"] == "context_cache_missing"
    assert payload["candidates"][1]["background_context_labels"] == []


def test_public_daily_radar_keeps_cached_symbol_name_offline(
    public_daily_radar_client: TestClient,
    daily_radar_db_session: Session,
    monkeypatch,
) -> None:
    from ai_stock_sentinel.data_sources import symbol_metadata

    monkeypatch.setattr(symbol_metadata, "resolve_symbol_name", lambda _symbol: pytest.fail("public read must stay offline"))
    run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 2))
    _persist_daily_radar_candidate(
        daily_radar_db_session,
        run,
        symbol="2330.TW",
        name="2330.TW",
        score=88,
    )
    daily_radar_db_session.commit()

    response = public_daily_radar_client.get("/daily-radar/latest")

    assert response.status_code == 200
    assert response.json()["candidates"][0]["symbol"] == "2330.TW"
    assert response.json()["candidates"][0]["name"] == "2330.TW"

    history_response = public_daily_radar_client.get("/daily-radar/symbol/2330.TW")

    assert history_response.status_code == 200
    assert history_response.json()[0]["symbol"] == "2330.TW"
    assert history_response.json()[0]["name"] == "2330.TW"


def test_public_daily_radar_by_date_uses_latest_public_run_and_bucket_limit_filters(
    public_daily_radar_client: TestClient,
    daily_radar_db_session: Session,
) -> None:
    _persist_daily_radar_run(
        daily_radar_db_session,
        run_date=date(2026, 6, 1),
        status="failed",
        created_at=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
    )
    stale = _persist_daily_radar_run(
        daily_radar_db_session,
        run_date=date(2026, 6, 1),
        status="stale_data",
        created_at=datetime(2026, 6, 1, 11, 0, tzinfo=timezone.utc),
    )
    _persist_daily_radar_candidate(
        daily_radar_db_session,
        stale,
        symbol="3034.TW",
        score=81,
        primary_bucket="support_retest",
        secondary_buckets=[],
    )
    _persist_daily_radar_candidate(daily_radar_db_session, stale, symbol="2303.TW", score=91)
    daily_radar_db_session.commit()

    response = public_daily_radar_client.get("/daily-radar/2026-06-01?bucket=support_retest&limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_date"] == "2026-06-01"
    assert payload["status"] == "stale_data"
    assert [candidate["symbol"] for candidate in payload["candidates"]] == ["3034.TW"]


def test_public_daily_radar_symbol_history_returns_recent_public_candidates_with_limit_and_bucket(
    public_daily_radar_client: TestClient,
    daily_radar_db_session: Session,
) -> None:
    older = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 5, 30), status="completed")
    newer = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 2), status="stale_data")
    ignored = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 1), status="failed")
    _persist_daily_radar_candidate(daily_radar_db_session, older, symbol="2330.TW", score=72)
    _persist_daily_radar_candidate(daily_radar_db_session, newer, symbol="2330.TW", score=86)
    other_symbol_run = _persist_daily_radar_run(daily_radar_db_session, run_date=date(2026, 6, 2), status="completed")
    _persist_daily_radar_candidate(daily_radar_db_session, other_symbol_run, symbol="2454.TW", score=90)
    _persist_daily_radar_candidate(daily_radar_db_session, ignored, symbol="2330.TW", score=99)
    daily_radar_db_session.commit()

    response = public_daily_radar_client.get(
        "/daily-radar/symbol/2330.TW?bucket=institutional_accumulation&limit=1"
    )

    assert response.status_code == 200
    payload = response.json()
    # The later public revision omitted 2330; the superseded revision is not history.
    assert len(payload) == 1
    assert payload[0]["record_date"] == "2026-05-30"
    assert payload[0]["observation_score"] == 72
    assert payload[0]["input_snapshot"]["observation_history"]["appearance_count"] == 1


def test_public_daily_radar_no_data_cases_are_explicit_and_do_not_require_internal_token(
    public_daily_radar_client: TestClient,
) -> None:
    latest_response = public_daily_radar_client.get("/daily-radar/latest")
    date_response = public_daily_radar_client.get("/daily-radar/2026-06-01")
    history_response = public_daily_radar_client.get("/daily-radar/symbol/2330.TW")

    assert latest_response.status_code == 404
    assert latest_response.json() == {"detail": "No public Daily Radar run is available."}
    assert date_response.status_code == 404
    assert date_response.json() == {"detail": "No public Daily Radar run is available for 2026-06-01."}
    assert history_response.status_code == 200
    assert history_response.json() == []


def test_monthly_reports_do_not_accept_the_internal_job_token(public_daily_radar_client, monkeypatch):
    monkeypatch.delitem(api.app.dependency_overrides, get_current_user, raising=False)
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test-token")
    monkeypatch.setenv("JWT_SECRET", "monthly-test-signing-key-only-for-local-tests")
    response = public_daily_radar_client.get(
        "/daily-radar/calibration/monthly", headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 401


def test_early_flash_auth_session_and_public_empty_state(monkeypatch, daily_radar_db_session):
    provider = FakeMarketSessionProvider("closed")
    client = _api_client(monkeypatch, daily_radar_db_session, market_session_provider=provider)
    path = "/internal/daily-radar/run-early-flash"
    headers = {"Authorization": "Bearer test-token"}
    day = date(2026, 6, 19)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: day)
    try:
        assert client.post(path, json={}).status_code == 401
        assert client.post("/internal/daily-radar/notify-early-discord", json={"run_date": str(day)}).status_code == 401
        assert not provider.calls
        assert client.post(path, headers=headers, json={}).json() == {
            "market": "TW", "run_date": str(day), "status": "market_closed",
            "candidate_count": 0, "missing_archives": [],
        }
        assert provider.calls == [(day, "TW")]
        assert client.get("/daily-radar/early-flash").json()["status"] == "none"
        assert client.get("/daily-radar/latest").status_code == 404
        api.app.dependency_overrides[dependencies.get_daily_radar_market_session_provider] = RaisingMarketSessionProvider
        assert client.post(path, headers=headers, json={}).status_code == 503
    finally:
        _clear_daily_radar_api_overrides()


def test_closed_session_blocks_both_prepare_and_legacy_run(monkeypatch, daily_radar_db_session):
    provider = FakeMarketSessionProvider(status="closed")
    client = _api_client(monkeypatch,daily_radar_db_session,market_session_provider=provider)
    try:
        for endpoint in ("prepare-universe","run"):
            response=client.post("/internal/daily-radar/"+endpoint,
                json={"run_date":"2026-06-19","market":"TW"},
                headers={"Authorization":"Bearer test-token"})
            assert response.status_code==409
        assert not client.captured_daily_radar_call
    finally:
        _clear_daily_radar_api_overrides()


def test_scoring_rejects_missing_session_proof_without_provider_call(monkeypatch,daily_radar_db_session):
    steps=_completed_segmented_step_statuses();steps.pop("market-session")
    daily_radar_db_session.add(DailyRadarPreparedRun(run_date=date(2026,6,1),market="TW",
        selected_symbols=["2330.TW"],universe=[],step_statuses=steps,market_context=_market_context()))
    daily_radar_db_session.commit()
    provider=RaisingMarketSessionProvider()
    client=_api_client(monkeypatch,daily_radar_db_session,market_session_provider=provider)
    try:
        response=client.post("/internal/daily-radar/run-scoring",json={"run_date":"2026-06-01"},
                            headers={"Authorization":"Bearer test-token"})
        assert response.status_code==409
        assert response.json()["detail"]["code"]=="market_session_evidence_missing_or_invalid"
        assert not client.captured_daily_radar_call
    finally:
        _clear_daily_radar_api_overrides()
