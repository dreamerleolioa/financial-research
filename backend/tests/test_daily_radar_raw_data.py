from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_cache_records
from ai_stock_sentinel.daily_radar.prefilter import prefilter_record
from ai_stock_sentinel.daily_radar.raw_data import (
    YFinanceBatchTechnicalFetcher,
    ensure_daily_radar_raw_rows,
)
from ai_stock_sentinel.db.models import StockRawData
from ai_stock_sentinel.db.session import Base


def _recovery_frame(end='2026-09-15', periods=80):
    dates = pd.bdate_range(end=end, periods=periods)
    return pd.DataFrame({
        'Open': [100.0 + i for i in range(periods)],
        'High': [102.0 + i for i in range(periods)],
        'Low': [99.0 + i for i in range(periods)],
        'Close': [101.0 + i for i in range(periods)],
        'Volume': [1_000_000 + i * 100 for i in range(periods)],
    }, index=dates)


def test_raw_volatility_percentiles_reach_scoring_without_temporal_evidence():
    from ai_stock_sentinel.daily_radar.raw_data import _build_technical_payload
    from ai_stock_sentinel.daily_radar.scoring import score_daily_radar_record

    record = _build_technical_payload("2330.TW", _recovery_frame(), run_date=date(2026, 9, 15))
    record.update(symbol="2330.TW", record_date="2026-09-15", institutional_flow={}, margin={})
    indicators = record["indicators"]
    atr, bandwidth = "atr_pct_percentile_60d", "bollinger_bandwidth_percentile_60d"
    assert indicators[atr] == indicators[bandwidth] == 1.7

    def squeeze():
        result = score_daily_radar_record(record)
        return "bottoming_volatility_squeeze" in result["score_breakdown"]["selection_rule_codes"]

    assert squeeze()
    record["technical_profile"] = {}
    for key, other in ((atr, bandwidth), (bandwidth, atr)):
        indicators.update({key: 0, other: None})
        assert squeeze()
        record["technical_profile"] = {"temporal_evidence": {key: 90}}
        assert not squeeze()
        record["technical_profile"] = {"temporal_evidence": {key: None}}
        assert squeeze()
        indicators[key] = None
        assert not squeeze()
        record["technical_profile"] = {}


def test_stale_batch_retries_only_stale_symbols_and_clips_future_bars(monkeypatch):
    calls = []
    def download(symbols, **kwargs):
        calls.append((symbols, kwargs))
        if len(calls) == 1:
            return pd.concat({'2330.TW': _recovery_frame(),
                              '7828.TWO': _recovery_frame('2026-09-14')}, axis=1, sort=True)
        assert symbols == ['7828.TWO']
        assert 'end' not in kwargs
        assert kwargs['auto_adjust'] is True
        return pd.concat({'7828.TWO': _recovery_frame('2026-09-16')}, axis=1)
    monkeypatch.setattr('ai_stock_sentinel.daily_radar.raw_data.yf.download', download)
    result = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None).fetch(
        ['2330.TW', '7828.TWO'], run_date=date(2026, 9, 15))
    assert len(calls) == 2
    assert all(p['data_dates']['ohlcv'] == '2026-09-15' for p in result.values())
    assert result['7828.TWO']['price_history'][-1]['date'] == '2026-09-15'
    assert all(bar['date'] <= '2026-09-15' for bar in result['7828.TWO']['price_history'])


def test_still_stale_response_has_bounded_retry_and_is_not_final(monkeypatch, db_session):
    calls = []
    def download(symbols, **kwargs):
        calls.append(kwargs)
        return pd.concat({'2330.TW': _recovery_frame('2026-09-14')}, axis=1)
    monkeypatch.setattr('ai_stock_sentinel.daily_radar.raw_data.yf.download', download)
    rows = ensure_daily_radar_raw_rows(db_session, date(2026, 9, 15), ['2330.TW'],
        technical_fetcher=YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None))
    assert rows == []
    assert len(calls) == 2
    row = db_session.query(StockRawData).one()
    assert row.raw_data_is_final is False
    assert row.technical['data_dates']['ohlcv'] == '2026-09-14'


def test_retry_failure_preserves_initial_evidence_without_finalizing(monkeypatch):
    calls = []
    def download(symbols, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError('source unavailable')
        return pd.concat({'2330.TW': _recovery_frame('2026-09-14')}, axis=1)
    monkeypatch.setattr('ai_stock_sentinel.daily_radar.raw_data.yf.download', download)
    result = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None).fetch(
        ['2330.TW'], run_date=date(2026, 9, 15))
    assert len(calls) == 2
    assert result['2330.TW']['data_dates']['ohlcv'] == '2026-09-14'


def test_refresh_escapes_yfinance_fixed_window_response_cache(monkeypatch):
    from yfinance.data import YfData
    from uuid import uuid4

    data = YfData()
    url = f'https://example.invalid/offline-cache-probe/{uuid4()}'
    upstream = [_recovery_frame('2026-09-14')]
    requests = []
    def get(url, params=None, timeout=30):
        requests.append(params)
        return pd.concat({'2330.TW': upstream[0]}, axis=1)
    monkeypatch.setattr(data, 'get', get)
    params = {'period1': '2026-05-18', 'period2': '2026-09-16'}
    data.cache_get(url, params=params)
    upstream[0] = _recovery_frame()
    def download(symbols, **kwargs):
        return (data.cache_get(url, params=params) if 'end' in kwargs
                else data.get(url, params={'period1': '2026-05-18'}))
    monkeypatch.setattr('ai_stock_sentinel.daily_radar.raw_data.yf.download', download)
    result = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None).fetch(
        ['2330.TW'], run_date=date(2026, 9, 15))
    assert result['2330.TW']['data_dates']['ohlcv'] == '2026-09-15'
    assert len(requests) == 2


def test_short_history_is_explicitly_ineligible_not_a_batch_failure():
    from ai_stock_sentinel.daily_radar import raw_data
    from types import SimpleNamespace
    from copy import deepcopy

    run_date = date(2026, 9, 15)
    payload = raw_data._build_technical_payload('3718.TWO', _recovery_frame(periods=9), run_date=run_date)
    row = SimpleNamespace(symbol='3718.TWO', record_date=run_date, technical=payload)
    assert raw_data.current_daily_radar_raw_rows([row], run_date=run_date) == []
    assert raw_data.insufficient_history_daily_radar_raw_rows([row], run_date=run_date) == [row]
    for bad in ('stale', 'unaligned', 'unknown_history', 'invalid_ohlcv', 'bad_version', 'nan_indicator'):
        technical = deepcopy(payload)
        if bad == 'stale':
            technical['data_dates']['ohlcv'] = '2026-09-14'
        elif bad == 'unaligned':
            technical['technical_profile']['data_quality']['ohlcv_aligned'] = False
        elif bad == 'unknown_history':
            technical['technical_profile']['data_quality'].pop('lookback_days_available')
        elif bad == 'invalid_ohlcv':
            technical['ohlcv']['open'] = None
        elif bad == 'nan_indicator':
            technical['indicators']['ma20'] = float('nan')
        else:
            technical['technical_profile']['version'] = 'old'
        broken = SimpleNamespace(symbol='3718.TWO', record_date=run_date, technical=technical)
        assert raw_data.insufficient_history_daily_radar_raw_rows([broken], run_date=run_date) == []


def test_empty_retry_demotes_existing_stale_final_row(db_session):
    from types import SimpleNamespace
    stale = StockRawData(symbol='2330.TW', record_date=date(2026, 9, 15),
                         technical=_technical_payload('2330.TW', date(2026, 9, 14)),
                         raw_data_is_final=True)
    db_session.add(stale)
    db_session.flush()
    rows = ensure_daily_radar_raw_rows(db_session, date(2026, 9, 15), ['2330.TW'],
        technical_fetcher=SimpleNamespace(fetch=lambda *args, **kwargs: {}))
    assert rows == []
    assert stale.raw_data_is_final is False


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine, tables=[StockRawData.__table__])
    with Session(engine, autoflush=False) as session:
        yield session


class FakeBatchFetcher:
    def __init__(self, payloads: dict[str, dict[str, Any]] | None = None) -> None:
        self.payloads = payloads or {}
        self.calls: list[tuple[list[str], date]] = []

    def fetch(self, symbols: list[str], *, run_date: date) -> dict[str, dict[str, Any]]:
        self.calls.append((list(symbols), run_date))
        return {symbol: self.payloads.get(symbol) or _technical_payload(symbol, run_date) for symbol in symbols}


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


def _add_raw_data(
    session: Session,
    *,
    symbol: str,
    record_date: date,
    is_final: bool,
    technical: dict[str, Any] | None = None,
) -> StockRawData:
    row = StockRawData(
        symbol=symbol,
        record_date=record_date,
        technical=technical or _technical_payload(symbol, record_date),
        institutional={},
        fundamental={"margin": {}},
        raw_data_is_final=is_final,
    )
    session.add(row)
    session.flush()
    return row


def test_ensure_daily_radar_raw_rows_fetches_missing_symbols_once_and_preserves_selected_order(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    _add_raw_data(db_session, symbol="2330.TW", record_date=run_date, is_final=True)
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW", "2317.TW", "2454.TW"],
        technical_fetcher=fetcher,
        institutional_payloads_by_symbol={
            "2317.TW": {
                "flow_label": "institutional_accumulation",
                "foreign_net_cumulative": 4200,
                "trust_net_cumulative": 1800,
                "three_party_net": 6500,
                "consecutive_buy_days": 5,
                "data_dates": {"institutional_flow": run_date.isoformat()},
            },
            "9999.TW": {"universe_primary_track": "price_volume"},
        },
    )

    assert fetcher.calls == [(["2317.TW", "2454.TW"], run_date)]
    assert [row.symbol for row in rows] == ["2330.TW", "2317.TW", "2454.TW"]
    assert all(row.record_date == run_date and row.raw_data_is_final for row in rows)

    loaded_records = load_daily_radar_cache_records(rows)
    loaded_by_symbol = {record["symbol"]: record for record in loaded_records}
    assert loaded_by_symbol["2317.TW"]["ohlcv"]["close"] == 106.0
    assert loaded_by_symbol["2317.TW"]["indicators"]["ma20"] == 101.0
    assert loaded_by_symbol["2317.TW"]["institutional_flow"]["foreign_net_shares"] == 4200
    assert loaded_by_symbol["2317.TW"]["data_dates"] == {
        "ohlcv": run_date.isoformat(),
        "technical_indicators": run_date.isoformat(),
        "technical_profile": run_date.isoformat(),
        "institutional_flow": run_date.isoformat(),
        "margin": run_date.isoformat(),
    }
    prefilter_result = prefilter_record(loaded_by_symbol["2317.TW"])
    assert "stale_core_data" not in {reason["code"] for reason in prefilter_result["prefilter_reasons"]}
    assert loaded_by_symbol["2454.TW"]["margin"] == {}
    assert loaded_by_symbol["2454.TW"]["data_dates"]["margin"] == run_date.isoformat()
    assert "9999.TW" not in loaded_by_symbol
    assert db_session.query(StockRawData).filter(StockRawData.symbol == "9999.TW").one_or_none() is None


def test_ensure_daily_radar_raw_rows_updates_non_final_rows_without_refetching_final_rows(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    final_row = _add_raw_data(db_session, symbol="2330.TW", record_date=run_date, is_final=True)
    draft_row = _add_raw_data(
        db_session,
        symbol="2317.TW",
        record_date=run_date,
        is_final=False,
        technical=_technical_payload("2317.TW", run_date) | {"name": "draft"},
    )
    fetcher = FakeBatchFetcher({"2317.TW": _technical_payload("2317.TW", run_date) | {"name": "finalized"}})

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW", "2317.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2317.TW"], run_date)]
    assert [row.id for row in rows] == [final_row.id, draft_row.id]
    assert rows[1].raw_data_is_final is True
    assert rows[1].technical["name"] == "finalized"


def test_ensure_daily_radar_raw_rows_does_not_call_fetcher_when_all_selected_rows_are_final(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    _add_raw_data(db_session, symbol="2330.TW", record_date=run_date, is_final=True)
    _add_raw_data(db_session, symbol="2317.TW", record_date=run_date, is_final=True)
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2317.TW", "2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == []
    assert [row.symbol for row in rows] == ["2317.TW", "2330.TW"]


def test_ensure_daily_radar_raw_rows_refetches_outdated_technical_profile(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    outdated_technical = _technical_payload("2330.TW", run_date)
    outdated_technical["technical_profile"] = {
        "version": "technical-layer-v2",
        "signal_conflicts": [{"message": "cached composite judgment"}],
    }
    existing_row = _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=outdated_technical,
    )
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert [row.id for row in rows] == [existing_row.id]
    assert rows[0].technical["technical_profile"]["version"] == "technical-layer-v5"
    assert "signal_conflicts" not in rows[0].technical["technical_profile"]


def test_ensure_daily_radar_raw_rows_refetches_incomplete_final_technical_payload(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    incomplete_technical["ohlcv"].pop("previous_close")
    existing_row = _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert [row.id for row in rows] == [existing_row.id]
    assert rows[0].technical["ohlcv"]["previous_close"] == 102.0


@pytest.mark.parametrize(
    ("path", "field"),
    [
        (("indicators",), "macd_hist_pct"),
        (("indicators",), "support_level"),
        (("indicators",), "resistance_level"),
        (("technical_profile", "formula_versions"), "metrics"),
        (("technical_profile", "data_quality"), "price_level_completed_bars_only"),
    ],
)
def test_ensure_daily_radar_raw_rows_refetches_incomplete_v4_semantic_contract(
    db_session: Session,
    path: tuple[str, ...],
    field: str,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    target: dict[str, Any] = incomplete_technical
    for key in path:
        target = target[key]
    target.pop(field)
    existing_row = _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert [row.id for row in rows] == [existing_row.id]
    assert rows[0].technical["technical_profile"]["version"] == "technical-layer-v5"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("support_level", -1.0),
        ("resistance_level", 0.0),
        ("support_level", 120.0),
    ],
)
def test_ensure_daily_radar_raw_rows_refetches_invalid_v4_price_level_contract(
    db_session: Session,
    field: str,
    value: float,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    incomplete_technical["indicators"][field] = value
    _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    fetcher = FakeBatchFetcher()

    ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]


def test_ensure_daily_radar_raw_rows_refetches_final_row_without_replay_evidence(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    incomplete_technical.pop("technical_profile")
    incomplete_technical.pop("price_history")
    _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert rows[0].technical["technical_profile"]["version"] == "technical-layer-v5"
    assert rows[0].technical["price_history"] == [{"date": run_date.isoformat(), "close": 106.0}]


@pytest.mark.parametrize(
    ("section", "field", "invalid_value"),
    [
        ("ohlcv", "close", "bad"),
        ("indicators", "ma5", "NaN"),
    ],
)
def test_ensure_daily_radar_raw_rows_refetches_non_finite_required_technical_values(
    db_session: Session,
    section: str,
    field: str,
    invalid_value: str,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    incomplete_technical[section][field] = invalid_value
    _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
    )

    assert fetcher.calls == [(["2330.TW"], run_date)]
    assert rows[0].technical[section][field] != invalid_value


def test_ensure_daily_radar_raw_rows_preserves_margin_when_repairing_existing_row(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    incomplete_technical = _technical_payload("2330.TW", run_date)
    incomplete_technical["ohlcv"].pop("previous_close")
    existing_row = _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=incomplete_technical,
    )
    existing_row.fundamental = {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": run_date.isoformat()},
    }
    db_session.flush()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=FakeBatchFetcher(),
        institutional_payloads_by_symbol={"2330.TW": {"flow_state": "technical_trigger"}},
    )

    assert rows[0].fundamental == {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": run_date.isoformat()},
    }
    assert rows[0].institutional == {"flow_state": "technical_trigger"}


def test_ensure_daily_radar_raw_rows_refreshes_existing_final_institutional_payload_without_refetch(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    existing_technical = _technical_payload("2330.TW", run_date) | {"name": "cached technical"}
    existing_row = _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=existing_technical,
    )
    existing_row.institutional = {"institutional_flow": {"flow_label": "stale"}}
    existing_row.fundamental = {"margin": {"short_balance": 123}}
    db_session.flush()
    fresh_institutional = {
        "flow_label": "institutional_accumulation",
        "same_day_actor": "foreign",
        "same_day_net_buy": 24_680.0,
        "foreign_net_shares": 24_680.0,
        "data_dates": {"institutional_flow": run_date.isoformat()},
    }
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW", "2454.TW"],
        technical_fetcher=fetcher,
        institutional_payloads_by_symbol={"2330.TW": fresh_institutional},
    )

    assert fetcher.calls == [(["2454.TW"], run_date)]
    assert [row.symbol for row in rows] == ["2330.TW", "2454.TW"]
    assert rows[0].id == existing_row.id
    assert rows[0].technical == existing_technical
    assert rows[0].fundamental == {"margin": {"short_balance": 123}}
    assert rows[0].raw_data_is_final is True
    assert rows[0].institutional == fresh_institutional

    stored_row = db_session.get(StockRawData, existing_row.id)
    assert stored_row is not None
    assert stored_row.institutional == fresh_institutional


def test_ensure_daily_radar_raw_rows_projects_fresh_full_margin_context_for_prefilter(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    technical = _technical_payload("2330.TW", run_date)
    technical["ohlcv"]["avg_volume_20"] = 4_000_000
    _add_raw_data(
        db_session,
        symbol="2330.TW",
        record_date=run_date,
        is_final=True,
        technical=technical,
    )
    fetcher = FakeBatchFetcher({"2330.TW": technical})

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
        institutional_payloads_by_symbol={
            "2330.TW": {
                "institutional_flow": {
                    "three_party_net_shares": 6_500,
                    "consecutive_positive_days": 5,
                    "flow_state": "institutional_accumulation",
                    "net_flow_to_avg_volume": 0.00325,
                },
                "data_dates": {"institutional_flow": run_date.isoformat()},
            }
        },
        margin_contexts_by_symbol={
            "2330.TW": {
                "context_type": "full_margin",
                "as_of_date": run_date.isoformat(),
                "freshness": "fresh",
                "payload": {
                    "latest_margin_balance": 1_200,
                    "latest_short_balance": 80,
                    "margin_balance_delta": 200,
                    "margin_balance_delta_pct": 2.0,
                    "short_balance_delta": 30,
                    "short_balance_delta_pct": 0.5,
                },
            }
        },
    )

    loaded = load_daily_radar_cache_records(rows)[0]
    assert loaded["margin"] == {
        "margin_balance": 1_200.0,
        "short_balance": 80.0,
        "margin_delta": 200.0,
        "margin_delta_pct": 2.0,
        "short_delta": 30.0,
        "short_delta_pct": 0.5,
        "margin_to_volume": 0.3,
        "risk_flags": [],
    }
    assert loaded["data_dates"]["margin"] == run_date.isoformat()
    assert prefilter_record(loaded)["prefilter_status"] == "accepted"
    assert fetcher.calls == []


def test_ensure_daily_radar_raw_rows_projects_fresh_full_margin_context_into_new_row(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        technical_fetcher=fetcher,
        margin_contexts_by_symbol={
            "2330.TW": {
                "context_type": "full_margin",
                "as_of_date": run_date.isoformat(),
                "freshness": "fresh",
                "payload": {
                    "latest_margin_balance": 1_200,
                    "latest_short_balance": 80,
                    "margin_balance_delta": 200,
                    "margin_balance_delta_pct": 2.0,
                    "short_balance_delta": 30,
                    "short_balance_delta_pct": 0.5,
                },
            }
        },
    )

    loaded = load_daily_radar_cache_records(rows)[0]
    assert loaded["margin"] == {
        "margin_balance": 1_200.0,
        "short_balance": 80.0,
        "margin_delta": 200.0,
        "margin_delta_pct": 2.0,
        "short_delta": 30.0,
        "short_delta_pct": 0.5,
        "margin_to_volume": 0.3,
        "risk_flags": [],
    }
    assert loaded["data_dates"]["margin"] == run_date.isoformat()
    assert fetcher.calls == [(["2330.TW"], run_date)]


def test_ensure_daily_radar_raw_rows_preserves_zero_baseline_margin_reason(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    fetcher = FakeBatchFetcher()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["4590.TW"],
        technical_fetcher=fetcher,
        margin_contexts_by_symbol={
            "4590.TW": {
                "context_type": "full_margin",
                "as_of_date": run_date.isoformat(),
                "freshness": "fresh",
                "payload": {
                    "latest_margin_balance": 262,
                    "latest_short_balance": 0,
                    "margin_balance_delta": 262,
                    "margin_balance_delta_pct": None,
                    "margin_balance_delta_pct_unavailable_reason": "baseline_zero",
                },
            }
        },
    )

    loaded = load_daily_radar_cache_records(rows)[0]
    assert loaded["margin"]["margin_delta_pct_unavailable_reason"] == "baseline_zero"
    assert "margin_delta_pct" not in loaded["margin"]
    result = prefilter_record(loaded)
    missing_fields = [
        field
        for reason in result["prefilter_reasons"]
        for field in reason.get("details", {}).get("missing_fields", [])
    ]
    assert "margin.margin_delta_pct" not in missing_fields


def test_ensure_daily_radar_raw_rows_preserves_margin_for_stale_full_margin_context(
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)
    row = _add_raw_data(db_session, symbol="2330.TW", record_date=run_date, is_final=True)
    row.fundamental = {
        "margin": {"margin_delta_pct": 1.0, "margin_to_volume": 0.2},
        "data_dates": {"margin": "2026-05-20"},
    }
    db_session.flush()

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW"],
        margin_contexts_by_symbol={
            "2330.TW": {
                "context_type": "full_margin",
                "as_of_date": "2026-05-20",
                "freshness": "stale",
                "payload": {
                    "latest_margin_balance": 1_200,
                    "margin_balance_delta_pct": 2.0,
                },
            }
        },
    )

    loaded = load_daily_radar_cache_records(rows)[0]
    assert loaded["margin"] == {"margin_delta_pct": 1.0, "margin_to_volume": 0.2}
    assert loaded["data_dates"]["margin"] == "2026-05-20"


def test_default_yfinance_batch_fetcher_uses_one_grouped_download_without_ticker_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            calls.append({"symbols": symbols, "kwargs": kwargs})
            dates = pd.bdate_range(end="2026-06-02", periods=60)
            columns = pd.MultiIndex.from_product(
                [["2330.TW", "2454.TW"], ["Open", "High", "Low", "Close", "Volume"]]
            )
            data = []
            for index in range(60):
                row = []
                for _symbol in ["2330.TW", "2454.TW"]:
                    price = 100.0 + index
                    row.extend([price - 1, price + 2, price - 3, price, 1_000_000 + index * 10_000])
                data.append(row)
            return pd.DataFrame(data, index=dates, columns=columns)

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    payloads = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda symbol: {"2330.TW": "台積電", "2454.TW": "聯發科"}.get(symbol),
    ).fetch(["2330.TW", "2454.TW"], run_date=date(2026, 6, 2))

    assert calls == [
        {
            "symbols": ["2330.TW", "2454.TW"],
            "kwargs": {
                "group_by": "ticker",
                "start": date(2026, 2, 2),
                    "end": date(2026, 6, 3),
                    "interval": "1d",
                    "auto_adjust": True,
                    "threads": True,
                "progress": False,
            },
        }
    ]
    assert payloads["2330.TW"]["ohlcv"]["close"] == 159.0
    assert payloads["2330.TW"]["name"] == "台積電"
    assert payloads["2454.TW"]["indicators"]["missing_trading_days_60"] == 0
    assert payloads["2330.TW"]["technical_profile"]["version"] == "technical-layer-v5"
    assert payloads["2330.TW"]["technical_profile"]["formula_versions"] == {
        "metrics": "technical-metrics-v5",
        "layering": "technical-layer-v5",
    }
    assert payloads["2330.TW"]["technical_profile"]["data_quality"]["data_date"] == "2026-06-02"
    assert payloads["2330.TW"]["data_dates"]["technical_profile"] == "2026-06-02"
    assert payloads["2330.TW"]["indicators"]["macd_histogram"] is not None
    assert payloads["2330.TW"]["indicators"]["macd_hist_pct"] is not None
    assert payloads["2330.TW"]["indicators"]["support_level"] == pytest.approx(136.0)
    assert payloads["2330.TW"]["indicators"]["resistance_level"] == pytest.approx(160.0)
    assert payloads["2330.TW"]["indicators"]["mfi14"] is not None
    assert payloads["2330.TW"]["indicators"]["atr14"] is not None
    assert len(payloads["2330.TW"]["price_history"]) == 60
    assert payloads["2330.TW"]["price_history"][-1] == {"date": "2026-06-02", "close": 159.0}
    assert {"ma5", "ma20", "ma60", "rsi14", "bias20", "volume_ratio"} <= set(
        payloads["2330.TW"]["indicators"]
    )


def test_yfinance_batch_fetcher_ignores_future_rows_after_run_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            columns = pd.MultiIndex.from_product([["2330.TW"], ["Open", "High", "Low", "Close", "Volume"]])
            return pd.DataFrame(
                [
                    [100.0, 103.0, 99.0, 101.0, 1_000_000],
                    [200.0, 204.0, 198.0, 202.0, 2_000_000],
                    [900.0, 999.0, 890.0, 999.0, 9_000_000],
                ],
                index=pd.to_datetime(["2026-06-01", "2026-06-02", "2026-06-03"]),
                columns=columns,
            )

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    payloads = YFinanceBatchTechnicalFetcher(name_resolver=lambda _symbol: "台積電").fetch(["2330.TW"], run_date=date(2026, 6, 2))

    assert payloads["2330.TW"]["ohlcv"]["close"] == 202.0
    assert payloads["2330.TW"]["ohlcv"]["previous_close"] == 101.0
    assert payloads["2330.TW"]["data_dates"]["ohlcv"] == "2026-06-02"
    assert payloads["2330.TW"]["price_history"] == [
        {"date": "2026-06-01", "close": 101.0},
        {"date": "2026-06-02", "close": 202.0},
    ]


def test_yfinance_batch_fetcher_does_not_project_close_fallback_levels_as_support_resistance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            dates = pd.bdate_range(end="2026-06-02", periods=60)
            columns = pd.MultiIndex.from_product([["2330.TW"], ["Open", "High", "Low", "Close", "Volume"]])
            data = []
            for index in range(60):
                price = 100.0 + index
                high = None if index == 20 else price + 2
                data.append([price - 1, high, price - 3, price, 1_000_000 + index * 10_000])
            return pd.DataFrame(data, index=dates, columns=columns)

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    payloads = YFinanceBatchTechnicalFetcher(name_resolver=lambda _symbol: "台積電").fetch(["2330.TW"], run_date=date(2026, 6, 2))

    profile = payloads["2330.TW"]["technical_profile"]
    indicators = payloads["2330.TW"]["indicators"]

    assert profile["data_quality"]["ohlcv_aligned"] is False
    assert profile["data_quality"]["price_level_basis"] == "close_fallback"
    assert payloads["2330.TW"]["technical_profile"]["primary_score_inputs"]["support_resistance"]["state"] == "missing"
    assert indicators["support"] is None
    assert indicators["resistance"] is None
    assert indicators["support_level"] is None
    assert indicators["resistance_level"] is None


def test_empty_yfinance_symbol_response_does_not_create_or_finalize_raw_data(
    monkeypatch: pytest.MonkeyPatch,
    db_session: Session,
) -> None:
    run_date = date(2026, 6, 2)

    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            columns = pd.MultiIndex.from_product(
                [["2330.TW", "2454.TW"], ["Open", "High", "Low", "Close", "Volume"]]
            )
            return pd.DataFrame(
                [[100.0, 103.0, 99.0, 101.0, 1_000_000, None, None, None, None, None]],
                index=pd.to_datetime(["2026-06-02"]),
                columns=columns,
            )

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    rows = ensure_daily_radar_raw_rows(
        db_session,
        run_date,
        ["2330.TW", "2454.TW"],
        technical_fetcher=YFinanceBatchTechnicalFetcher(name_resolver=lambda symbol: "台積電" if symbol == "2330.TW" else None),
    )

    stored_rows = db_session.query(StockRawData).filter(StockRawData.record_date == run_date).all()
    assert rows == []
    assert [(row.symbol, row.raw_data_is_final) for row in stored_rows] == [("2330.TW", True)]


def test_yfinance_batch_fetcher_drops_non_finite_price_history_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            columns = pd.MultiIndex.from_product([["00882.TW"], ["Open", "High", "Low", "Close", "Volume"]])
            return pd.DataFrame(
                [
                    [10.0, 11.0, 9.0, 10.5, 1_000_000],
                    [10.5, 11.5, 10.0, float("nan"), 1_100_000],
                    [11.0, 12.0, 10.5, 11.5, 1_200_000],
                ],
                index=pd.to_datetime(["2026-06-10", "2026-06-11", "2026-06-12"]),
                columns=columns,
            )

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    payloads = YFinanceBatchTechnicalFetcher(name_resolver=lambda _symbol: "中信中國高股息").fetch(["00882.TW"], run_date=date(2026, 6, 12))

    assert payloads["00882.TW"]["ohlcv"]["close"] == 11.5
    assert payloads["00882.TW"]["name"] == "中信中國高股息"
    assert payloads["00882.TW"]["price_history"] == [
        {"date": "2026-06-10", "close": 10.5},
        {"date": "2026-06-12", "close": 11.5},
    ]


def test_yfinance_batch_fetcher_does_not_label_trailing_incomplete_row_as_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYFinance:
        def download(self, symbols: list[str], **kwargs: Any) -> pd.DataFrame:
            dates = pd.bdate_range(end="2026-06-12", periods=61)
            columns = pd.MultiIndex.from_product(
                [["2330.TW"], ["Open", "High", "Low", "Close", "Volume"]]
            )
            data = []
            for index in range(60):
                price = 100.0 + index
                data.append([price - 1, price + 2, price - 3, price, 1_000_000 + index])
            data.append([160.0, 163.0, 159.0, float("nan"), 1_100_000])
            return pd.DataFrame(data, index=dates, columns=columns)

        def Ticker(self, symbol: str) -> object:
            raise AssertionError(f"per-symbol yfinance Ticker call is forbidden: {symbol}")

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf", FakeYFinance())

    payloads = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda _symbol: "台積電"
    ).fetch(["2330.TW"], run_date=date(2026, 6, 12))

    assert payloads["2330.TW"]["data_dates"]["ohlcv"] == "2026-06-11"
    assert payloads["2330.TW"]["ohlcv"]["close"] == 159.0
    assert payloads["2330.TW"]["price_history"][-1] == {
        "date": "2026-06-11",
        "close": 159.0,
    }
