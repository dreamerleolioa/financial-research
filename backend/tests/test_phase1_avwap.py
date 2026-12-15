from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Barrier
from types import ModuleType
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.data_sources.finmind_client import FinMindClient
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate,
    DailyRadarRun,
    Phase1AvwapSnapshot,
    TaiwanDailyBar,
    User,
    UserPortfolio,
    UserWatchlist,
)
from ai_stock_sentinel.db.session import Base
from ai_stock_sentinel.phase1_avwap.calculator import DailyPriceBar, build_phase1_avwap_payload
from ai_stock_sentinel.phase1_avwap.provider import (
    ArchiveFirstDailyPriceProvider,
    DEFAULT_PHASE1_DATASET,
    DailyPriceHistoryResult,
    FINMIND_TAIWAN_STOCK_PRICE_DATASET,
    TWSE_STOCK_DAY_DATASET,
    FinMindDailyPriceProvider,
    TwseDailyPriceProvider,
    normalize_finmind_daily_price_rows,
    normalize_twse_stock_day_payload,
)
from ai_stock_sentinel.phase1_avwap.projection import (
    read_phase1_avwap_contexts_for_daily_radar,
    read_phase1_observation_for_analyze,
)
from ai_stock_sentinel.phase1_avwap.repository import get_latest_phase1_avwap_snapshots_on_or_before, upsert_phase1_avwap_snapshot
from ai_stock_sentinel.phase1_avwap.service import (
    refresh_phase1_avwap_snapshots,
    refresh_phase1_avwap_snapshots_for_symbols,
)
from ai_stock_sentinel.phase1_avwap.universe import resolve_phase1_managed_universe, resolve_phase1_refresh_symbol_set


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            UserPortfolio.__table__,
            UserWatchlist.__table__,
            DailyRadarRun.__table__,
            DailyRadarCandidate.__table__,
            Phase1AvwapSnapshot.__table__,
            TaiwanDailyBar.__table__,
        ],
    )
    with Session(engine) as session:
        yield session


class FakeDailyPriceProvider:
    source_provider = "test"
    source_dataset = "test_daily_price"

    def __init__(self, bars_by_symbol: dict[str, list[DailyPriceBar]] | None = None) -> None:
        self.bars_by_symbol = bars_by_symbol or {}
        self.calls: list[tuple[str, date, date]] = []

    def fetch_history(self, symbol: str, *, start_date: date, end_date: date) -> list[DailyPriceBar]:
        self.calls.append((symbol, start_date, end_date))
        if symbol in self.bars_by_symbol:
            return self.bars_by_symbol[symbol]
        return _bars(end_date)


def test_normalize_finmind_rows_uses_trading_money_and_marks_fallback_estimated() -> None:
    rows = normalize_finmind_daily_price_rows(
        [
            {
                "date": "2026-06-02",
                "open": 10,
                "max": 12,
                "min": 9,
                "close": 11,
                "Trading_Volume": 100,
                "Trading_money": 1100,
            },
            {
                "date": "2026-06-03",
                "open": 11,
                "max": 13,
                "min": 10,
                "close": 12,
                "Trading_Volume": 200,
            },
        ]
    )

    assert rows[0].amount == 1100
    assert rows[0].estimated_amount is False
    assert rows[1].amount == pytest.approx(((13 + 10 + 12) / 3) * 200)
    assert rows[1].estimated_amount is True


def test_normalize_twse_stock_day_payload_maps_roc_dates_and_trading_amount() -> None:
    rows = normalize_twse_stock_day_payload(
        {
            "stat": "OK",
            "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
            "data": [["115/05/04", "44,458,732", "99,944,198,300", "2,200.00", "2,285.00", "2,195.00", "2,275.00"]],
        }
    )

    assert rows == [
        DailyPriceBar(
            trade_date=date(2026, 5, 4),
            open=2200.0,
            high=2285.0,
            low=2195.0,
            close=2275.0,
            volume=44_458_732.0,
            amount=99_944_198_300.0,
            estimated_amount=False,
        )
    ]


def test_normalize_twse_stock_day_payload_skips_placeholder_price_rows() -> None:
    rows = normalize_twse_stock_day_payload(
        {
            "stat": "OK",
            "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
            "data": [
                ["115/04/08", "0", "0", "--", "--", "--", "--"],
                ["115/06/24", "16,175,499", "127,707,576", "7.76", "7.99", "7.72", "7.99"],
            ],
        }
    )

    assert [row.trade_date for row in rows] == [date(2026, 6, 24)]
    assert rows[0].close == 7.99
    assert rows[0].amount == 127_707_576.0


def test_twse_daily_price_provider_fetches_months_and_filters_requested_window() -> None:
    calls: list[dict[str, Any]] = []

    def fake_get(url: str, *, params: dict[str, str], timeout: int):
        calls.append({"url": url, "params": params, "timeout": timeout})
        payloads = {
            "20260501": _twse_payload([["115/05/29", "100", "1000", "10", "11", "9", "10"]]),
            "20260601": _twse_payload([["115/06/01", "200", "2400", "11", "13", "10", "12"]]),
        }
        return _FakeResponse(payloads[params["date"]])

    provider = TwseDailyPriceProvider(request_get=fake_get, timeout=7)

    rows = provider.fetch_history("2330.TW", start_date=date(2026, 5, 30), end_date=date(2026, 6, 2))

    assert provider.source_provider("2330.TW") == "twse"
    assert provider.source_dataset("2330.TW") == TWSE_STOCK_DAY_DATASET
    assert sorted((call["params"] for call in calls), key=lambda params: params["date"]) == [
        {"response": "json", "date": "20260501", "stockNo": "2330"},
        {"response": "json", "date": "20260601", "stockNo": "2330"},
    ]
    assert [row.trade_date for row in rows] == [date(2026, 6, 1)]
    assert rows[0].amount == 2400


def test_twse_daily_price_provider_fetches_months_concurrently() -> None:
    barrier = Barrier(4, timeout=5)

    def fake_get(url: str, *, params: dict[str, str], timeout: int):
        barrier.wait()
        return _FakeResponse({"stat": "OK", "fields": [], "data": []})

    provider = TwseDailyPriceProvider(
        request_get=fake_get,
        month_fetch_workers=4,
    )

    rows = provider.fetch_history(
        "2330.TW",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 4, 30),
    )

    assert rows == []


def test_twse_daily_price_provider_reports_parser_error_reason() -> None:
    def fake_get(url: str, *, params: dict[str, str], timeout: int):
        return _FakeResponse({"stat": "OK", "fields": ["日期"], "data": [["115/06/01"]]})

    provider = TwseDailyPriceProvider(request_get=fake_get)

    with pytest.raises(Exception) as exc_info:
        provider.fetch_history("2330.TW", start_date=date(2026, 6, 1), end_date=date(2026, 6, 1))

    assert getattr(exc_info.value, "code", None) == "twse_stock_day_parser_error"


def test_twse_daily_price_provider_uses_finmind_fallback_for_tpex_symbols() -> None:
    fallback = FakeDailyPriceProvider({"6488.TWO": _bars(date(2026, 6, 5))})
    fallback.source_provider = "finmind"
    fallback.source_dataset = FINMIND_TAIWAN_STOCK_PRICE_DATASET
    provider = TwseDailyPriceProvider(
        request_get=lambda *args, **kwargs: pytest.fail("TWSE should not be called for .TWO symbols"),
        fallback_provider=fallback,  # type: ignore[arg-type]
    )

    rows = provider.fetch_history("6488.TWO", start_date=date(2026, 6, 1), end_date=date(2026, 6, 5))

    assert provider.source_provider("6488.TWO") == "finmind"
    assert provider.source_dataset("6488.TWO") == FINMIND_TAIWAN_STOCK_PRICE_DATASET
    assert fallback.calls == [("6488.TWO", date(2026, 6, 1), date(2026, 6, 5))]
    assert rows == _bars(date(2026, 6, 5))


def test_build_phase1_avwap_payload_computes_daily_anchors_from_amount_over_volume() -> None:
    payload = build_phase1_avwap_payload(
        symbol="2330.TW",
        bars=_bars(date(2026, 6, 5)),
        data_date=date(2026, 6, 5),
        dataset=DEFAULT_PHASE1_DATASET,
        adjustment_mode="unadjusted",
        source_provider="twse",
        source_dataset=TWSE_STOCK_DAY_DATASET,
    )

    assert payload["source_granularity"] == "daily"
    assert payload["source"] == {
        "provider": "twse",
        "dataset": TWSE_STOCK_DAY_DATASET,
        "adjustment_mode": "unadjusted",
    }
    assert payload["data_quality"]["estimated"] is False
    assert "holding" not in payload
    assert "entry" not in payload["anchors"]
    assert payload["bars"][0] == {
        "date": "2026-06-01",
        "open": 10,
        "high": 10,
        "low": 9,
        "close": 10,
        "volume": 100,
        "amount": 1000,
        "estimated_amount": False,
    }
    assert payload["anchors"]["swing_low_60d"]["anchor_date"] == "2026-06-02"
    assert payload["anchors"]["swing_low_60d"]["avwap"] == pytest.approx(14.6667)
    assert payload["anchors"]["swing_low_60d"]["snapshot_close"] == pytest.approx(18)
    assert payload["anchors"]["swing_low_60d"]["distance_basis"] == "snapshot_close"
    assert payload["anchors"]["breakout_20d"]["anchor_date"] == "2026-06-05"
    assert payload["anchors"]["breakout_20d"]["avwap"] == pytest.approx(18.0)
    assert payload["anchors"]["high_volume_60d"]["anchor_date"] == "2026-06-03"


def test_managed_universe_adds_only_own_active_pins_and_refresh_unions_active_users(
    db_session: Session,
) -> None:
    _seed_user_universe(db_session)
    db_session.add_all([
        User(id=2, google_sub="2", email="2@example.com"),
        User(id=3, google_sub="3", email="3@example.com", is_active=False),
        User(id=4, google_sub="4", email="4@example.com", deleted_at=datetime.now(timezone.utc)),
    ])
    db_session.flush()
    db_session.add_all([
        UserWatchlist(user_id=1, symbol="2330.TW"), UserWatchlist(user_id=1, symbol="AAPL"),
        UserWatchlist(user_id=2, symbol="6488.two"), UserWatchlist(user_id=2, symbol="2454.TW"),
        UserWatchlist(user_id=3, symbol="2303.TW"), UserWatchlist(user_id=4, symbol="3008.TW"),
    ])

    universe = resolve_phase1_managed_universe(db_session, user_id=1, market="TW")

    assert [item.symbol for item in universe] == ["2330.TW", "2317.TW", "2454.TW"]
    by_symbol = {item.symbol: item for item in universe}
    assert by_symbol["2330.TW"].sources == ["daily_radar_candidate", "sentinel_watchlist"]
    assert by_symbol["2317.TW"].sources == ["daily_radar_candidate"]
    assert by_symbol["2454.TW"].sources == ["sentinel_watchlist"]
    assert resolve_phase1_managed_universe(db_session, user_id=1, market="US") == []
    for user_id in (3, 4, 99, None):
        assert [item.symbol for item in resolve_phase1_managed_universe(db_session, user_id=user_id)] == [
            "2330.TW", "2317.TW"]
    refresh = resolve_phase1_refresh_symbol_set(db_session, seed_symbols=["2330.tw", "MSFT"])
    assert refresh.symbols == ["2330.TW", "2454.TW", "6488.TWO"]
    assert refresh.sentinel_only_symbols == {"2454.TW", "6488.TWO"}
    assert refresh.skipped_symbol_reasons == {"MSFT": "unsupported_phase1_avwap_market"}


@pytest.mark.parametrize("mode", ["archive_first", "official_first", "remote_only", "yfinance_only"])
def test_archive_only_scope_never_falls_back_or_leaks_to_selected_symbols(db_session, mode):
    end = date(2026, 6, 5)
    start = end - timedelta(days=120)
    fallback = FakeDailyPriceProvider()
    original = ArchiveFirstDailyPriceProvider(db_session, provider_mode=mode,
        fallback_provider=fallback, archive_only_symbols=[" 2454.tw "])
    scoped = original.for_archive_only_symbols([" 6488.two "])
    scoped.prepare_fetch(["6488.TWO", "2454.TW", "2330.TW"], start_date=start, end_date=end)
    for symbol in ("6488.TWO", "2454.TW"):
        result = scoped.fetch_history_result(symbol, start_date=start, end_date=end)
        assert (result.bars, result.source_provider, result.source_dataset) == (
            [], "taiwan_daily_bars", "taiwan_market_daily_ohlcv")
    assert fallback.calls == []
    assert scoped.fetch_history("2330.TW", start_date=start, end_date=end) == _bars(end)
    assert original.fetch_history("6488.TWO", start_date=start, end_date=end) == _bars(end)
    assert fallback.calls == [("2330.TW", start, end), ("6488.TWO", start, end)]


def test_refresh_phase1_avwap_snapshots_reuses_fresh_rows_before_fetching(
    db_session: Session,
) -> None:
    _seed_user_universe(db_session)
    data_date = date(2026, 6, 5)
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=data_date,
        payload={"symbol": "2330.TW", "data_quality": {"estimated": False}},
        freshness="fresh",
    )
    provider = FakeDailyPriceProvider()

    result = refresh_phase1_avwap_snapshots(
        db_session,
        user_id=1,
        data_date=data_date,
        lookback_days=30,
        provider=provider,
    )

    assert result.reused_symbols == ["2330.TW"]
    assert result.fetched_symbols == ["2317.TW", "2454.TW"]
    assert result.missing_symbols == []
    assert provider.calls == [
        ("2317.TW", data_date - timedelta(days=30), data_date),
        ("2454.TW", data_date - timedelta(days=30), data_date),
    ]
    rows = db_session.scalars(select(Phase1AvwapSnapshot).order_by(Phase1AvwapSnapshot.symbol)).all()
    assert [row.symbol for row in rows] == ["2317.TW", "2330.TW", "2454.TW"]
    assert read_phase1_observation_for_analyze(
        db_session, user_id=1, symbol="2454.TW", data_date=data_date,
    )["freshness"] == "fresh"
    assert rows[0].dataset == DEFAULT_PHASE1_DATASET
    assert rows[0].adjustment_mode == "unadjusted"
    assert rows[0].source_provider == "test"
    assert rows[0].payload["source"]["provider"] == "test"
    assert rows[0].payload["source"]["dataset"] == "test_daily_price"
    assert rows[0].payload["anchors"]["swing_low_60d"]["avwap"] == pytest.approx(14.6667)
    assert "holding" not in rows[1].payload
    assert "entry" not in rows[0].payload["anchors"]


def test_refresh_phase1_avwap_snapshots_marks_missing_when_requested_date_row_is_absent(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)
    data_date = date(2026, 6, 5)
    provider = FakeDailyPriceProvider({"2330.TW": _bars_until(date(2026, 6, 4))})

    result = refresh_phase1_avwap_snapshots(
        db_session,
        user_id=1,
        data_date=data_date,
        provider=provider,
    )

    assert result.fetched_symbols == ["2330.TW"]
    assert result.missing_symbols == ["2330.TW"]
    snapshot = result.snapshots[0]
    assert snapshot.symbol == "2330.TW"
    assert snapshot.data_date == data_date
    assert snapshot.freshness == "missing"
    assert snapshot.missing_reason == "daily_price_row_missing_for_data_date"
    assert snapshot.payload["data_quality"]["missing_reason"] == "daily_price_row_missing_for_data_date"
    assert snapshot.payload["anchors"] == {}


def test_refresh_phase1_avwap_snapshots_persists_routed_source_metadata(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)
    data_date = date(2026, 6, 5)

    class RoutedProvider:
        source_provider = "local_first_wrapper"
        source_dataset = "local_or_fallback"

        def fetch_history_result(self, symbol: str, *, start_date: date, end_date: date):
            return DailyPriceHistoryResult(
                bars=_bars_until(end_date),
                source_provider="fixture_fallback",
                source_dataset="fixture_fallback_dataset",
            )

    result = refresh_phase1_avwap_snapshots(
        db_session,
        user_id=1,
        data_date=data_date,
        provider=RoutedProvider(),  # type: ignore[arg-type]
    )

    snapshot = result.snapshots[0]
    assert snapshot.source_provider == "fixture_fallback"
    assert snapshot.payload["source"]["provider"] == "fixture_fallback"
    assert snapshot.payload["source"]["dataset"] == "fixture_fallback_dataset"


@pytest.mark.parametrize("fallback_state", ["fresh", "stale", "quota", "duplicate", "invalid_price"])
def test_403_fallback_persists_true_source_and_failure_trace(db_session, fallback_state):
    from ai_stock_sentinel.data_sources.finmind_client import FinMindClientError
    from dataclasses import replace
    class Forbidden:
        status_code = 403
        headers = {"Content-Type": "text/html"}
        def raise_for_status(self):
            raise RuntimeError("not authorized")
    class Fallback:
        source_provider = "finmind"
        source_dataset = "TaiwanStockPrice"
        def fetch_history(self, symbol, *, start_date, end_date):
            if fallback_state == "quota":
                raise FinMindClientError("quota_exceeded", "private token", "TaiwanStockPrice")
            target = end_date if fallback_state != "stale" else end_date-timedelta(days=1)
            bars = [replace(bar, trade_date=bar.trade_date+(target-date(2026, 6, 5)))
                    for bar in _bars(date(2026, 6, 5))]
            if fallback_state == "duplicate":
                bars.append(bars[-1])
            elif fallback_state == "invalid_price":
                bars[-1] = replace(bars[-1], close=float("nan"))
            return bars
    provider = TwseDailyPriceProvider(request_get=lambda *a, **kw: Forbidden(),
                                     fallback_provider=Fallback(), month_fetch_workers=1)
    result = refresh_phase1_avwap_snapshots_for_symbols(db_session, symbols=["2323.TW"],
                data_date=date(2026, 10, 20), provider=provider)
    snapshot = result.snapshots[0]
    assert (snapshot.freshness == "fresh") is (fallback_state == "fresh")
    assert snapshot.source_provider == "finmind"
    assert snapshot.payload["source"]["trace"]["http_status"] == 403
    assert snapshot.payload["source"]["trace"]["fallback_reason"] == "twse_stock_day_http_403"
    if fallback_state != "fresh":
        assert result.missing_symbols == ["2323.TW"]
        assert "private token" not in str(snapshot.payload)


def test_refresh_phase1_avwap_snapshots_for_symbols_refreshes_daily_radar_selection(
    db_session: Session,
) -> None:
    data_date = date(2026, 6, 5)
    provider = FakeDailyPriceProvider()

    result = refresh_phase1_avwap_snapshots_for_symbols(
        db_session,
        symbols=["2454.TW", "2454.tw", "2317.TW"],
        data_date=data_date,
        lookback_days=30,
        provider=provider,
    )

    assert [item.symbol for item in result.universe] == ["2454.TW", "2317.TW"]
    assert [item.sources for item in result.universe] == [["daily_radar_candidate"], ["daily_radar_candidate"]]
    assert result.reused_symbols == []
    assert result.fetched_symbols == ["2454.TW", "2317.TW"]
    assert provider.calls == [
        ("2454.TW", data_date - timedelta(days=30), data_date),
        ("2317.TW", data_date - timedelta(days=30), data_date),
    ]
    rows = db_session.scalars(select(Phase1AvwapSnapshot).order_by(Phase1AvwapSnapshot.symbol)).all()
    assert [row.symbol for row in rows] == ["2317.TW", "2454.TW"]
    assert all(row.freshness == "fresh" for row in rows)


def test_refresh_phase1_avwap_snapshots_marks_tpex_login_failure_missing(
    db_session: Session,
) -> None:
    def failing_token_getter() -> str:
        raise RuntimeError("simulated FinMind login failure")

    finmind_client = FinMindClient(
        request_get=lambda *args, **kwargs: pytest.fail("data endpoint should not be called"),
        token_getter=failing_token_getter,
    )
    provider = TwseDailyPriceProvider(
        fallback_provider=FinMindDailyPriceProvider(client=finmind_client),
    )

    result = refresh_phase1_avwap_snapshots_for_symbols(
        db_session,
        symbols=["6488.TWO"],
        data_date=date(2026, 6, 5),
        provider=provider,
    )

    assert result.missing_symbols == ["6488.TWO"]
    assert result.missing_symbol_reasons == {"6488.TWO": "token_error"}
    assert result.snapshots[0].freshness == "missing"


def test_read_phase1_observation_for_analyze_returns_snapshot_payload_for_managed_symbol(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)
    data_date = date(2026, 6, 5)
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=data_date,
        payload={
            "symbol": "2330.TW",
            "data_date": data_date.isoformat(),
            "holding": {"entry_date": "2026-01-15", "avg_cost": 900},
            "ohlcv": {"close": 900},
            "bars": [{"date": "2026-06-05", "close": 900, "volume": 100, "amount": 90000}],
            "anchors": {
                "entry": {
                    "available": True,
                    "anchor_date": "2026-01-15",
                    "anchor_reason": "holding_entry_date",
                    "avwap": 880,
                    "distance_to_avwap_pct": 2,
                },
                "swing_low_60d": {"avwap": 900.25},
            },
            "data_quality": {"estimated": False, "missing_reason": None},
            "source": {
                "provider": "twse",
                "dataset": TWSE_STOCK_DAY_DATASET,
                "adjustment_mode": "unadjusted",
            },
        },
        freshness="fresh",
    )

    observation = read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="2330.TW",
        data_date=data_date,
        current_price=890,
    )

    assert observation["freshness"] == "fresh"
    assert observation["missing_reason"] is None
    assert "bars" not in observation
    assert "holding" not in observation
    assert "entry" not in observation["anchors"]
    assert observation["anchors"]["swing_low_60d"]["avwap"] == 900.25
    assert observation["anchors"]["swing_low_60d"]["snapshot_close"] == 900
    assert observation["anchors"]["swing_low_60d"]["distance_basis"] == "snapshot_close"
    assert observation["anchors"]["swing_low_60d"]["current_price"] == 890
    assert observation["anchors"]["swing_low_60d"]["current_distance_to_avwap_pct"] == pytest.approx(-1.1386)
    assert observation["anchors"]["swing_low_60d"]["current_distance_basis"] == "analyze_current_price"
    persisted = get_latest_phase1_avwap_snapshots_on_or_before(
        db_session,
        symbols=["2330.TW"],
        data_date=data_date,
    )["2330.TW"]
    assert "current_distance_to_avwap_pct" not in persisted.payload["anchors"]["swing_low_60d"]
    assert "current_distance_basis" not in persisted.payload["anchors"]["swing_low_60d"]
    assert observation["source"] == {
        "provider": "twse",
        "dataset": TWSE_STOCK_DAY_DATASET,
        "adjustment_mode": "unadjusted",
    }


def test_read_phase1_observation_for_analyze_reports_snapshot_missing_for_managed_symbol(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)

    observation = read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="2330.TW",
        data_date=date(2026, 6, 5),
    )

    assert observation["freshness"] == "missing"
    assert observation["missing_reason"] == "phase1_snapshot_missing"
    assert observation["data_quality"]["blocking"] is False


def test_read_phase1_observation_for_analyze_uses_latest_fresh_snapshot_before_requested_date(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)
    snapshot_date = date(2026, 6, 22)
    requested_date = date(2026, 6, 23)
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=snapshot_date,
        payload={
            "symbol": "2330.TW",
            "data_date": snapshot_date.isoformat(),
            "anchors": {
                "swing_low_60d": {
                    "available": True,
                    "anchor_date": "2026-06-18",
                    "anchor_reason": "swing_low_60d",
                    "avwap": 2400,
                    "distance_to_avwap_pct": 4.5,
                },
            },
            "data_quality": {"estimated": False, "missing_reason": None},
        },
        freshness="fresh",
    )

    observation = read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="2330.TW",
        data_date=requested_date,
    )

    assert observation["freshness"] == "fresh"
    assert observation["data_date"] == snapshot_date.isoformat()
    assert observation["requested_data_date"] == requested_date.isoformat()
    assert observation["anchors"]["swing_low_60d"]["avwap"] == 2400


def test_read_phase1_observation_for_analyze_marks_old_snapshot_stale(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)
    snapshot_date = date(2026, 6, 1)
    requested_date = date(2026, 6, 23)
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=snapshot_date,
        payload={
            "symbol": "2330.TW",
            "data_date": snapshot_date.isoformat(),
            "anchors": {
                "swing_low_60d": {
                    "available": True,
                    "anchor_date": "2026-05-30",
                    "anchor_reason": "swing_low_60d",
                    "avwap": 900,
                    "distance_to_avwap_pct": 2,
                },
            },
            "data_quality": {"estimated": False, "missing_reason": None},
        },
        freshness="fresh",
    )

    observation = read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="2330.TW",
        data_date=requested_date,
    )

    assert observation["freshness"] == "missing"
    assert observation["data_date"] == snapshot_date.isoformat()
    assert observation["requested_data_date"] == requested_date.isoformat()
    assert observation["missing_reason"] == "phase1_snapshot_stale"
    assert observation["anchors"] == {}


def test_read_phase1_observation_for_analyze_reports_out_of_universe_without_fetching(
    db_session: Session,
) -> None:
    _seed_radar_symbol(db_session)

    observation = read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="9999.TW",
        data_date=date(2026, 6, 5),
    )

    assert observation["freshness"] == "missing"
    assert observation["missing_reason"] == "not_in_phase1_universe"
    assert observation["anchors"] == {}


def test_read_phase1_observation_for_analyze_reports_read_failure_as_nonblocking(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_stock_sentinel.phase1_avwap.projection as projection_module

    def _raise(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(projection_module, "resolve_phase1_managed_universe", _raise)

    observation = projection_module.read_phase1_observation_for_analyze(
        db_session,
        user_id=1,
        symbol="2330.TW",
        data_date=date(2026, 6, 5),
    )

    assert observation["freshness"] == "missing"
    assert observation["missing_reason"] == "phase1_snapshot_read_failed"
    assert observation["data_quality"]["blocking"] is False


def test_read_phase1_avwap_contexts_for_daily_radar_reports_read_failure_as_nonblocking(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_stock_sentinel.phase1_avwap.projection as projection_module

    def _raise(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(projection_module, "get_phase1_avwap_snapshots", _raise)

    contexts = projection_module.read_phase1_avwap_contexts_for_daily_radar(
        db_session,
        symbols=["2330.TW"],
        data_date=date(2026, 6, 5),
    )

    context = contexts["2330.TW"]
    assert context["freshness"] == "missing"
    assert context["missing_reason"] == "phase1_snapshot_read_failed"
    assert context["applicable_consumers"] == ["daily_radar"]
    assert context["data_quality"]["blocking"] is False


def test_read_phase1_avwap_contexts_for_daily_radar_strips_internal_bars(
    db_session: Session,
) -> None:
    data_date = date(2026, 6, 5)
    upsert_phase1_avwap_snapshot(
        db_session,
        symbol="2330.TW",
        data_date=data_date,
        payload={
            "symbol": "2330.TW",
            "data_date": data_date.isoformat(),
            "holding": {"entry_date": "2026-01-15", "avg_cost": 900},
            "bars": [{"date": "2026-06-05", "close": 900, "volume": 100, "amount": 90000}],
            "anchors": {
                "entry": {
                    "available": True,
                    "anchor_date": "2026-01-15",
                    "anchor_reason": "holding_entry_date",
                    "avwap": 880,
                    "distance_to_avwap_pct": 2,
                },
                "swing_low_60d": {"avwap": 900.25},
            },
            "data_quality": {"estimated": False, "missing_reason": None},
        },
        freshness="fresh",
    )

    contexts = read_phase1_avwap_contexts_for_daily_radar(
        db_session,
        symbols=["2330.TW"],
        data_date=data_date,
    )

    assert "bars" not in contexts["2330.TW"]
    assert "holding" not in contexts["2330.TW"]
    assert "entry" not in contexts["2330.TW"]["anchors"]
    assert contexts["2330.TW"]["anchors"]["swing_low_60d"]["avwap"] == 900.25


def test_phase1_avwap_migration_creates_snapshot_table_constraints_and_indexes() -> None:
    sql = _render_migration_sql("upgrade")

    assert "CREATE TABLE phase1_avwap_snapshots" in sql
    assert "CONSTRAINT uq_phase1_avwap_symbol_date_dataset_mode UNIQUE" in sql
    assert "CONSTRAINT ck_phase1_avwap_snapshot_freshness CHECK" in sql
    assert "CREATE INDEX idx_phase1_avwap_snapshots_symbol" in sql
    assert "CREATE INDEX idx_phase1_avwap_snapshots_data_date" in sql
    assert "JSONB" in sql


def test_phase1_avwap_twse_default_migration_rekeys_existing_finmind_rows() -> None:
    upgrade_sql = _render_migration_sql("upgrade", pattern="*_update_phase1_avwap_twse_defaults.py")
    downgrade_sql = _render_migration_sql("downgrade", pattern="*_update_phase1_avwap_twse_defaults.py")

    assert "UPDATE phase1_avwap_snapshots AS legacy" in upgrade_sql
    assert "dataset = 'phase1_daily_ohlcv_amount'" in upgrade_sql
    assert "legacy.dataset = 'TaiwanStockPrice'" in upgrade_sql
    assert "jsonb_set(" in upgrade_sql
    assert "to_jsonb('phase1_daily_ohlcv_amount'::text)" in upgrade_sql
    assert "NOT EXISTS" in upgrade_sql

    assert "UPDATE phase1_avwap_snapshots AS legacy" in downgrade_sql
    assert "dataset = 'TaiwanStockPrice'" in downgrade_sql
    assert "legacy.dataset = 'phase1_daily_ohlcv_amount'" in downgrade_sql
    assert "legacy.source_provider = 'finmind'" in downgrade_sql
    assert "to_jsonb('TaiwanStockPrice'::text)" in downgrade_sql
    assert "NOT EXISTS" in downgrade_sql


def _seed_user_universe(session: Session) -> None:
    _seed_radar_symbol(session)
    session.add(UserWatchlist(user_id=1, symbol="2454.TW", sort_order=0))
    run = DailyRadarRun(
        run_date=date(2026, 6, 5),
        market="TW",
        status="completed",
        universe_count=3,
        prefilter_count=2,
        candidate_count=2,
        errors=[],
        created_at=datetime(2026, 6, 5, tzinfo=timezone.utc),
    )
    session.add(run)
    session.flush()
    _add_candidate(session, run, symbol="2317.TW", score=88)
    _add_candidate(session, run, symbol="2330.TW", score=95)
    session.flush()


def _seed_radar_symbol(session: Session) -> None:
    session.add(User(id=1, google_sub="user-1", email="user@example.com"))
    run = DailyRadarRun(run_date=date(2026, 1, 15), market="TW", status="completed", universe_count=1, prefilter_count=1, candidate_count=1, errors=[])
    session.add(run)
    session.flush()
    _add_candidate(session, run, symbol="2330.TW", score=95)
    session.flush()


def _add_candidate(session: Session, run: DailyRadarRun, *, symbol: str, score: int) -> None:
    session.add(
        DailyRadarCandidate(
            run_id=run.id,
            symbol=symbol,
            name=symbol,
            primary_bucket="price_volume_strengthening",
            secondary_buckets=[],
            observation_score=score,
            bucket_scores={},
            risk_labels=[],
            matched_rules=[],
            explanation="fixture",
            repeat_status="new",
            score_breakdown={},
            input_snapshot={},
            data_dates={"ohlcv": run.run_date.isoformat()},
        )
    )


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def _twse_payload(rows: list[list[str]]) -> dict[str, Any]:
    return {
        "stat": "OK",
        "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
        "data": rows,
    }


def _bars(end_date: date) -> list[DailyPriceBar]:
    return [
        DailyPriceBar(date(2026, 6, 1), 10, 10, 9, 10, 100, 1000),
        DailyPriceBar(date(2026, 6, 2), 11, 12, 8, 12, 100, 1200),
        DailyPriceBar(date(2026, 6, 3), 13, 15, 13, 14, 300, 4200),
        DailyPriceBar(date(2026, 6, 4), 15, 16, 15, 16, 100, 1600),
        DailyPriceBar(end_date, 17, 20, 17, 18, 100, 1800),
    ]


def _bars_until(end_date: date) -> list[DailyPriceBar]:
    return [bar for bar in _bars(date(2026, 6, 5)) if bar.trade_date <= end_date]


def _phase1_snapshot_payload(
    *,
    symbol: str,
    close: float,
    swing_distance: float,
    breakout_distance: float,
) -> dict:
    return {
        "symbol": symbol,
        "data_date": "2026-06-05",
        "dataset": DEFAULT_PHASE1_DATASET,
        "adjustment_mode": "unadjusted",
        "ohlcv": {"close": close},
        "anchors": {
            "swing_low_60d": {
                "available": True,
                "anchor_date": "2026-06-01",
                "anchor_reason": "swing_low_60d",
                "avwap": 90,
                "distance_to_avwap_pct": swing_distance,
                "source_granularity": "daily",
                "estimated": False,
            },
            "breakout_20d": {
                "available": True,
                "anchor_date": "2026-06-05",
                "anchor_reason": "breakout_20d_high",
                "avwap": 98,
                "distance_to_avwap_pct": breakout_distance,
                "source_granularity": "daily",
                "estimated": False,
            },
        },
        "data_quality": {"estimated": False, "rows_used": 60},
    }


def _load_phase1_avwap_migration(pattern: str = "*_add_phase1_avwap_snapshots.py") -> ModuleType:
    migration_paths = sorted(
        Path(__file__).parents[1].joinpath("alembic", "versions").glob(pattern)
    )
    assert len(migration_paths) == 1
    spec = importlib.util.spec_from_file_location(f"phase1_avwap_migration_{migration_paths[0].stem}", migration_paths[0])
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_migration_sql(direction: str, *, pattern: str = "*_add_phase1_avwap_snapshots.py") -> str:
    migration = _load_phase1_avwap_migration(pattern)
    buffer = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    operations = Operations(context)
    original_op = migration.op
    migration.op = operations
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op
    return buffer.getvalue()
