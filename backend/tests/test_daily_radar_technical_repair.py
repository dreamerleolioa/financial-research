from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.raw_data import (
    LocalFirstBatchTechnicalFetcher,
    YFinanceBatchTechnicalFetcher,
    ensure_daily_radar_raw_rows,
    prepare_daily_radar_raw_payloads,
)
from ai_stock_sentinel.db.models import StockRawData, TaiwanDailyBar
from ai_stock_sentinel.db.session import Base


RUN_DATE = date(2026, 9, 15)


def test_history_conflict_retains_reason_and_specific_price_evidence():
    from ai_stock_sentinel.daily_radar.technical_repair import verified_repaired_frame, TechnicalRepairRejected
    original, raw, official = _repair_fixture()
    raw = raw.loc[raw.index <= pd.Timestamp(RUN_DATE)].copy()
    day = original.index[0]
    raw.loc[day, "Adj Close"] *= 1.1
    with pytest.raises(TechnicalRepairRejected, match="^adjusted_history_changed$") as error:
        verified_repaired_frame(original, raw, official, symbol="2330.TW", run_date=RUN_DATE)
    conflict = error.value.details["conflict"]
    assert conflict["date"] == day.date().isoformat()
    assert conflict["field"] in {"Open", "High", "Low", "Close"}
    assert conflict["accepted"] != conflict["observed"]


@pytest.mark.parametrize("factor", [0.05, 0.5, 0.95, 1.0])
def test_independent_raw_adjustment_preserves_history_without_repair_heuristics(monkeypatch, factor):
    original, raw, official = _repair_fixture(factor=factor)
    before = original.copy(deep=True)
    calls = []
    def download(symbols, **kwargs):
        calls.append(kwargs)
        if kwargs.get("repair"):
            pytest.fail("verified raw adjustment must not depend on repair=True")
        return pd.concat({"2330.TW": raw if kwargs.get("auto_adjust") is False else original}, axis=1)
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    result = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None,
        official_bar_loader=lambda *args, **kwargs: {"2330.TW": official}).fetch(["2330.TW"], run_date=RUN_DATE)
    technical = result["2330.TW"]
    assert technical["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert technical["source_provenance"]["repair"]["adjustment_from_repaired_data"] is False
    assert technical["source_provenance"]["repair"]["adjustment_factor"] == pytest.approx(factor)
    assert technical["price_history"][:-1] == [{"date": index.date().isoformat(), "close": row.Close}
                                              for index, row in before.iloc[-79:].iterrows()]
    pd.testing.assert_frame_equal(original, before)
    assert len(calls) == 3


@pytest.mark.parametrize("invalid", ["history_changed", "factor_jump", "nan", "wrong_date",
                                    "wrong_units", "duplicate", "future_gap", "not_final"])
def test_independent_raw_adjustment_retains_strict_validation(invalid):
    from ai_stock_sentinel.daily_radar.technical_repair import verified_repaired_frame, TechnicalRepairRejected
    original, raw, official = _repair_fixture()
    raw = raw.loc[raw.index <= pd.Timestamp(RUN_DATE)]
    if invalid == "history_changed":
        raw.loc[original.index[0], "Adj Close"] *= 1.1
    elif invalid == "factor_jump":
        raw.loc[pd.Timestamp(RUN_DATE), "Adj Close"] *= 1.1
    elif invalid == "nan":
        raw.loc[pd.Timestamp(RUN_DATE), "Adj Close"] = float("nan")
    elif invalid == "wrong_date":
        official.trade_date = date(2026, 9, 14)
    elif invalid == "wrong_units":
        official.open *= 100
    elif invalid == "duplicate":
        raw = pd.concat([raw, raw.iloc[[-1]]])
    elif invalid == "future_gap":
        original = original.iloc[:-1]
    elif invalid == "not_final":
        official.is_final = False
    before = original.copy(deep=True)
    with pytest.raises(TechnicalRepairRejected):
        verified_repaired_frame(original, raw, official, symbol="2330.TW", run_date=RUN_DATE,
                                adjustment_from_repaired_data=False)
    pd.testing.assert_frame_equal(original, before)


def _frame(end="2026-09-14", periods=80):
    return pd.DataFrame(
        {
            "Open": [100.0 + i for i in range(periods)],
            "High": [102.0 + i for i in range(periods)],
            "Low": [99.0 + i for i in range(periods)],
            "Close": [101.0 + i for i in range(periods)],
            "Volume": [1_000_000 + i * 100 for i in range(periods)],
        },
        index=pd.bdate_range(end=end, periods=periods),
    )


def _repair_fixture(symbol="2330.TW", factor=0.95):
    original = _frame()
    repaired = _frame("2026-09-16", periods=82)
    for field in ("Open", "High", "Low", "Close"):
        repaired[field] /= factor
    repaired["Adj Close"] = repaired["Close"] * factor
    repaired["Dividends"] = 0.0
    repaired["Stock Splits"] = 0.0
    repaired["Repaired?"] = False
    target = pd.Timestamp(RUN_DATE)
    repaired.loc[target, "Repaired?"] = True
    repaired.loc[target, "Volume"] = 500_000
    official = SimpleNamespace(
        symbol=symbol,
        trade_date=RUN_DATE,
        adjustment_mode="unadjusted",
        dataset="taiwan_market_daily_ohlcv",
        market="TWO" if symbol.endswith(".TWO") else "TW",
        source_provider="tpex" if symbol.endswith(".TWO") else "twse",
        source_dataset="official_daily",
        is_final=True,
        open=repaired.loc[target, "Open"],
        high=repaired.loc[target, "High"],
        low=repaired.loc[target, "Low"],
        close=repaired.loc[target, "Close"],
        volume=2_000_000,
    )
    return original, repaired, official


def _fetch(monkeypatch, original, repaired, official, *, symbol="2330.TW", run_date=RUN_DATE,
           unrepaired=None, face_value_reports=None):
    calls = []
    official_calls = []

    def download(symbols, **kwargs):
        calls.append((list(symbols), kwargs))
        frame = original
        if kwargs.get("repair"):
            frame = repaired
        elif kwargs.get("auto_adjust") is False and unrepaired is not None:
            if isinstance(unrepaired, Exception):
                raise unrepaired
            # This fixture exercises repair-only recovery: Yahoo raw history
            # has no target-day adjustment, but can validate existing dates.
            frame = unrepaired.drop(pd.Timestamp(run_date), errors="ignore")
        return pd.concat({symbol: frame}, axis=1)

    def load_official(symbols, *, run_date):
        official_calls.append((list(symbols), run_date))
        return {symbol: official} if official is not None else {}

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    fetcher = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda _: None,
        official_bar_loader=load_official,
        face_value_reports=face_value_reports,
    )
    return fetcher.fetch([symbol], run_date=run_date), calls, official_calls


def _repair_history_gap_fixture(*, factor=1.0, symbol="5904.TWO"):
    original, repaired, official = _repair_fixture(symbol, factor=factor)
    gap_date = pd.Timestamp("2026-07-30")
    original.loc[gap_date, ["Open", "High", "Low", "Close"]] = 72.0
    original.loc[gap_date, "Volume"] = 0
    repaired.loc[gap_date, ["Open", "High", "Low", "Close"]] = 72.0 / factor
    repaired.loc[gap_date, "Adj Close"] = 72.0
    repaired.loc[gap_date, "Volume"] = 0
    repaired.loc[gap_date, "Stock Splits"] = 10.0
    unrepaired = repaired.copy()
    repaired.loc[gap_date, ["Open", "High", "Low", "Close", "Adj Close"]] = float("nan")
    return original, repaired, unrepaired, official, gap_date


@pytest.mark.parametrize("case", [
    "verified", "no_missing_prices", "conflict_before_gap", "unverified_ratio", "wrong_symbol",
    "post_event_change", "bad_target_factor",
])
def test_6949_face_value_change_requires_official_terms_and_preserves_accepted_history(monkeypatch, case):
    symbol = "6949.TW"
    original, repaired, unrepaired, official, gap = _repair_history_gap_fixture(symbol=symbol)
    accepted = original.copy(deep=True)
    pre_event = pd.Timestamp("2026-09-01")
    price_columns = ["Open", "High", "Low", "Close", "Adj Close"]
    if case in {"no_missing_prices", "conflict_before_gap"}:
        repaired.loc[gap, price_columns] = unrepaired.loc[gap, price_columns]
    if case == "conflict_before_gap":
        repaired.loc["2026-09-09", price_columns] = float("nan")
    repaired.loc[pre_event, price_columns] *= 20
    if case == "post_event_change":
        repaired.loc["2026-09-08", price_columns] *= 20
    if case == "bad_target_factor":
        repaired.loc[pd.Timestamp(RUN_DATE), "Adj Close"] *= 1.1
    requests = []

    def capture(path, params):
        requests.append((path, params))
        if path.endswith("/TWTB8U"):
            return {
                "stat": "OK", "params": params,
                "fields": ["恢復買賣日期", "股票代號", "詳細資料"],
                "data": [["115/09/07", "6949", "6949,20260827,20260907"]],
            }, {"snapshot_sha256": "publication"}
        assert path.endswith("/TWTB7U")
        return {
            "stat": "OK", "params": params,
            "fields": ["恢復買賣日期", "股票代號", "變更股票面額換股率",
                       "變更前面額", "變更後面額", "恢復買賣參考價"],
            "data": [["115/09/07", "2330" if case == "wrong_symbol" else "6949",
                      "10" if case == "unverified_ratio" else "20.00000000", "10.00", "0.50",
                      "6949  ,20260827,20260907"]],
        }, {"snapshot_sha256": "terms"}

    result, downloads, _ = _fetch(monkeypatch, original, repaired, official, symbol=symbol,
                                  unrepaired=unrepaired, face_value_reports=capture)
    technical = result[symbol]
    pd.testing.assert_frame_equal(original, accepted)
    assert len(downloads) == 4
    assert len(requests) == 2
    if case in {"unverified_ratio", "wrong_symbol", "post_event_change", "bad_target_factor"}:
        assert technical["data_dates"]["ohlcv"] == "2026-09-14"
        assert technical["refresh_diagnostics"]["is_final"] is False
        return
    assert technical["data_dates"]["ohlcv"] == str(RUN_DATE)
    assert technical["refresh_diagnostics"]["is_final"] is True
    assert technical["price_history"][:-1] == [
        {"date": str(index.date()), "close": row.Close}
        for index, row in accepted.iloc[-79:].iterrows()
    ]
    proof = technical["source_provenance"]["repair"]["face_value_change"]
    assert proof["effective_date"] == "2026-09-07"
    assert proof["exchange_ratio"] == 20
    assert proof["reconciled_dates"] == ["2026-09-01"]


@pytest.mark.parametrize("factor", [1.0, 0.95])
@pytest.mark.parametrize("missing", ["all", "Open", "Close", "Adj Close", "previous"])
def test_missing_repair_history_uses_verified_unrepaired_prices_without_replacing_history(
    monkeypatch, missing, factor
):
    original, repaired, unrepaired, official, gap_date = _repair_history_gap_fixture(factor=factor)
    if missing == "previous":
        repaired.loc[gap_date] = unrepaired.loc[gap_date]
        gap_date = original.index[-1]
        repaired.loc[gap_date, ["Open", "High", "Low", "Close", "Adj Close"]] = float("nan")
    elif missing != "all":
        repaired.loc[gap_date] = unrepaired.loc[gap_date]
        repaired.loc[gap_date, missing] = float("nan")
    # The unrepaired target is unusable; only repair supplies the daily factor.
    unrepaired.loc[pd.Timestamp(RUN_DATE), ["Open", "High", "Low", "Close", "Adj Close"]] = float("nan")
    before = original.copy(deep=True)
    result, calls, _ = _fetch(
        monkeypatch, original, repaired, official, symbol="5904.TWO", unrepaired=unrepaired,
    )
    technical = result["5904.TWO"]
    assert technical["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert technical["ohlcv"]["close"] == pytest.approx(official.close * factor)
    assert technical["ohlcv"]["volume"] == official.volume
    assert [bar["close"] for bar in technical["price_history"][:-1]] == before["Close"].tolist()[-79:]
    pd.testing.assert_frame_equal(original, before)
    repair = technical["source_provenance"]["repair"]
    assert repair["adjustment_factor"] == pytest.approx(factor)
    assert repair["adjustment_from_repaired_data"] is True
    assert repair["history_validation_fallback"] == {
        "provider": "yfinance", "repair_enabled": False,
        "data_dates": [gap_date.date().isoformat()],
    }
    assert len(calls) == 4
    assert calls[2][0] == ["5904.TWO"]
    assert calls[2][1]["repair"] is False
    assert calls[2][1]["auto_adjust"] is False
    assert calls[2][1]["actions"] is True
    assert "end" not in calls[2][1]


@pytest.mark.parametrize("invalid", [
    "only_gap_row", "missing_other_date", "nan_other_price", "nan_other_adjustment",
    "changed_other_adjusted_prices", "changed_raw_prices_same_adjusted_prices",
    "nonpositive_other_price", "infinite_other_adjustment",
])
def test_history_fallback_requires_coverage_and_agreement_for_every_original_date(monkeypatch, invalid):
    original, repaired, unrepaired, official, gap_date = _repair_history_gap_fixture()
    other_date = original.index[0]
    if invalid == "only_gap_row":
        unrepaired = unrepaired.loc[[gap_date]]
    elif invalid == "missing_other_date":
        unrepaired = unrepaired.drop(other_date)
    elif invalid == "nan_other_price":
        unrepaired.loc[other_date, "Open"] = float("nan")
    elif invalid == "nan_other_adjustment":
        unrepaired.loc[other_date, "Adj Close"] = float("nan")
    elif invalid == "changed_other_adjusted_prices":
        unrepaired.loc[other_date, "Adj Close"] *= 1.1
    elif invalid == "changed_raw_prices_same_adjusted_prices":
        # Matching adjusted history must not conceal conflicting raw prices.
        unrepaired.loc[other_date, ["Open", "High", "Low", "Close"]] *= 2
    elif invalid == "nonpositive_other_price":
        unrepaired.loc[other_date, "Close"] = 0.0
    elif invalid == "infinite_other_adjustment":
        unrepaired.loc[other_date, "Adj Close"] = float("inf")
    before = original.copy(deep=True)
    result, calls, _ = _fetch(
        monkeypatch, original, repaired, official, symbol="5904.TWO", unrepaired=unrepaired,
    )
    assert result["5904.TWO"]["data_dates"]["ohlcv"] == original.index[-1].date().isoformat()
    assert "source_provenance" not in result["5904.TWO"]
    pd.testing.assert_frame_equal(original, before)
    assert len(calls) == 4


@pytest.mark.parametrize("invalid", [
    "raw_unavailable", "missing_raw_row", "raw_missing_adjustment", "raw_nan_price",
    "raw_changed_history", "partial_repair_changed_price", "partial_repair_changed_adjustment",
    "raw_zero_price", "raw_inf_adjustment", "raw_invalid_range", "raw_boolean_price", "raw_duplicate_dates",
    "raw_unsorted_dates", "target_adjustment_nan", "changed_finite_repair_history",
])
def test_unverified_history_recovery_preserves_stale_data(monkeypatch, invalid):
    original, repaired, unrepaired, official, gap_date = _repair_history_gap_fixture()
    if invalid == "raw_unavailable":
        unrepaired = RuntimeError("source unavailable")
    elif invalid == "missing_raw_row":
        unrepaired = unrepaired.drop(gap_date)
    elif invalid == "raw_missing_adjustment":
        unrepaired = unrepaired.drop(columns="Adj Close")
    elif invalid == "raw_nan_price":
        unrepaired.loc[gap_date, "High"] = float("nan")
    elif invalid == "raw_changed_history":
        unrepaired.loc[gap_date, "Open"] += 1
    elif invalid == "partial_repair_changed_price":
        repaired.loc[gap_date] = unrepaired.loc[gap_date]
        repaired.loc[gap_date, "High"] = float("nan")
        repaired.loc[gap_date, "Open"] += 1
    elif invalid == "partial_repair_changed_adjustment":
        repaired.loc[gap_date] = unrepaired.loc[gap_date]
        repaired.loc[gap_date, "High"] = float("nan")
        repaired.loc[gap_date, "Adj Close"] *= 1.1
    elif invalid == "raw_zero_price":
        unrepaired.loc[gap_date, "Close"] = 0.0
    elif invalid == "raw_inf_adjustment":
        unrepaired.loc[gap_date, "Adj Close"] = float("inf")
    elif invalid == "raw_invalid_range":
        unrepaired.loc[gap_date, "High"] = unrepaired.loc[gap_date, "Low"] - 1.0
    elif invalid == "raw_boolean_price":
        unrepaired["Close"] = unrepaired["Close"].astype(object)
        unrepaired.loc[gap_date, "Close"] = True
    elif invalid == "raw_duplicate_dates":
        unrepaired = pd.concat([unrepaired, unrepaired.loc[[gap_date]]])
    elif invalid == "raw_unsorted_dates":
        unrepaired = unrepaired.iloc[::-1]
    elif invalid == "target_adjustment_nan":
        repaired.loc[pd.Timestamp(RUN_DATE), "Adj Close"] = float("nan")
    elif invalid == "changed_finite_repair_history":
        repaired.loc[original.index[-1], "Adj Close"] *= 1.1
    result, calls, _ = _fetch(
        monkeypatch, original, repaired, official, symbol="5904.TWO", unrepaired=unrepaired,
    )
    assert result["5904.TWO"]["data_dates"]["ohlcv"] == original.index[-1].date().isoformat()
    assert "source_provenance" not in result["5904.TWO"]
    assert len(calls) <= 4
    if invalid == "target_adjustment_nan":
        assert len(calls) == 4


@pytest.mark.parametrize("raw_available", [True, False])
def test_history_recovery_fetches_only_affected_symbols_and_keeps_other_verified_repairs(
    monkeypatch, raw_available
):
    gap_original, gap_repaired, gap_raw, gap_official, _ = _repair_history_gap_fixture()
    good_original, good_repaired, good_official = _repair_fixture()
    originals = {"5904.TWO": gap_original, "2330.TW": good_original}
    repairs = {"5904.TWO": gap_repaired, "2330.TW": good_repaired}
    calls = []

    def download(symbols, **kwargs):
        calls.append(list(symbols))
        frames = originals
        if kwargs.get("repair"):
            frames = repairs
        elif kwargs.get("auto_adjust") is False:
            if not raw_available:
                raise RuntimeError("source unavailable")
            frames = {**originals, "5904.TWO": gap_raw.drop(pd.Timestamp(RUN_DATE))}
        return pd.concat({symbol: frames[symbol] for symbol in symbols}, axis=1)

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    result = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda _: None,
        official_bar_loader=lambda *args, **kwargs: {
            "5904.TWO": gap_official, "2330.TW": good_official,
        },
    ).fetch(["5904.TWO", "2330.TW"], run_date=RUN_DATE)
    assert result["2330.TW"]["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert (result["5904.TWO"]["data_dates"]["ohlcv"] == RUN_DATE.isoformat()) is raw_available
    assert calls == [["5904.TWO", "2330.TW"]] * 4


@pytest.mark.parametrize("symbol", ["2330.TW", "3264.TWO"])
def test_repair_verifies_official_prices_keeps_adjustment_and_uses_official_volume(
    monkeypatch, symbol
):
    original, repaired, official = _repair_fixture(symbol)
    result, calls, official_calls = _fetch(
        monkeypatch, original, repaired, official, symbol=symbol
    )
    technical = result[symbol]
    assert technical["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert technical["ohlcv"]["close"] == pytest.approx(181.0)
    assert technical["ohlcv"]["volume"] == official.volume
    assert technical["price_history"][-2]["close"] == original.iloc[-1]["Close"]
    assert technical["price_history"][-1]["date"] == RUN_DATE.isoformat()
    assert len(technical["price_history"]) == 80
    assert [bar["close"] for bar in technical["price_history"][:-1]] == original["Close"].tolist()[-79:]
    provenance = technical["source_provenance"]
    assert provenance["provider"] == official.source_provider
    assert provenance["history_provider"] == "yfinance"
    assert provenance["adjustment_provider"] == "yfinance"
    assert provenance["price_basis"] == "adjusted"
    assert provenance["repair"]["official_price_provider"] == official.source_provider
    assert provenance["repair"]["volume_provider"] == official.source_provider
    assert provenance["repair"]["data_date"] == RUN_DATE.isoformat()
    assert official_calls == [([symbol], RUN_DATE)]
    assert len(calls) == 4
    assert calls[-1][1]["repair"] is True
    assert calls[-1][1]["auto_adjust"] is False
    assert calls[-1][1]["keepna"] is True
    assert "end" not in calls[-1][1]


@pytest.mark.parametrize("row_marker", ["repaired", "unchanged", "missing", "unknown"])
def test_adjustment_provenance_uses_repair_output_independently_of_row_marker(
    monkeypatch, row_marker
):
    original, repaired, official = _repair_fixture()
    if row_marker == "missing":
        repaired = repaired.drop(columns="Repaired?")
    else:
        repaired["Repaired?"] = {
            "repaired": True, "unchanged": False, "unknown": pd.NA,
        }[row_marker]
    result, calls, _ = _fetch(monkeypatch, original, repaired, official)
    technical = result["2330.TW"]
    provenance = technical["source_provenance"]["repair"]
    assert calls[-1][1]["repair"] is True
    assert provenance["adjustment_from_repaired_data"] is True
    assert provenance["adjustment_factor"] == pytest.approx(0.95)
    assert technical["ohlcv"]["close"] == pytest.approx(official.close * 0.95)
    assert [bar["close"] for bar in technical["price_history"][:-1]] == original["Close"].tolist()[-79:]


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_official", "wrong_symbol", "wrong_date", "not_final",
        "wrong_provider", "wrong_market", "wrong_dataset", "adjusted_official",
        "wrong_open", "bad_adjustment", "changed_history", "missing_history",
        "invalid_volume", "fractional_volume", "missing_target", "duplicate_target",
        "intermediate_gap",
    ],
)
def test_unverified_repair_preserves_stale_dates(monkeypatch, invalid):
    original, repaired, official = _repair_fixture()
    target = pd.Timestamp(RUN_DATE)
    if invalid == "missing_official":
        official = None
    elif invalid == "wrong_symbol":
        official.symbol = "3264.TWO"
    elif invalid == "wrong_date":
        official.trade_date = date(2026, 9, 14)
    elif invalid == "not_final":
        official.is_final = False
    elif invalid == "wrong_provider":
        official.source_provider = "unknown"
    elif invalid == "wrong_market":
        official.market = "TWO"
    elif invalid == "wrong_dataset":
        official.dataset = "unverified"
    elif invalid == "adjusted_official":
        official.adjustment_mode = "adjusted"
    elif invalid == "wrong_open":
        official.open += 1
    elif invalid == "bad_adjustment":
        repaired.loc[target, "Adj Close"] = float("nan")
    elif invalid == "changed_history":
        repaired.loc[original.index[-1], "Adj Close"] *= 1.1
    elif invalid == "missing_history":
        repaired = repaired.loc[repaired.index >= target]
    elif invalid == "invalid_volume":
        official.volume = -1
    elif invalid == "fractional_volume":
        official.volume = 1.5
    elif invalid == "missing_target":
        repaired = repaired.drop(target)
    elif invalid == "duplicate_target":
        repaired = pd.concat([repaired, repaired.loc[[target]]])
    elif invalid == "intermediate_gap":
        original = original.iloc[:-1]
    result, calls, _ = _fetch(monkeypatch, original, repaired, official)
    assert result["2330.TW"]["data_dates"]["ohlcv"] == original.index[-1].date().isoformat()
    assert "source_provenance" not in result["2330.TW"]
    assert len(calls) <= 4


def test_healthy_data_does_not_call_repair_or_official_loader(monkeypatch):
    healthy = _frame("2026-09-15")
    result, calls, official_calls = _fetch(monkeypatch, healthy, None, None)
    assert result["2330.TW"]["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert len(calls) == 1
    assert official_calls == []
    assert "source_provenance" not in result["2330.TW"]


def test_repair_preserves_exchange_timezone_and_clips_future_rows(monkeypatch):
    original, repaired, official = _repair_fixture()
    original.index = original.index.tz_localize("Asia/Taipei")
    repaired.index = repaired.index.tz_localize("Asia/Taipei")
    result, _, _ = _fetch(monkeypatch, original, repaired, official)
    assert result["2330.TW"]["price_history"][-1]["date"] == RUN_DATE.isoformat()
    assert result["2330.TW"]["ohlcv"]["close"] == pytest.approx(181.0)


def test_repair_exception_preserves_evidence_and_is_bounded(monkeypatch):
    original, _, official = _repair_fixture()
    calls = []

    def download(symbols, **kwargs):
        calls.append(kwargs)
        if kwargs.get("repair"):
            raise RuntimeError("source unavailable")
        return pd.concat({"2330.TW": original}, axis=1)

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    result = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda _: None,
        official_bar_loader=lambda *args, **kwargs: {"2330.TW": official},
    ).fetch(["2330.TW"], run_date=RUN_DATE)
    assert result["2330.TW"]["data_dates"]["ohlcv"] == "2026-09-14"
    assert len(calls) == 4


def test_malformed_recovery_response_retains_stale_evidence_and_diagnostic(monkeypatch):
    original, _, official = _repair_fixture()
    calls = []
    def download(symbols, **kwargs):
        calls.append(kwargs)
        return None if kwargs.get("auto_adjust") is False else pd.concat({"2330.TW": original}, axis=1)
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    fetcher = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None,
        official_bar_loader=lambda *a, **kw: {"2330.TW": official})
    technical = fetcher.fetch(["2330.TW"], run_date=RUN_DATE)["2330.TW"]
    assert technical["data_dates"]["ohlcv"] == "2026-09-14"
    assert "source_provenance" not in technical
    assert len(calls) == 4
    assert fetcher.diagnostics["2330.TW"]["attempts"][-1]["reason"] == "yahoo_repair_validation_unavailable"


def test_repair_only_fetches_stale_symbols_and_preserves_healthy_payload(monkeypatch):
    original, repaired, official = _repair_fixture("3264.TWO")
    healthy = _frame("2026-09-15")
    calls = []

    def download(symbols, **kwargs):
        calls.append(list(symbols))
        if len(calls) == 1:
            return pd.concat({"2330.TW": healthy, "3264.TWO": original}, axis=1, sort=True)
        return pd.concat({"3264.TWO": repaired if kwargs.get("repair") else original}, axis=1)

    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
    fetcher = YFinanceBatchTechnicalFetcher(
        name_resolver=lambda _: None,
        official_bar_loader=lambda *args, **kwargs: {"3264.TWO": official},
    )
    result = fetcher.fetch(["2330.TW", "3264.TWO"], run_date=RUN_DATE)
    assert calls == [["2330.TW", "3264.TWO"], ["3264.TWO"], ["3264.TWO"], ["3264.TWO"]]
    assert result["2330.TW"]["ohlcv"]["volume"] == healthy.iloc[-1]["Volume"]
    assert "source_provenance" not in result["2330.TW"]
    assert result["3264.TWO"]["data_dates"]["ohlcv"] == RUN_DATE.isoformat()


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("history_gap", [True, False])
@pytest.mark.parametrize("raw_history_complete", [True, False])
@pytest.mark.parametrize("staged", [True, False])
def test_production_fetcher_loads_official_archive_and_only_finalizes_verified_repair(monkeypatch, valid, history_gap, raw_history_complete, staged):
    original, repaired, official = _repair_fixture()
    unrepaired = repaired.copy()
    gap_date = pd.Timestamp("2026-07-30")
    if history_gap:
        repaired.loc[gap_date, ["Open", "High", "Low", "Close", "Adj Close"]] = float("nan")
    if not raw_history_complete:
        unrepaired = unrepaired.drop(original.index[0])
    repaired["Repaired?"] = False
    if not valid:
        official.open += 1
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[StockRawData.__table__, TaiwanDailyBar.__table__])
    try:
        with Session(engine, autoflush=False) as session:
            session.add(TaiwanDailyBar(**vars(official)))
            session.commit()

            def download(symbols, **kwargs):
                if staged:
                    assert not session.in_transaction(), "archive repair must use its in-memory snapshot"
                frame = repaired if kwargs.get("repair") else unrepaired if kwargs.get("auto_adjust") is False else original
                return pd.concat({"2330.TW": frame}, axis=1)

            monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download", download)
            fetcher = LocalFirstBatchTechnicalFetcher(session, name_resolver=lambda _: None)
            payloads = None
            if staged:
                collection = prepare_daily_radar_raw_payloads(session, RUN_DATE, ["2330.TW"],
                    technical_fetcher=fetcher)
                session.rollback()
                payloads = collection.fetch()
            rows = ensure_daily_radar_raw_rows(
                session, RUN_DATE, ["2330.TW"],
                technical_fetcher=fetcher, fetched_payloads=payloads,
            )
            stored = session.query(StockRawData).one()
            expected_final = valid and (not history_gap or raw_history_complete)
            assert stored.raw_data_is_final is expected_final
            assert len(rows) == int(expected_final)
            if expected_final:
                assert stored.technical["source_provenance"]["repair"]["volume_provider"] == "twse"
                assert stored.technical["ohlcv"]["volume"] == official.volume
                session.commit()
                session.expire_all()
                persisted = session.query(StockRawData).one().technical["source_provenance"]["repair"]
                assert persisted["data_date"] == RUN_DATE.isoformat()
                assert persisted["adjustment_from_repaired_data"] is (not raw_history_complete)
                assert persisted["adjustment_factor"] == pytest.approx(0.95)
                if raw_history_complete:
                    assert "history_validation_fallback" not in persisted
                    assert persisted["method"] == "official_final_bar_with_yahoo_raw_adjustment"
            else:
                assert stored.technical["data_dates"]["ohlcv"] == "2026-09-14"
    finally:
        engine.dispose()


@pytest.mark.parametrize("symbol, difference", [("1101.TW", 0.05), ("1216.TW", 0.30)])
def test_official_final_bar_supplies_close_missing_from_intraday_reconstruction(monkeypatch, symbol, difference):
    original, repaired, official = _repair_fixture(symbol)
    target = pd.Timestamp(RUN_DATE)
    repaired.loc[target, "Close"] -= difference
    repaired.loc[target, "Adj Close"] = repaired.loc[target, "Close"] * 0.95
    result, calls, _ = _fetch(monkeypatch, original, repaired, official, symbol=symbol)
    technical = result[symbol]
    assert technical["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    assert technical["ohlcv"]["close"] == pytest.approx(official.close * 0.95)
    assert technical["ohlcv"]["close"] != pytest.approx(repaired.loc[target, "Adj Close"])
    assert technical["ohlcv"]["volume"] == official.volume
    assert [bar["close"] for bar in technical["price_history"][:-1]] == original["Close"].tolist()[-79:]
    assert technical["source_provenance"]["repair"]["method"] == "official_final_bar_with_yahoo_adjustment"
    assert len(calls) == 4


def test_official_final_bar_supplies_full_price_range_with_verified_adjustment(monkeypatch):
    original, repaired, official = _repair_fixture()
    official.high += 1.0
    official.close = official.high
    official.low -= 0.1
    result, _, _ = _fetch(monkeypatch, original, repaired, official)
    technical = result["2330.TW"]
    assert technical["data_dates"]["ohlcv"] == RUN_DATE.isoformat()
    for field in ("open", "high", "low", "close"):
        assert technical["ohlcv"][field] == pytest.approx(getattr(official, field) * 0.95)


@pytest.mark.parametrize("run_date", [date(2026, 8, 11), date(2026, 9, 15), date(2026, 10, 12)])
def test_official_fallback_uses_each_requested_run_date(monkeypatch, run_date):
    original, repaired, official = _repair_fixture()
    original.index = pd.bdate_range(end=pd.Timestamp(run_date) - pd.offsets.BDay(1), periods=80)
    repaired.index = pd.bdate_range(end=pd.Timestamp(run_date) + pd.offsets.BDay(1), periods=82)
    official.trade_date = run_date
    target = pd.Timestamp(run_date)
    repaired.loc[target, "Close"] -= 0.1
    repaired.loc[target, "Adj Close"] = repaired.loc[target, "Close"] * 0.95
    result, _, official_calls = _fetch(monkeypatch, original, repaired, official, run_date=run_date)
    assert set(result["2330.TW"]["data_dates"].values()) == {run_date.isoformat()}
    assert result["2330.TW"]["source_provenance"]["repair"]["data_date"] == run_date.isoformat()
    assert official_calls == [(["2330.TW"], run_date)]


def test_same_day_dividend_explains_adjustment_factor_change(monkeypatch):
    original, repaired, official = _repair_fixture()
    repaired["Repaired?"] = False
    target = pd.Timestamp(RUN_DATE)
    previous = original.index[-1]
    repaired.loc[target, "Dividends"] = repaired.loc[previous, "Close"] * (1 - 0.95)
    repaired.loc[target, "Adj Close"] = repaired.loc[target, "Close"]
    result, _, _ = _fetch(monkeypatch, original, repaired, official)
    assert result["2330.TW"]["ohlcv"]["close"] == pytest.approx(official.close)
    assert result["2330.TW"]["source_provenance"]["repair"]["adjustment_factor"] == pytest.approx(1.0)
    assert result["2330.TW"]["source_provenance"]["repair"]["adjustment_from_repaired_data"] is True
    assert result["2330.TW"]["price_history"][-2]["close"] == original.loc[previous, "Close"]


def test_small_adjustment_factor_cannot_jump_without_a_dividend(monkeypatch):
    original, repaired, official = _repair_fixture(factor=1e-9)
    target = pd.Timestamp(RUN_DATE)
    repaired.loc[target, "Adj Close"] = repaired.loc[target, "Close"] * 2e-9
    result, _, _ = _fetch(monkeypatch, original, repaired, official)
    assert result["2330.TW"]["data_dates"]["ohlcv"] != RUN_DATE.isoformat()


@pytest.mark.parametrize(
    "invalid",
    ["unexplained_factor", "missing_dividend", "nan_dividend", "negative_dividend",
     "excessive_dividend", "missing_split", "nan_split", "negative_split",
     "invalid_official_range", "nan_official_price", "unsorted_history"],
)
def test_unknown_adjustment_or_invalid_official_prices_remain_non_final(monkeypatch, invalid):
    original, repaired, official = _repair_fixture()
    target = pd.Timestamp(RUN_DATE)
    if invalid == "unexplained_factor":
        repaired.loc[target, "Adj Close"] = repaired.loc[target, "Close"] * 0.5
    elif invalid == "missing_dividend":
        repaired = repaired.drop(columns="Dividends")
    elif invalid == "nan_dividend":
        repaired.loc[target, "Dividends"] = float("nan")
    elif invalid == "negative_dividend":
        repaired.loc[target, "Dividends"] = -1
    elif invalid == "excessive_dividend":
        repaired.loc[target, "Dividends"] = repaired.loc[original.index[-1], "Close"]
    elif invalid == "missing_split":
        repaired = repaired.drop(columns="Stock Splits")
    elif invalid == "nan_split":
        repaired.loc[target, "Stock Splits"] = float("nan")
    elif invalid == "negative_split":
        repaired.loc[target, "Stock Splits"] = -1
    elif invalid == "invalid_official_range":
        official.close = official.high + 1
    elif invalid == "nan_official_price":
        official.high = float("nan")
    elif invalid == "unsorted_history":
        original = original.iloc[::-1]
    result, _, _ = _fetch(monkeypatch, original, repaired, official)
    assert result["2330.TW"]["data_dates"]["ohlcv"] != RUN_DATE.isoformat()
    assert "source_provenance" not in result["2330.TW"]


@pytest.mark.parametrize("invalid", [None, "missing_terms", "wrong_low", "prior_scale", "intervening_event", "gap"])
def test_same_date_rights_recovery_keeps_the_frozen_adjusted_history(invalid):
    from ai_stock_sentinel.daily_radar.technical_repair import verified_rights_extension, TechnicalRepairRejected

    day = date(2026, 11, 26)
    previous = _frame(end="2026-11-25")
    prev = previous.iloc[-1]
    raw = {"open": 59.6, "high": 60.5, "low": 58.1, "close": 60.1, "volume": 12944382}
    terms = {"ex_date": "2026-11-27", "disclosed_on": "2026-11-17", "ratio": .06575641004, "subscription_price": 52}
    factor = (60.1 + terms["ratio"] * 52) / ((1 + terms["ratio"]) * 60.1)
    bars = [{k: prev[k.title()] for k in raw} | {"date": "2026-11-25"}, raw | {"date": str(day)}]
    observed = pd.concat([previous.iloc[[-1]], pd.DataFrame([{k.title(): v for k, v in raw.items()}], index=[pd.Timestamp(day)])])
    for key in ("Open", "High", "Low", "Close"):
        observed[key] *= factor
    if invalid == "wrong_low":
        observed.loc[pd.Timestamp(day), "Low"] += .02
    if invalid == "prior_scale":
        observed.iloc[0, observed.columns.get_loc("Close")] *= .98
    inputs = dict(run_date=day, prior=previous, observed=observed, bars=bars,
                  sessions=[row['date'] for row in bars], terms=terms, events=[])
    if invalid == "missing_terms":
        inputs["terms"] = None
    if invalid == "intervening_event":
        inputs["events"] = [{"effective_date": str(day)}]
    if invalid == "gap":
        inputs["sessions"].insert(1, "2026-11-25")
    if invalid:
        with pytest.raises(TechnicalRepairRejected):
            verified_rights_extension(**inputs)
    else:
        frame = verified_rights_extension(**inputs)
        pd.testing.assert_frame_equal(frame.iloc[:-1], previous, check_freq=False, check_dtype=False)
        assert frame.iloc[-1].Close == 60.10 and frame.iloc[-1].Volume == 12944382


@pytest.mark.parametrize("as_of_day", [26, 27])
def test_same_day_rights_recovery_binds_prior_history_and_rechecks_archives(monkeypatch, as_of_day):
    from ai_stock_sentinel.daily_radar import technical_rights_extension as extension
    from ai_stock_sentinel.daily_radar.price_acceptance import verify_signal_bars
    from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore

    symbol = "3706.TW"
    today = date(2026, 11, 26)
    previous = today - timedelta(days=1)
    frame = _frame(end=str(previous))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    store = SourceSnapshotStore(engine, clock=lambda: datetime(2026, 11, as_of_day, 8, tzinfo=timezone.utc))
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download",
                        lambda *a, **kw: pd.concat({symbol: frame}, axis=1))
    _, _, base = _repair_fixture(symbol)
    close = 60.10
    with Session(engine) as db:
        before = TaiwanDailyBar(**(vars(base) | {"trade_date": previous, "volume": int(frame.iloc[-1].Volume),
            **{k.lower(): float(frame.iloc[-1][k]) for k in extension.PRICE_FIELDS}}))
        after = TaiwanDailyBar(**(vars(base) | {"trade_date": today, "open": 59.6, "high": 60.5,
            "low": 58.1, "close": close, "volume": 12944382}))
        db.add(before)
        db.commit()
        fetcher = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None, source_store=store,
            official_bar_loader=lambda symbols, run_date: {symbol: before if run_date == previous else after})
        technical = fetcher.fetch([symbol], run_date=previous)[symbol]
        row = StockRawData(symbol=symbol, record_date=previous, technical=technical, raw_data_is_final=True)
        anchors, _ = verify_signal_bars(db, [row], run_date=previous)
        technical["source_provenance"]["official_signal_anchor"] = anchors[symbol]
        db.add(row)
        db.commit()
        frame.loc[pd.Timestamp(today)] = [float(getattr(after, str(k).lower())) for k in frame.columns]
        ratio = .06575641004
        factor = (close + 52 * ratio) / ((1 + ratio) * close)
        frame.loc[:, list(extension.PRICE_FIELDS)] *= factor
        filing = ["3706", "", "", "", "", "", "115/11/27", "", "", "", "", "", "8,500,000",
                  "6.575641004", "52", "", "115/10/27", "", ""]
        monkeypatch.setattr(extension.RecoveringResearchPriceProvider, "capture_rights_disclosures",
                            lambda self, symbol, cutoff: ({"rows": [filing] if cutoff.month == 10 else []}, {"snapshot_sha256": "synthetic"}))
        monkeypatch.setattr(extension.OfficialTradingCalendarProvider, "fetch",
                            lambda *a, **kw: SimpleNamespace(sessions=(previous, today)))
        def no_events(ticker, first, last, provider, **kw):
            assert first <= last <= date(2026, 11, as_of_day)
            return []
        monkeypatch.setattr(extension, "_events", no_events)
        payload = fetcher.fetch([symbol], run_date=today)[symbol]
        proof = payload["source_provenance"]["repair"]
        assert proof["previous_history"] == technical["source_provenance"]["accepted_adjusted_history"]
        assert payload["ohlcv"]["close"] == close
        with pytest.raises(extension.TechnicalRepairRejected, match="rights_extension_inputs_changed"):
            extension.verify_at_persistence(db, symbol, today, proof)
        db.add(after)
        db.flush()
        extension.verify_at_persistence(db, symbol, today, proof)
        after.volume += 1
        db.commit()
        with pytest.raises(extension.TechnicalRepairRejected, match="rights_extension_inputs_changed"):
            ensure_daily_radar_raw_rows(db, today, [symbol], fetched_payloads={symbol: payload})
        row.technical = technical | {"source_provenance": {}}
        db.commit()
        assert symbol not in fetcher.fetch([symbol], run_date=today)
        assert fetcher.diagnostics[symbol]["is_final"] is False
    engine.dispose()


POST_SESSION_DAY = date(2026, 12, 9)
DIVIDEND_FACTOR = (2120 - 7.000001) / 2120
FIELDS = ["Open", "High", "Low", "Close"]
POST_SESSION_RANGE = (("20261210", "20261210"),)
HISTORY_RANGES = (("20260821", "20260831"), ("20260901", "20260930"), ("20261001", "20261031"),
                  ("20261101", "20261130"), ("20261201", "20261209"))


@pytest.fixture
def action_db(monkeypatch):
    monkeypatch.setenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "true")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _post_session_prices(db, monkeypatch, symbol, *, factor=DIVIDEND_FACTOR, archive_count=None,
                         as_of=datetime(2026, 12, 10, 8, tzinfo=timezone.utc)):
    from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore

    day = POST_SESSION_DAY
    original = _frame(end=str(day))
    original.loc[original.index[-1], FIELDS] = [2110, 2135, 2100, 2120]
    observed = original.copy()
    observed[FIELDS] *= factor
    if factor == DIVIDEND_FACTOR:
        observed.loc[observed.index[-1], FIELDS] = [2103.033019, 2127.950472, 2093.066038, 2113.0]
    _, _, base = _repair_fixture(symbol)
    for index, row in (original if archive_count is None else original.tail(archive_count)).iterrows():
        db.add(TaiwanDailyBar(**(vars(base) | {"trade_date": index.date(),
            **{k.lower(): float(row[k]) for k in FIELDS}, "volume": int(row.Volume) + 123})))
    db.commit()
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download",
                        lambda *a, **kw: pd.concat({symbol: observed}, axis=1))
    store = SourceSnapshotStore(db.get_bind(), clock=lambda: as_of)
    fetcher = LocalFirstBatchTechnicalFetcher(db, source_store=store, name_resolver=lambda _: None)
    return original, observed, store, fetcher


def _cash_dividend_reports(monkeypatch, symbol, *, notice_rows=None, face_value=False, ranges=POST_SESSION_RANGE):
    """Stub transport only. Exercise exchange parsers, hashing and SQLite snapshot reads."""
    from ai_stock_sentinel.calibration import official_corporate_actions as actions, twse_rights_recovery as twse
    from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider

    code = symbol.split(".")[0]
    def request(self, getter, url, *, params):
        path = urlsplit(url).path
        if path == twse.RIGHTS_DETAIL:
            assert params == {"response": "json", "STK_NO": code, "T1": "20261210"}
            return {"stat": "OK", "fields": ["股票代號", "(每股配發現金股利)除息",
                    "A. 按普通股股東持股比例每千股無償配股", "B. 員工紅利轉增資", "C. (有償) 現金增資",
                    "每股認購金額", "按股東持股比例每千股認購"],
                    "data": [[code, "7.000001 元／股", "0 股", "0 股", "0 股", "0 元／股", "0 股"]]}
        start, end = params["startDate"], params["endDate"]
        interval = start.replace("/", ""), end.replace("/", "")
        assert interval in ranges
        if symbol.endswith(".TW"):
            fields, rows = ["恢復買賣日期", "股票代號"], []
            if path == twse.EX_RIGHTS:
                fields = ["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料"]
                rows = [["115/12/10", code, "2120", "息", f"{code},20261210"]] if notice_rows is None else notice_rows
                rows = [row for row in rows if interval[0] <= actions._roc_date(row[0]).strftime("%Y%m%d") <= interval[1]]
            elif path == twse.FACE_VALUE:
                rows = [["115/12/10", code]] if face_value else []
            else:
                assert path == twse.REDUCTION
            return {"stat": "OK", "strDate": start, "endDate": end, "fields": fields, "data": rows}
        if path == actions.TPEX_DISTRIBUTIONS:
            fields = ["除權息日期", "代號", "除權息前收盤價", "權/息", "現金股利", "每仟股無償配股",
                      "現金增資股數", "現金增資認購價", "按持股比例仟股認購"]
            rows = [["115/12/10", code, "2120", "除息", "7.000001", "0", "0", "0", "0"]] if notice_rows is None else notice_rows
            rows = [row for row in rows if interval[0] <= actions._roc_date(row[0]).strftime("%Y%m%d") <= interval[1]]
        else:
            assert path == actions.TPEX_REDUCTIONS
            fields, rows = ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資原因", "詳細資料"], []
        return {"stat": "OK", "date": f"{start}~{end}".replace("/", ""),
                "tables": [{"fields": fields, "data": rows, "totalCount": len(rows)}]}
    monkeypatch.setattr(RecoveringResearchPriceProvider, "_request", request)


def _store_prior_history(db, monkeypatch, fetcher, symbol, frame):
    previous = frame.index[-1].date()
    with monkeypatch.context() as patch:
        patch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download",
                      lambda *a, **kw: pd.concat({symbol: frame}, axis=1))
        prior = fetcher.fetch([symbol], run_date=previous)[symbol]
    assert "official_signal_anchor" not in prior["source_provenance"]
    db.add(StockRawData(symbol=symbol, record_date=previous, technical=prior, raw_data_is_final=True))
    db.commit()


@pytest.mark.parametrize("symbol,archive_count,prior_raw", [
    ("2330.TW", None, False), ("2330.TW", 2, True), ("3264.TWO", None, False), ("3264.TWO", 2, True),
])
def test_post_session_dividend_restores_history_and_replays_source_receipts(
    action_db, monkeypatch, symbol, archive_count, prior_raw,
):
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.db.models import RadarSourceSnapshot

    db, day = action_db, POST_SESSION_DAY
    original, _, store, fetcher = _post_session_prices(db, monkeypatch, symbol, archive_count=archive_count)
    if prior_raw:
        _store_prior_history(db, monkeypatch, fetcher, symbol, original.iloc[:-1])
    _cash_dividend_reports(monkeypatch, symbol)
    collection = prepare_daily_radar_raw_payloads(db, day, [symbol], technical_fetcher=fetcher)
    db.rollback()
    worker = WorkHandlers(db)
    worker.store = store
    claim = SimpleNamespace(scope={"symbol": symbol}, run_date=day)
    store.capture_operation(operation="technical-refresh-payload", params={"symbol": symbol, "run_date": str(day)},
                            fetch=lambda: {"payloads": {}, "conflicts": {}})
    payloads, _ = worker._capture_technical_payloads(collection, claim)
    assert symbol in payloads
    payload = payloads[symbol]
    source = payload["source_provenance"]
    proof = source["repair"]
    assert source["provider"] == ("twse" if symbol.endswith(".TW") else "tpex")
    assert source["history_provider"] == "yfinance_unadjusted_to_run_date"
    assert source["price_basis"] == "adjusted_price"
    assert proof["kind"] == "verified_post_session_corporate_action"
    assert proof["run_date"] == str(day) and proof["factor"] == pytest.approx(DIVIDEND_FACTOR)
    assert proof["baseline_kind"] == ("prior_accepted_history" if prior_raw else "archived_official_bars")
    assert proof["unscaled_from_date"] == str(original.index[0].date())
    assert proof["events"][0]["cash_dividend"] == 7.000001
    assert proof["official_bar"]["close"] == 2120 and proof["observed_bar"]["close"] == 2113
    assert proof["sha256"] == fingerprint({k: v for k, v in proof.items() if k != "sha256"})
    assert {urlsplit(s["source_url"]).path.rsplit("/", 1)[-1] for s in proof["sources"]} == (
        {"TWT49U", "TWT49UDetail", "TWTAUU", "TWTB8U"} if symbol.endswith(".TW") else {"exDailyQ", "revivt"})
    for receipt in proof["sources"]:
        assert store._read(db.get(RadarSourceSnapshot, receipt["snapshot_id"]))[1] == receipt
    history, _ = store._read(db.get(RadarSourceSnapshot, source["accepted_adjusted_history"]["snapshot_id"]))
    restored = pd.DataFrame(history["records"]).set_index("date")
    assert list(restored.index) == [str(d.date()) for d in original.index]
    for field in FIELDS:
        assert restored[field].tolist() == pytest.approx(original[field].tolist())
        assert payload["ohlcv"][field.lower()] == original.iloc[-1][field]
    assert restored.Volume.iloc[:-1].tolist() == original.Volume.iloc[:-1].tolist()
    assert payload["ohlcv"]["volume"] == original.Volume.iloc[-1] + 123

    store.seen.clear()
    captured_count = store.captured_count
    cached, _ = worker._capture_technical_payloads(collection, claim)
    assert store.captured_count == captured_count
    assert cached == payloads and all(store.seen[r["request_hash"]] == r for r in proof["sources"])
    row, = ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads=cached)
    assert row.raw_data_is_final and row.technical["ohlcv"]["close"] == 2120


@pytest.mark.parametrize("defect", ["snapshot_missing", "incomplete", "anchor_changed"])
def test_post_session_unusable_prior_falls_back_to_archive(action_db, monkeypatch, defect):
    db, day, symbol = action_db, POST_SESSION_DAY, "2330.TW"
    original, _, _, fetcher = _post_session_prices(db, monkeypatch, symbol)
    previous = original.index[-2].date()
    if defect == "snapshot_missing":
        db.add(StockRawData(symbol=symbol, record_date=previous, technical={}, raw_data_is_final=True))
        db.commit()
    else:
        prior = original.iloc[1:-1] if defect == "incomplete" else original.iloc[:-1]
        _store_prior_history(db, monkeypatch, fetcher, symbol, prior)
        if defect == "anchor_changed":
            bar = db.query(TaiwanDailyBar).filter_by(symbol=symbol, trade_date=previous).one()
            bar.high += 10
            db.commit()
    ranges = POST_SESSION_RANGE + HISTORY_RANGES if defect == "anchor_changed" else POST_SESSION_RANGE
    _cash_dividend_reports(monkeypatch, symbol, ranges=ranges)
    payloads = fetcher.fetch([symbol], run_date=day)
    if defect == "anchor_changed":
        assert symbol not in payloads
        assert fetcher.diagnostics[symbol]["attempts"][-1]["reason"] == "post_session_action_history_mismatch"
    else:
        assert payloads[symbol]["source_provenance"]["repair"]["baseline_kind"] == "archived_official_bars"


def test_partial_post_session_scaling_preserves_original_prefix():
    from ai_stock_sentinel.daily_radar.technical_repair import unscale_post_session_history

    factor = 0.9961427279
    frame = _frame(end="2026-11-26", periods=4)
    for field, offset in zip(FIELDS, [-5, 10, -10, 0], strict=True):
        frame[field] = [float(close + offset) for close in (1605, 1610, 1620, 1630)]
    bars = [{"date": str(index.date()), "volume": int(row.Volume),
             **{k.lower(): row[k] for k in FIELDS}} for index, row in frame.iterrows()]
    observed = frame.copy()
    observed.loc[observed.index[2:], FIELDS] *= factor
    restored, proof = unscale_post_session_history(observed, run_date=frame.index[-1].date(), bars=bars, factor=factor)
    pd.testing.assert_frame_equal(restored.iloc[:2], frame.iloc[:2], check_exact=True)
    assert restored.Close.iloc[:2].tolist() == [1605, 1610]
    pd.testing.assert_frame_equal(restored.iloc[2:], frame.iloc[2:], rtol=1e-14)
    assert proof["unscaled_from_date"] == "2026-11-25"


@pytest.mark.parametrize("missing,reason", [
    (True, "post_session_action_history_unverified"), (False, "post_session_action_history_mismatch"),
])
def test_post_session_missing_baseline_or_noncontiguous_scaling_rejects_final_row(action_db, monkeypatch, missing, reason):
    symbol, day = "2330.TW", POST_SESSION_DAY
    original, observed, _, fetcher = _post_session_prices(action_db, monkeypatch, symbol,
                                                          archive_count=2 if missing else None)
    if not missing:
        observed.loc[observed.index[-3], FIELDS] = original.iloc[-3][FIELDS]
    _cash_dividend_reports(monkeypatch, symbol, ranges=POST_SESSION_RANGE if missing else POST_SESSION_RANGE + HISTORY_RANGES)
    payloads = fetcher.fetch([symbol], run_date=day)
    assert symbol not in payloads
    diagnostics = fetcher.diagnostics[symbol]
    assert diagnostics["is_final"] is False
    assert diagnostics["attempts"][-1]["reason"] == reason
    assert ensure_daily_radar_raw_rows(action_db, day, [symbol], fetched_payloads=payloads) == []
    assert action_db.query(StockRawData).count() == 0


@pytest.mark.parametrize("prior_kind", ["none", "complete", "also_missing"])
@pytest.mark.parametrize("omitted", [-2, 35])
def test_post_session_missing_known_session_rejects_final_row(action_db, monkeypatch, prior_kind, omitted):
    from ai_stock_sentinel.daily_radar.technical_repair import TechnicalRepairRejected, unscale_post_session_history
    from ai_stock_sentinel.daily_radar.technical_rights_extension import _official_bars

    db, symbol, day = action_db, "2330.TW", POST_SESSION_DAY
    original, observed, _, fetcher = _post_session_prices(db, monkeypatch, symbol)
    missing = original.index[omitted]
    observed = observed.drop(index=missing)
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.raw_data.yf.download",
                        lambda *a, **kw: pd.concat({symbol: observed}, axis=1))
    prior = None
    if prior_kind != "none":
        prior = original.iloc[:-1]
        if prior_kind == "also_missing":
            prior = prior.drop(index=missing)
        _store_prior_history(db, monkeypatch, fetcher, symbol, prior)
    bars = _official_bars(db, symbol, original.index[0].date(), day)
    assert len(bars) == 80
    with pytest.raises(TechnicalRepairRejected, match="^post_session_action_history_unverified$"):
        unscale_post_session_history(observed, run_date=day, bars=bars, factor=DIVIDEND_FACTOR, prior=prior)
    _cash_dividend_reports(monkeypatch, symbol)
    payloads = fetcher.fetch([symbol], run_date=day)
    assert symbol not in payloads and fetcher.diagnostics[symbol]["is_final"] is False
    assert fetcher.diagnostics[symbol]["attempts"][-1]["reason"] == "post_session_action_history_unverified"
    assert ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads=payloads) == []
    assert db.query(StockRawData).filter_by(symbol=symbol, record_date=day).count() == 0


@pytest.mark.parametrize("defect", ["duplicate", "out_of_order", "previous_differs"])
def test_post_session_requires_ordered_bars_and_immediate_previous_session(defect):
    from ai_stock_sentinel.daily_radar.technical_repair import TechnicalRepairRejected, unscale_post_session_history

    original = _frame(periods=4)
    observed = original.copy()
    observed[FIELDS] *= .99
    bars = [{"date": str(index.date()), "volume": int(row.Volume), **{k.lower(): row[k] for k in FIELDS}}
            for index, row in original.iterrows()]
    if defect == "duplicate":
        bars.insert(0, bars[0])
    elif defect == "out_of_order":
        bars[0], bars[1] = bars[1], bars[0]
    else:
        del bars[-2]
    with pytest.raises(TechnicalRepairRejected, match="^post_session_action_history_unverified$"):
        unscale_post_session_history(observed, run_date=original.index[-1].date(), bars=bars, factor=.99,
                                    prior=original.iloc[:-1])


@pytest.mark.parametrize("defect,reason", [
    (None, None), ("missing_event", "post_session_action_history_mismatch"),
    ("wrong_close", "post_session_action_history_unverified"), ("tampered_high", "post_session_action_history_mismatch"),
])
def test_post_session_cold_start_preserves_verified_historical_dividend(action_db, monkeypatch, defect, reason):
    from ai_stock_sentinel.daily_radar.technical_repair import TechnicalRepairRejected
    from ai_stock_sentinel.daily_radar.technical_rights_extension import recover_post_session_corporate_action
    from ai_stock_sentinel.db.models import RadarSourceSnapshot

    db, symbol, day = action_db, "3264.TWO", POST_SESSION_DAY
    original, observed, store, fetcher = _post_session_prices(db, monkeypatch, symbol, factor=.99)
    expected = original.copy()
    expected.loc[expected.index[:20], FIELDS] *= .98
    observed.loc[observed.index[:20], FIELDS] *= .98
    notices = [["115/12/10", "3264", "2120", "除息", "21.2", "0", "0", "0", "0"]]
    if defect != "missing_event":
        close = 121 if defect == "wrong_close" else 120
        notices.append(["115/09/17", "3264", str(close), "除息", str(close * .02), "0", "0", "0", "0"])
    if defect == "tampered_high":
        observed.loc[observed.index[3], "High"] += .02
    _cash_dividend_reports(monkeypatch, symbol, ranges=POST_SESSION_RANGE + HISTORY_RANGES, notice_rows=notices)
    current = db.query(TaiwanDailyBar).filter_by(symbol=symbol, trade_date=day).one()
    if reason:
        with pytest.raises(TechnicalRepairRejected, match=f"^{reason}$"):
            recover_post_session_corporate_action(store, symbol, observed, run_date=day, current=current)
        payloads = fetcher.fetch([symbol], run_date=day)
        assert symbol not in payloads and fetcher.diagnostics[symbol]["is_final"] is False
        assert fetcher.diagnostics[symbol]["attempts"][-1]["reason"] == reason
        assert ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads=payloads) == []
        assert db.query(StockRawData).count() == 0
        return

    restored, source = recover_post_session_corporate_action(store, symbol, observed, run_date=day, current=current)
    pd.testing.assert_frame_equal(restored[FIELDS], expected[FIELDS], rtol=1e-12)
    payload = fetcher.fetch([symbol], run_date=day)[symbol]
    proof = payload["source_provenance"]["repair"]
    assert proof == source["repair"] and proof["baseline_kind"] == "archived_official_bars"
    assert proof["factor"] == pytest.approx(.99)
    event, = proof["history_events"]
    assert event["effective_date"] == "2026-09-17" and event["previous_close"] == 120
    assert event["factor"] == pytest.approx(.98)
    reports = set()
    for receipt in proof["sources"]:
        snapshot = db.get(RadarSourceSnapshot, receipt["snapshot_id"])
        assert store._read(snapshot)[1] == receipt
        params = snapshot.request["params"]
        reports.add((urlsplit(receipt["source_url"]).path.rsplit("/", 1)[-1],
                     params["startDate"].replace("/", ""), params["endDate"].replace("/", "")))
    assert reports == {(path, start, end) for path in ("exDailyQ", "revivt")
                       for start, end in POST_SESSION_RANGE + HISTORY_RANGES}
    accepted = payload["source_provenance"]["accepted_adjusted_history"]
    history, _ = store._read(db.get(RadarSourceSnapshot, accepted["snapshot_id"]))
    for field in FIELDS:
        assert [row[field] for row in history["records"]] == pytest.approx(expected[field].tolist())
    row, = ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads={symbol: payload})
    assert row.raw_data_is_final and row.technical["ohlcv"]["close"] == current.close


def test_post_session_day_twenty_backfill_includes_day_sixteen_dividend(action_db, monkeypatch):
    day, symbol = POST_SESSION_DAY, "3264.TWO"
    _, _, _, fetcher = _post_session_prices(action_db, monkeypatch, symbol,
        as_of=datetime(2026, 12, 29, 8, tzinfo=timezone.utc))
    _cash_dividend_reports(monkeypatch, symbol, ranges=(("20261210", "20261229"),), notice_rows=[
        ["115/12/25", "3264", "2120", "除息", "7.000001", "0", "0", "0", "0"],
    ])
    payload = fetcher.fetch([symbol], run_date=day)[symbol]
    proof = payload["source_provenance"]["repair"]
    assert proof["checked_through"] == str(day + timedelta(days=20))
    assert [e["effective_date"] for e in proof["events"]] == [str(day + timedelta(days=16))]
    assert proof["factor"] == pytest.approx(DIVIDEND_FACTOR)
    assert payload["ohlcv"]["close"] == 2120


@pytest.mark.parametrize("defect", ["no_events", "wrong_low", "prior_high", "wrong_previous_close",
                                    "duplicate", "face_value"])
def test_post_session_unverified_event_or_quote_never_writes_a_final_row(action_db, monkeypatch, defect):
    db, day, symbol = action_db, POST_SESSION_DAY, "2330.TW"
    _, observed, _, fetcher = _post_session_prices(db, monkeypatch, symbol)
    listing = ["115/12/10", "2330", "2120", "息", "2330,20261210"]
    notices = [listing]
    if defect == "no_events":
        notices = []
    elif defect == "wrong_low":
        observed.loc[observed.index[-1], "Low"] += .01
    elif defect == "prior_high":
        observed.loc[observed.index[-2], "High"] += .01
    elif defect == "wrong_previous_close":
        listing[2] = "2121"  # The resulting factor still matches Yahoo within price tolerance.
    elif defect == "duplicate":
        notices.append(listing)
    ranges = POST_SESSION_RANGE + HISTORY_RANGES if defect in {"prior_high", "wrong_low"} else POST_SESSION_RANGE
    _cash_dividend_reports(monkeypatch, symbol, notice_rows=notices, face_value=defect == "face_value", ranges=ranges)
    if defect != "no_events":
        monkeypatch.setattr("ai_stock_sentinel.daily_radar.technical_rights_extension.recover",
                            lambda *a, **kw: pytest.fail("a conflicting published action must reject the quote"))
    payloads = fetcher.fetch([symbol], run_date=day)
    assert symbol not in payloads and fetcher.diagnostics[symbol]["is_final"] is False
    assert ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads=payloads) == []
    assert db.query(StockRawData).count() == 0


@pytest.mark.parametrize("notice_day,effective_date", [("115/12/11", "2026-12-11"), ("116/01/01", "2027-01-01")])
def test_multiple_published_actions_use_dated_stock_and_cash_subscription_terms(action_db, monkeypatch, notice_day, effective_date):
    day, symbol = POST_SESSION_DAY, "3264.TWO"
    terms = [
        [notice_day, "3264", "1900", "除權息", "2", "0", "1000000", "1500", "50"],
        ["115/12/10", "3264", "2120", "除權息", "7", "100", "0", "0", "0"],
    ]
    stock = (2120 - 7) / (2120 * 1.1)
    issue = (1900 - 2 + 1500 * .05) / (1900 * 1.05)
    _, _, _, fetcher = _post_session_prices(action_db, monkeypatch, symbol, factor=stock * issue,
        as_of=datetime(2027, 1, 1, tzinfo=timezone.utc))
    _cash_dividend_reports(monkeypatch, symbol, notice_rows=terms, ranges=(("20261210", "20261231"), ("20270101", "20270101")))
    payload = fetcher.fetch([symbol], run_date=day)[symbol]
    repair = payload["source_provenance"]["repair"]
    assert repair["checked_through"] == "2027-01-01"
    assert len(repair["sources"]) == 4  # Distribution and reduction reports for both months.
    assert [e["effective_date"] for e in repair["events"]] == ["2026-12-10", effective_date]
    assert [e["terms"]["kind"] for e in repair["events"]] == ["stock_distribution", "cash_rights_issue"]
    assert repair["factor"] == pytest.approx(stock * issue)
    assert payload["ohlcv"]["close"] == 2120


def test_pending_dividend_detail_forwards_wait_and_partial_receipts(action_db, monkeypatch):
    from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
    from ai_stock_sentinel.calibration.twse_rights_recovery import EX_RIGHTS, RIGHTS_DETAIL
    from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy

    symbol = "2330.TW"
    _, _, store, fetcher = _post_session_prices(action_db, monkeypatch, symbol)
    _cash_dividend_reports(monkeypatch, symbol)
    capture = RecoveringResearchPriceProvider.capture_twse_report
    def capture_without_detail(provider, path, params):
        if path == RIGHTS_DETAIL:
            provider.source_store.dependencies["detail"] = store.clock().isoformat()
            raise SourceDependencyBusy(["detail"], store.clock())
        return capture(provider, path, params)
    monkeypatch.setattr(RecoveringResearchPriceProvider, "capture_twse_report", capture_without_detail)
    with pytest.raises(SourceDependencyBusy):
        fetcher.fetch([symbol], run_date=POST_SESSION_DAY)
    assert store.dependencies == {"detail": store.clock().isoformat()}
    assert store.captured_count == 1
    assert [urlsplit(receipt["source_url"]).path for receipt in store.seen.values()] == [EX_RIGHTS]


@pytest.mark.parametrize("has_intervening_session", [True, False])
def test_later_action_uses_its_own_official_previous_close(action_db, monkeypatch, has_intervening_session):
    from ai_stock_sentinel.daily_radar.trading_calendar import OfficialTradingCalendarProvider

    day, symbol, ex_date = POST_SESSION_DAY, "3264.TWO", date(2026, 12, 14)
    _, _, _, fetcher = _post_session_prices(action_db, monkeypatch, symbol, factor=(2050 - 7) / 2050,
        as_of=datetime(2026, 12, 14, 8, tzinfo=timezone.utc))
    _cash_dividend_reports(monkeypatch, symbol, ranges=(("20261210", "20261214"),), notice_rows=[
        ["115/12/14", "3264", "2050", "除息", "7", "0", "0", "0", "0"],
    ])
    sessions = (day, date(2026, 12, 11), ex_date) if has_intervening_session else (day, ex_date)
    monkeypatch.setattr(OfficialTradingCalendarProvider, "fetch", lambda *a, **kw: SimpleNamespace(sessions=sessions))
    payloads = fetcher.fetch([symbol], run_date=day)
    if has_intervening_session:
        assert payloads[symbol]["ohlcv"]["close"] == 2120
    else:
        assert symbol not in payloads and fetcher.diagnostics[symbol]["is_final"] is False


@pytest.mark.parametrize("change", ["archive_missing", "official_high_changed"])
def test_post_session_cached_repair_requires_official_candle_at_write(action_db, monkeypatch, change):
    db, day, symbol = action_db, POST_SESSION_DAY, "2330.TW"
    _, _, _, fetcher = _post_session_prices(db, monkeypatch, symbol)
    _cash_dividend_reports(monkeypatch, symbol)
    payloads = fetcher.fetch([symbol], run_date=day)
    assert symbol in payloads
    bar = db.query(TaiwanDailyBar).filter_by(symbol=symbol, trade_date=day).one()
    if change == "archive_missing":
        bar.is_final = False
    else:
        bar.high += 1
    db.commit()
    assert ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads=payloads) == []
    assert db.query(StockRawData).count() == 0


@pytest.mark.parametrize("official_available", [True, False])
def test_managed_raw_replenishes_incomplete_final_row_without_losing_verified_anchor(action_db, monkeypatch, official_available):
    from ai_stock_sentinel.daily_radar.price_acceptance import verify_signal_bars
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun

    db, day, symbol = action_db, POST_SESSION_DAY, "2330.TW"
    _, _, _, fetcher = _post_session_prices(db, monkeypatch, symbol, factor=1)
    fresh = fetcher.fetch([symbol], run_date=day)[symbol]
    row = StockRawData(symbol=symbol, record_date=day, technical=fresh, raw_data_is_final=True)
    anchors, _ = verify_signal_bars(db, [row], run_date=day)
    row.technical = fresh | {"indicators": fresh["indicators"] | {"ma60": None},
        "source_provenance": fresh["source_provenance"] | {"official_signal_anchor": anchors[symbol]}}
    if not official_available:
        db.query(TaiwanDailyBar).filter_by(symbol=symbol, trade_date=day).one().is_final = False
    db.add_all([row, DailyRadarPreparedRun(market="TW", run_date=day, selected_symbols=[symbol], universe=[])])
    db.commit()
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.pipeline_support._industry_classifications_by_symbol",
                        lambda symbols: {})
    monkeypatch.setattr("ai_stock_sentinel.data_sources.symbol_metadata._DEFAULT_RESOLVER.resolve_name", lambda _: None)
    claim = SimpleNamespace(scope={"symbol": symbol, "managed_symbols": [symbol]}, run_date=day)
    work = WorkHandlers(db).collect_managed_raw(claim)
    assert work.apply(db)["state"] == ("ready" if official_available else "waiting_provider")
    db.commit()
    assert row.technical["indicators"]["ma60"] == (fresh["indicators"]["ma60"] if official_available else None)
    assert row.technical["source_provenance"]["official_signal_anchor"] == anchors[symbol]


def test_unverified_existing_final_quote_is_excluded_from_managed_coverage(action_db, monkeypatch):
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from ai_stock_sentinel.db.models import DailyRadarPreparedRun

    db, day, symbol = action_db, POST_SESSION_DAY, "3264.TWO"
    _, _, store, _ = _post_session_prices(db, monkeypatch, symbol)
    legacy = YFinanceBatchTechnicalFetcher(name_resolver=lambda _: None).fetch([symbol], run_date=day)[symbol]
    row = StockRawData(symbol=symbol, record_date=day, technical=legacy, raw_data_is_final=True)
    db.add_all([row, DailyRadarPreparedRun(market="TW", run_date=day, selected_symbols=[symbol], universe=[])])
    db.commit()
    _cash_dividend_reports(monkeypatch, symbol, notice_rows=[])
    monkeypatch.setattr("ai_stock_sentinel.daily_radar.pipeline_support._industry_classifications_by_symbol",
                        lambda symbols: {})
    worker = WorkHandlers(db)
    worker.store = store
    work = worker.collect_managed_raw(SimpleNamespace(scope={"symbol": symbol, "managed_symbols": [symbol]}, run_date=day))
    assert work.apply(db)["state"] == "waiting_provider"
    assert ensure_daily_radar_raw_rows(db, day, [symbol], fetched_payloads={}) == []
    assert row.technical == legacy
