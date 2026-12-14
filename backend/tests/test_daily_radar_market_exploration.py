from datetime import date, timedelta
from types import SimpleNamespace
import pytest

from ai_stock_sentinel.daily_radar import market_exploration
from ai_stock_sentinel.daily_radar.market_exploration import build_market_exploration, build_turnover_contexts
from ai_stock_sentinel.daily_radar.pipeline_support import _capped_daily_radar_universe
from ai_stock_sentinel.daily_radar.universe import DailyRadarUniverseEntry


def _bars(symbol="1234.TW", count=70):
    days = []
    day = date(2026, 6, 1)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return [SimpleNamespace(
        symbol=symbol, trade_date=day, market="TWO" if symbol.endswith(".TWO") else "TW",
        close=50 + i * .5, open=50 + i * .5, high=51 + i * .5, low=49 + i * .5,
        volume=20_000_000 if i == count - 1 else 10_000_000, amount=1_000_000_000,
        is_final=True, dataset="taiwan_market_daily_ohlcv", adjustment_mode="unadjusted",
    ) for i, day in enumerate(days)]


def _with_market_reference(bars):
    """Provide the other market's calendar without adding stock candidates."""
    references = {}
    for bar in bars:
        market = "TWO" if bar.market == "TW" else "TW"
        references[(market, bar.trade_date)] = SimpleNamespace(**(vars(bar) | {
            "symbol": "0050.TW" if market == "TW" else "006201.TWO", "market": market,
        }))
    return list(bars) + list(references.values())


def _setup_bars(symbol="1234.TW", count=65, *, turnover=80, ratio=1.25):
    bars = _bars(symbol, count)
    for bar in bars:
        bar.open = bar.close = 50
        bar.low, bar.high = 49, 51
        bar.amount = turnover * 1_000_000
        bar.volume = 1_000_000
    bars[-1].close = 51
    bars[-1].volume *= ratio
    return bars


def _trust_flows(bars, net=(0, 0, -100, 500, 600)):
    return [SimpleNamespace(symbol=bar.symbol, trade_date=bar.trade_date, investment_trust_net_shares=value)
            for bar, value in zip(bars[-5:], net, strict=True)]


@pytest.mark.parametrize("turnover", [59.999, 60, 80, 149.999, 150])
def test_layered_liquidity_keeps_early_setups_separate_from_momentum(turnover):
    bars = _setup_bars(turnover=turnover)
    trend = _bars("5678.TW", 65)
    for bar in trend:
        bar.amount = turnover * 1_000_000
    entries, audit = build_market_exploration(_with_market_reference(bars + trend), run_date=bars[-1].trade_date)
    assert audit["exploration_version"] == "market-exploration-v2"
    if turnover < 60:
        assert entries == []
        assert audit["excluded_symbol_reasons"] == {
            symbol: "baseline_liquidity_or_price" for symbol in ("1234.TW", "5678.TW")
        }
        return
    early = {"market_bottoming_squeeze", "market_support_retest"}
    momentum = {"market_trend", "market_price_volume"}
    tracks = {row.symbol: set(row.tracks) for row in entries}
    if turnover < 150:
        assert tracks == {"1234.TW": early}
    else:
        assert tracks == {"1234.TW": early | momentum, "5678.TW": momentum}


def test_exploration_limits_rank_ties_and_prevents_double_counting_across_tracks():
    bars = [bar for i in reversed(range(45)) for bar in _setup_bars(f"{1000+i}.TW", turnover=150)]
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert audit["track_counts"] == {"market_trend": 40, "market_price_volume": 40,
                                     "market_bottoming_squeeze": 35, "market_support_retest": 35}
    assert audit["discovered_symbol_count"] == len(entries) == 40
    assert [row.symbol for row in entries] == [f"{1000+i}.TW" for i in range(40)]
    for track, count in audit["track_counts"].items():
        metrics = [row.track_metrics[track] for row in entries if track in row.tracks]
        assert [item["rank"] for item in metrics] == list(range(1, count+1))
        assert all(item["score"] > 0 and item["discovery_only"] for item in metrics)
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date, track_limit=2)
    assert [row.symbol for row in entries] == ["1000.TW", "1001.TW"]
    assert set(audit["track_counts"].values()) == {2}


@pytest.mark.parametrize("count,ratio,matched", [
    (20, 1.25, False), (21, 1.15, False), (21, 2.4, False), (59, 1.25, False),
    (60, 1.15, True), (60, 2.4, True), (60, 1.149, False), (60, 2.401, False),
])
def test_bottoming_squeeze_needs_history_and_orderly_volume_even_for_close_only_bars(count, ratio, matched):
    bars = _setup_bars(count=count, ratio=ratio)
    for bar in bars:
        del bar.open, bar.high, bar.low
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert [row.tracks for row in entries] == ([("market_bottoming_squeeze",)] if matched else [])
    if count < 21:
        assert audit["excluded_symbol_reasons"]["1234.TW"] == "insufficient_exploration_history"


@pytest.mark.parametrize(("close", "matched"), [(43.99, False), (44, True), (56, True), (56.01, False)])
def test_bottoming_squeeze_requires_close_within_twelve_percent_of_ma60(close, matched):
    bars = _setup_bars(count=60)
    # The two boundary cases both have MA60 = 50, with a rising close above MA5 and MA10.
    prices = ([53] * 40 + [45] + [44] * 17 + [43] if close < 50 else [44] + [50] * 58)
    for bar, price in zip(bars, [*prices, close], strict=True):
        bar.open = bar.low = bar.high = bar.close = price
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert audit["eligible_symbol_count"] == 1
    assert [row.tracks for row in entries] == ([("market_bottoming_squeeze",)] if matched else [])


def test_bottoming_squeeze_can_use_60d_volume_contraction_but_rejects_overheating():
    bars = _setup_bars(count=60)
    bars[-15].low = bars[-15].close = 42
    day = bars[-1].trade_date
    assert build_market_exploration(_with_market_reference(bars), run_date=day)[0] == []
    for bar in bars[:-20]:
        bar.volume *= 2
    entries, _ = build_market_exploration(_with_market_reference(bars), run_date=day)
    assert entries[0].tracks == ("market_bottoming_squeeze",)
    bars[-1].high = bars[-1].close = 57
    assert build_market_exploration(_with_market_reference(bars), run_date=day)[0] == []


@pytest.mark.parametrize("count,close,matched", [(64, 20, False), (65, 19.99, False), (65, 20, True)])
def test_support_retest_can_use_close_only_bars_at_the_price_floor(count, close, matched):
    bars = _setup_bars(count=count, ratio=1, turnover=60)
    for bar in bars:
        bar.close = close
        del bar.open, bar.high, bar.low
    entries, _ = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert [row.tracks for row in entries] == ([("market_support_retest",)] if matched else [])


@pytest.mark.parametrize("ratio,matched", [(0.65, True), (1.5, True), (0.649, False), (1.501, False)])
def test_support_retest_accepts_lower_shadow_at_ma60_only_with_orderly_volume(ratio, matched):
    bars = _setup_bars(ratio=ratio)
    for bar in bars[:-20]:
        bar.open = bar.high = bar.low = bar.close = 41
    bars[-1].open, bars[-1].high, bars[-1].low, bars[-1].close = 45, 45, 42, 44
    entries, _ = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert [row.tracks for row in entries] == ([("market_support_retest",)] if matched else [])
    if matched:
        assert entries[0].track_metrics["market_support_retest"]["support"] == "ma60"


def test_support_retest_rejects_a_rebound_closing_just_below_the_tested_average():
    bars = _setup_bars(ratio=1)
    # MA20 is above MA60. Only MA20 is touched, and the close is ~0.2% below it.
    for bar in bars[:-20]:
        bar.open = bar.low = bar.high = bar.close = 41
    bars[-1].open, bars[-1].close = 49.5, 49.9
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert audit["eligible_symbol_count"] == 1
    assert entries == []


def test_support_retest_must_hold_the_tested_average_and_show_a_recovery():
    bars = _setup_bars(ratio=1)
    for bar in bars[:-20]:
        bar.open = bar.high = bar.low = bar.close = 41
    day = bars[-1].trade_date
    # Close above MA60, but only MA20 was tested and that support failed.
    bars[-1].open, bars[-1].close, bars[-1].low = 49, 49.5, 49
    assert build_market_exploration(_with_market_reference(bars), run_date=day)[0] == []
    bars[-1].open, bars[-1].close, bars[-1].high = 52, 50, 53
    assert build_market_exploration(_with_market_reference(bars), run_date=day)[0] == []
    bars[-1].low = 47
    entries, _ = build_market_exploration(_with_market_reference(bars), run_date=day)
    assert entries[0].tracks == ("market_support_retest",)


def test_exploration_finds_stock_without_existing_raw_data_or_institutional_leadership():
    bars = _bars()
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert [entry.symbol for entry in entries] == ["1234.TW"]
    assert "market_trend" in entries[0].tracks
    assert "market_price_volume" in entries[0].tracks
    assert entries[0].track_metrics["market_trend"]["adjustment_mode"] == "unadjusted"
    assert audit["eligible_symbol_count"] == 1


def test_exploration_rejects_incomplete_series_and_suspected_corporate_action():
    bars = _bars()
    broken = _bars("5678.TW")
    broken.pop(35)
    jump = _bars("6789.TW")
    jump[-1].close *= .5
    entries, audit = build_market_exploration(_with_market_reference(bars + broken + jump), run_date=bars[-1].trade_date)
    assert [entry.symbol for entry in entries] == ["1234.TW"]
    assert audit["excluded_symbol_reasons"]["5678.TW"] == "history_gap"
    assert audit["excluded_symbol_reasons"]["6789.TW"] == "price_discontinuity"


def test_exploration_excludes_future_nonfinal_and_unsupported_products():
    bars = _bars()
    future = _bars("5678.TW")
    future[-1].trade_date = bars[-1].trade_date + timedelta(days=1)
    nonfinal = _bars("6789.TW")
    nonfinal[-1].is_final = False
    entries, audit = build_market_exploration(_with_market_reference(bars + future + nonfinal + _bars("0050.TW")), run_date=bars[-1].trade_date)
    assert [entry.symbol for entry in entries] == ["1234.TW"]
    assert audit["excluded_symbol_reasons"]["5678.TW"] == "current_day_missing"


def test_capping_reserves_discovery_seats_instead_of_slicing_institutional_first():
    entries = [DailyRadarUniverseEntry(symbol=f"{1000+i}.TW", rank=i+1, primary_track="foreign_same_day",
                tracks=("foreign_same_day",)) for i in range(10)]
    entries.append(DailyRadarUniverseEntry(symbol="5678.TW", rank=11, primary_track="market_trend", tracks=("market_trend",)))
    capped = _capped_daily_radar_universe(entries, max_symbols=2)
    assert [row.symbol for row in capped] == ["1000.TW", "5678.TW"]


def test_exploration_fails_closed_when_actual_turnover_is_missing():
    bars = _bars()
    bars[-2].amount = None
    entries, audit = build_market_exploration(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert entries == []
    assert audit["excluded_symbol_reasons"]["1234.TW"] == "turnover_missing"


def test_turnover_uses_actual_amount_and_does_not_estimate_across_missing_sessions():
    bars = _bars()
    contexts = build_turnover_contexts(_with_market_reference(bars), run_date=bars[-1].trade_date)
    assert contexts["1234.TW"]["avg_turnover_value_million"] == 1000
    broken = _bars("5678.TW")
    broken.pop(-3)
    contexts = build_turnover_contexts(_with_market_reference(bars + broken), run_date=bars[-1].trade_date)
    assert contexts["5678.TW"]["missing_reason"] == "turnover_history_gap"
    assert "avg_turnover_value_million" not in contexts["5678.TW"]


@pytest.mark.parametrize("missing_market", ["TW", "TWO"])
def test_entire_market_missing_session_cannot_compress_exploration_or_turnover(missing_market):
    bars = _bars() + _bars("5678.TWO")
    missing_day = bars[66].trade_date
    run_date = bars[69].trade_date
    incomplete = [bar for bar in bars if not (bar.market == missing_market and bar.trade_date == missing_day)]
    entries, audit = build_market_exploration(incomplete, run_date=run_date)
    assert entries == []
    assert audit["missing_market_dates"] == {missing_day.isoformat(): [missing_market]}
    contexts = build_turnover_contexts(incomplete, run_date=run_date)
    assert all(context["missing_reason"] == "market_archive_history_gap" for context in contexts.values())
    assert all("avg_turnover_value_million" not in context for context in contexts.values())
    assert len(contexts["1234.TW"]["source_dates"]) == 20
    assert missing_day.isoformat() in contexts["1234.TW"]["source_dates"]


def test_gap_outside_twenty_day_window_does_not_invalidate_actual_turnover():
    bars = _bars() + _bars("5678.TWO")
    missing_day = bars[20].trade_date
    incomplete = [bar for bar in bars if not (bar.market == "TWO" and bar.trade_date == missing_day)]
    entries, audit = build_market_exploration(incomplete, run_date=bars[69].trade_date)
    assert entries == []
    assert missing_day.isoformat() in audit["missing_market_dates"]
    contexts = build_turnover_contexts(incomplete, run_date=bars[69].trade_date)
    assert contexts["1234.TW"]["avg_turnover_value_million"] == 1000


def test_nonfinal_market_session_does_not_satisfy_archive_history():
    bars = _bars() + _bars("5678.TWO")
    missing_day = bars[66].trade_date
    for bar in bars:
        if bar.market == "TWO" and bar.trade_date == missing_day:
            bar.is_final = False
    entries, audit = build_market_exploration(bars, run_date=bars[69].trade_date)
    assert entries == []
    assert audit["missing_market_dates"] == {missing_day.isoformat(): ["TWO"]}


@pytest.mark.parametrize("missing_market", ["TW", "TWO"])
def test_turnover_alone_rejects_missing_entire_market_session(missing_market):
    bars = _bars() + _bars("5678.TWO")
    missing_day = bars[66].trade_date
    incomplete = [bar for bar in bars if not (bar.market == missing_market and bar.trade_date == missing_day)]
    contexts = build_turnover_contexts(incomplete, run_date=bars[69].trade_date)
    assert contexts["1234.TW"]["missing_reason"] == "market_archive_history_gap"
    assert contexts["5678.TWO"]["missing_reason"] == "market_archive_history_gap"
    assert all("avg_turnover_value_million" not in context for context in contexts.values())


def test_session_with_only_nonfinal_rows_in_both_markets_stays_in_required_calendar():
    bars = _bars() + _bars("5678.TWO")
    missing_day = bars[66].trade_date
    for bar in bars:
        if bar.trade_date == missing_day:
            bar.is_final = False
    entries, audit = build_market_exploration(bars, run_date=bars[69].trade_date)
    assert entries == []
    assert audit["missing_market_dates"] == {missing_day.isoformat(): ["TW", "TWO"]}


def test_early_trust_ranks_by_three_day_buying_relative_to_average_volume_then_streak_and_symbol():
    bars, flows = [], []
    for symbol, volume, net in [
        ("4321.TW", 10_000_000, (0, 0, 0, 2000, 3000)),
        ("3456.TW", 1_000_000, (0, 0, -100, 500, 600)),
        ("2345.TW", 1_000_000, (100, 100, 100, 400, 500)),
        ("1234.TW", 1_000_000, (100, 100, 100, 400, 500)),
    ]:
        rows = _setup_bars(symbol, count=20)
        for row in rows:
            row.volume = volume
        bars.extend(rows)
        flows.extend(_trust_flows(rows, net))
    entries, audit = market_exploration.build_trust_early_accumulation(
        _with_market_reference(bars), flows, run_date=bars[-1].trade_date, track_limit=3,
    )
    assert [entry.symbol for entry in entries] == ["1234.TW", "2345.TW", "3456.TW"]
    assert audit["track_counts"] == {"trust_early_accumulation": 3}
    metrics = [entry.track_metrics["trust_early_accumulation"] for entry in entries]
    assert [item["consecutive_buy_days"] for item in metrics] == [5, 5, 2]
    assert [item["score"] for item in metrics] == [0.001] * 3
    assert all(item["discovery_only"] and item["avg_turnover_value_million"] == 80 for item in metrics)


def test_early_trust_limits_to_35_and_excludes_individual_history_gaps_before_ranking():
    bars, flows = [], []
    for i in range(39):
        rows = _setup_bars(f"{1000+i}.TW", count=20, turnover=59.999 if i == 0 else 60)
        daily = _trust_flows(rows)
        if i == 1:
            daily.pop(0)
        if i == 2:
            rows.pop(0)
        bars.extend(rows)
        flows.extend(daily)
    entries, audit = market_exploration.build_trust_early_accumulation(
        _with_market_reference(bars), flows, run_date=bars[-1].trade_date,
    )
    assert [row.symbol for row in entries] == [f"{1000+i}.TW" for i in range(3, 38)]
    assert audit["excluded_symbol_reasons"] == {
        "1000.TW": "baseline_liquidity_or_price", "1001.TW": "institutional_history_gap",
        "1002.TW": "price_history_gap",
    }


@pytest.mark.parametrize("net", [
    (0, 0, 100, 0, 200), (0, 0, 100, 200, -1), (0, 0, -300, 100, 200), (None, 0, 0, 100, 200),
])
def test_early_trust_requires_complete_net_shares_current_streak_and_positive_three_day_total(net):
    bars = _setup_bars()
    entries, audit = market_exploration.build_trust_early_accumulation(
        _with_market_reference(bars), _trust_flows(bars, net), run_date=bars[-1].trade_date,
    )
    assert entries == []
    assert audit["status"] == "completed"


@pytest.mark.parametrize("field,value", [
    ("amount", None), ("amount", 0), ("volume", None), ("close", 62.5), ("is_final", False),
])
def test_early_discovery_fails_closed_on_invalid_bar_or_25_percent_jump(field, value):
    bars = _setup_bars()
    setattr(bars[-4], field, value)
    day = bars[-1].trade_date
    all_bars = _with_market_reference(bars + _setup_bars("0050.TW"))
    assert build_market_exploration(all_bars, run_date=day)[0] == []
    assert market_exploration.build_trust_early_accumulation(all_bars, _trust_flows(bars), run_date=day)[0] == []


def test_missing_amount_field_excludes_only_the_affected_symbol():
    bars, other = _setup_bars(), _setup_bars("5678.TW")
    del bars[-2].amount
    day = bars[-1].trade_date
    all_bars = _with_market_reference(bars + other)
    for entries, audit in (
        build_market_exploration(all_bars, run_date=day),
        market_exploration.build_trust_early_accumulation(
            all_bars, _trust_flows(bars) + _trust_flows(other), run_date=day,
        ),
    ):
        assert [row.symbol for row in entries] == ["5678.TW"]
        assert audit["excluded_symbol_reasons"] == {"1234.TW": "turnover_missing"}


def test_early_trust_does_not_replace_missing_flows_with_older_or_future_sessions():
    bars = _setup_bars(count=22)
    flows = _trust_flows(bars[:-1]) + _trust_flows(bars)
    day = bars[-2].trade_date
    for flow in flows:
        if flow.trade_date == day:
            flow.is_final = False
    entries, audit = market_exploration.build_trust_early_accumulation(
        _with_market_reference(bars), flows, run_date=day,
    )
    assert entries == []
    assert audit["missing_session_dates"] == [day.isoformat()]


@pytest.mark.parametrize("count,defect", [
    (20, None), (65, None), (65, "no_buy"), (65, "missing"), (65, "invalid"), (65, "old"),
])
def test_load_local_archives_isolates_five_day_trust_from_price_and_scaled_tracks(count, defect):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from ai_stock_sentinel.daily_radar.institutional_flow import InstitutionalFlowRow, InstitutionalReport
    from ai_stock_sentinel.daily_radar.institutional_flow_repository import archive_institutional_report
    from ai_stock_sentinel.db.models import TaiwanDailyBar, TaiwanInstitutionalFlow, TaiwanInstitutionalReportSnapshot
    from ai_stock_sentinel.db.session import Base

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[TaiwanDailyBar.__table__, TaiwanInstitutionalReportSnapshot.__table__,
                                             TaiwanInstitutionalFlow.__table__])
    bars = _setup_bars(count=count, ratio=1)
    # Only the intraday low touches support. A close-only SQL projection would miss it.
    bars[-1].low, bars[-1].close, bars[-1].high = 50, 53, 54
    with Session(engine) as session:
        for bar in _with_market_reference(bars):
            session.add(TaiwanDailyBar(**vars(bar), source_provider="fixture", source_dataset="fixture"))
        for bar in bars[-6:]:
            for market, symbol in (("TW", "1234.TW"), ("TWO", "6488.TWO")):
                if defect == "missing" and market == "TWO" and bar == bars[-3]:
                    continue
                net = 0 if defect == "no_buy" else 200
                report = InstitutionalReport(
                    market=market, trade_date=bar.trade_date, source_provider="fixture", source_dataset="fixture",
                    rows=(InstitutionalFlowRow(symbol, market, None, bar.trade_date, 0, net, 0, net),),
                )
                snapshot = archive_institutional_report(session, report)
                if market == "TW" and ((defect == "invalid" and bar == bars[-1]) or (defect == "old" and bar == bars[-6])):
                    snapshot.payload_hash = "0" * 64
        session.flush()
        entries, audit = market_exploration.load_market_exploration(session, run_date=bars[-1].trade_date)
    engine.dispose()
    assert [entry.symbol for entry in entries] == ["1234.TW"]
    early = audit["trust_early_accumulation"]
    tracks = set(entries[0].tracks)
    assert audit["discovered_symbol_count"] == 1
    if defect in {"missing", "invalid"}:
        assert "trust_early_accumulation" not in audit["track_counts"]
    else:
        assert audit["track_counts"]["trust_early_accumulation"] == int(defect != "no_buy")
    assert audit["track_counts"]["market_support_retest"] == int(count >= 65)
    if count >= 65:
        assert "market_support_retest" in tracks
    else:
        assert tracks == {"trust_early_accumulation"}
    if defect == "missing":
        assert early["status"] == "insufficient_institutional_history"
        assert early["missing_session_dates"] == [bars[-3].trade_date.isoformat()]
    elif defect == "invalid":
        assert early["status"] == "archive_invalid"
        assert early["code"] == "institutional_archive_snapshot_payload_hash_mismatch"
    else:
        assert early["status"] == "completed"
    assert ("trust_early_accumulation" in tracks) == (defect not in {"missing", "invalid", "no_buy"})
    assert audit["scaled_accumulation"]["status"] == (
        "insufficient_history" if count < 60 else "archive_invalid" if defect in {"old", "invalid"}
        else "insufficient_institutional_history"
    )
