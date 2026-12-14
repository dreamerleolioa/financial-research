"""Point-in-time selection inputs from local Radar archives only."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from statistics import mean, median, stdev
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ai_stock_sentinel.active_etf_holdings.service import _changes_for_snapshots
from ai_stock_sentinel.clock import TAIPEI_TZ
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_tw_stock_id
from ai_stock_sentinel.data_sources.fundamental.official_provider import _periods_are_contiguous
from ai_stock_sentinel.data_sources.fundamental.repository import (
    LoadedFundamentalPeriod,
    load_latest_fundamental_periods_for_symbols,
)
from ai_stock_sentinel.db.models import (
    ActiveEtfFund,
    ActiveEtfHoldingSnapshot,
    SharedBackgroundContext,
    StockRawData,
    TaiwanDailyBar,
)
from ai_stock_sentinel.phase1_avwap.projection import read_phase1_avwap_contexts_for_daily_radar
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol, normalize_taiwan_symbol


def build_local_selection_signals(
    session: Session,
    *,
    symbols: Sequence[str],
    run_date: date,
    market: str = "TW",
    close_by_symbol: Mapping[str, float | None] | None = None,
    background_contexts_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    avwap_contexts_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build JSON-ready evidence. The TW Radar universe includes both TW and TWO."""
    normalized = list(dict.fromkeys(normalize_taiwan_symbol(s) for s in symbols if s.strip()))
    if not normalized:
        return {}
    closes = {normalize_taiwan_symbol(k): v for k, v in (close_by_symbol or {}).items()}
    periods = load_latest_fundamental_periods_for_symbols(session, symbols=normalized, as_of_date=run_date)
    fundamentals = _fundamentals(session, periods, closes, run_date)
    etfs = _active_etfs(session, normalized, run_date)
    chips = _chips(session, normalized, run_date, background_contexts_by_symbol)
    if avwap_contexts_by_symbol is None:
        avwap_contexts_by_symbol = read_phase1_avwap_contexts_for_daily_radar(
            session, symbols=normalized, data_date=run_date,
        )
    avwaps = {normalize_taiwan_symbol(k): v for k, v in avwap_contexts_by_symbol.items()}
    peers = _peer_strength(session, normalized, run_date, market)
    return {
        symbol: {
            "fundamental": fundamentals[symbol],
            "active_etf": etfs[symbol],
            "chip": chips[symbol],
            "avwap": _avwap(avwaps.get(symbol, {}), run_date),
            "peer_strength": peers[symbol],
        }
        for symbol in normalized
    }


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.astimezone(TAIPEI_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _percentile(ordered: Sequence[float], value: float) -> float:
    """Empirical CDF, including ties, consistent with the cached fundamental provider."""
    return 100 * bisect_right(ordered, value) / len(ordered)


def _final_bar_filters(run_date: date):
    return (
        TaiwanDailyBar.dataset == DEFAULT_MARKET_BAR_DATASET,
        TaiwanDailyBar.trade_date <= run_date,
        TaiwanDailyBar.adjustment_mode == "unadjusted",
        TaiwanDailyBar.is_final.is_(True),
    )


def recent_final_bars(*columns, run_date: date, days: int):
    """Fix the market calendar before checking individual stocks for missing days."""
    filters = _final_bar_filters(run_date)
    dates = (select(TaiwanDailyBar.trade_date).where(*filters).distinct()
             .order_by(TaiwanDailyBar.trade_date.desc()).limit(days))
    return select(*columns).where(*filters, TaiwanDailyBar.trade_date.in_(dates))


def _ttm(window: list[LoadedFundamentalPeriod]) -> float | None:
    values = [p.quarter_eps for p in window if p.quarter_eps is not None]
    if len(values) != 4 or not _periods_are_contiguous(window):
        return None
    # Sum the stored Decimals first. A float residual at break-even can flip
    # the loss screen and incorrectly turn a zero denominator into a valid PE.
    return _number(sum(values))


def _fundamentals(
    session: Session,
    periods_by_symbol: Mapping[str, list[LoadedFundamentalPeriod]],
    closes: Mapping[str, float | None],
    run_date: date,
) -> dict[str, dict[str, Any]]:
    result = {}
    windows: dict[str, dict[date, float]] = {}
    for symbol, rows in periods_by_symbol.items():
        periods = [p for p in rows if p.period_end <= run_date]
        latest = periods[-1] if periods else None
        cumulative = _number(latest.cumulative_eps) if latest else None
        quarter = _number(latest.quarter_eps) if latest else None
        ttm = _ttm(periods[-4:])
        loss_reason = None
        if quarter is None or quarter <= 0:
            if cumulative is not None and cumulative < 0:
                loss_reason = "negative_cumulative_eps"
            elif ttm is not None and ttm <= 0:
                loss_reason = "non_positive_ttm_eps"
        high = growth = False
        if ttm is not None and quarter is not None and quarter > 0:
            high = quarter >= max(float(p.quarter_eps) for p in periods[-4:])
            prior = next((_number(p.quarter_eps) for p in reversed(periods[:-4])
                          if p.fiscal_year == latest.fiscal_year - 1
                          and p.fiscal_quarter == latest.fiscal_quarter), None)
            growth = ttm > 0 and (high or (prior is not None and quarter > prior))
        close = _number(closes.get(symbol))
        pe = None
        if ttm is not None and ttm > 0 and close is not None and close > 0:
            pe = _number(close / ttm)
            if len(periods) >= 7:  # At least four rolling four-quarter windows.
                windows[symbol] = {}
                for end in range(4, len(periods) + 1):
                    rolling = _ttm(periods[end - 4:end])
                    if rolling is not None and rolling > 0:
                        windows[symbol][periods[end - 1].period_end] = rolling
        result[symbol] = {
            "status": "available" if ttm is not None else "pending_history" if latest else "unavailable",
            "history_status": "complete" if ttm is not None else "pending" if latest else "unavailable",
            "is_loss_making": loss_reason is not None, "loss_reason": loss_reason,
            "latest_fiscal_year": latest.fiscal_year if latest else None,
            "latest_fiscal_quarter": latest.fiscal_quarter if latest else None,
            "latest_cumulative_eps": cumulative, "latest_quarter_eps": quarter,
            "ttm_eps": ttm, "eps_4q_high": high, "eps_growth_signal": growth,
            "pe_current": pe, "pe_band": "unknown", "pe_percentile": None,
        }
    _attach_pe_bands(session, result, windows, run_date)
    return result


def _attach_pe_bands(
    session: Session,
    result: dict[str, dict[str, Any]],
    windows: dict[str, dict[date, float]],
    run_date: date,
) -> None:
    # Allow holidays, but never carry a prior quarter's last known price forward.
    offsets = [timedelta(days=n) for n in range(11)]
    days = {end - offset for periods in windows.values() for end in periods for offset in offsets}
    if not days:
        return
    prices = {}
    bar = TaiwanDailyBar
    for symbol, day, close in session.execute(
        select(bar.symbol, bar.trade_date, bar.close).where(
            *_final_bar_filters(run_date), bar.symbol.in_(windows), bar.trade_date.in_(days),
        )
    ):
        prices[symbol, day] = _number(close) if (symbol, day) not in prices else None
    for symbol, periods in windows.items():
        samples = []
        for end, eps in periods.items():
            for offset in offsets:
                price = prices.get((symbol, end - offset))
                if price is not None and price > 0:
                    samples.append(price / eps)
                    break
        current = result[symbol]["pe_current"]
        if len(samples) < 4 or current is None:
            continue
        samples = samples[-24:]
        center, spread = mean(samples), stdev(samples)
        band = "fair"
        if spread > 0 and current < center - spread:
            band = "cheap"
        elif spread > 0 and current > center + spread:
            band = "expensive"
        result[symbol].update(pe_band=band, pe_percentile=_percentile(sorted(samples), current))


def _active_etfs(session: Session, symbols: list[str], run_date: date) -> dict[str, dict[str, Any]]:
    snapshot = ActiveEtfHoldingSnapshot
    # Only the latest visible snapshot needs to be recent. Its predecessor may be older.
    tomorrow = datetime.combine(run_date + timedelta(days=1), time.min, TAIPEI_TZ).astimezone(UTC)
    ranked = (
        select(
            snapshot.id,
            func.row_number().over(partition_by=snapshot.fund_code, order_by=snapshot.data_date.desc()).label("n"),
            func.max(snapshot.data_date).over(partition_by=snapshot.fund_code).label("latest"),
        )
        .join(ActiveEtfFund)
        .where(ActiveEtfFund.enabled.is_(True), snapshot.source_provider == "moneydj",
               snapshot.data_date <= run_date, snapshot.fetched_at < tomorrow)
        .subquery()
    )
    pairs = defaultdict(list)
    for row in session.scalars(
        select(snapshot).join(ranked, snapshot.id == ranked.c.id)
        .where(ranked.c.n <= 2, ranked.c.latest >= run_date - timedelta(days=10))
        .options(selectinload(snapshot.holdings), selectinload(snapshot.fund))
        .order_by(snapshot.fund_code, snapshot.data_date.desc())
    ):
        pairs[row.fund_code].append(row)

    codes = {symbol: symbol.split(".")[0] for symbol in symbols}
    targets = {code for code in codes.values() if is_daily_radar_supported_tw_stock_id(code)}
    actions = defaultdict(lambda: defaultdict(set))
    latest = None
    changed_on = {}
    for pair in pairs.values():
        if len(pair) != 2:
            continue
        current, previous = pair
        latest = max(latest or current.data_date, current.data_date)
        changes, _ = _changes_for_snapshots(current, previous)
        for change in changes:
            code = change.symbol.split(".")[0].upper()
            if code not in targets:
                continue
            changed_on[code] = max(changed_on.get(code, current.data_date), current.data_date)
            action = change.action
            if action in ("increased", "decreased") and change.likely_fund_scale_change:
                action = "filtered"
            actions[code][action].add(current.fund_code)

    result = {}
    for symbol, code in codes.items():
        funds = actions[code]
        buys = funds["added"] | funds["increased"]
        sells = funds["removed"] | funds["decreased"]
        direction = "mixed" if buys and sells else "increase" if buys else "decrease" if sells else "none"
        # A newer snapshot of an unrelated fund must not re-date this stock's change.
        day = changed_on.get(code, latest) if code in targets else None
        result[symbol] = {
            "as_of_date": day.isoformat() if day else None,
            "freshness": "fresh" if day else "missing",
            **{f"{action}_fund_count": len(funds[action]) for action in ("added", "increased", "decreased", "removed")},
            "active_buy_fund_count": len(buys), "active_sell_fund_count": len(sells),
            "direction": direction, "scale_filtered_count": len(funds["filtered"]),
        }
    return result


_HOLDER_DELTAS = {
    "thousand_lot_holder_ratio": "thousand_lot_delta_pct_pts",
    "large_holder_400_lot_plus_ratio": "large_holder_400_delta_pct_pts",
    "retail_100_lot_or_less_ratio": "retail_delta_pct_pts",
}


def _stored_chip_contexts(session: Session, symbols: list[str], run_date: date, *, include_lending: bool):
    row = SharedBackgroundContext
    include = row.context_type == "weekly_major_holders"
    fields = list(_HOLDER_DELTAS)
    if include_lending:
        include |= (row.context_type == "lending") & (row.as_of_date >= run_date - timedelta(days=5))
        fields.extend(("latest_daily_lending_volume", "period_lending_volume", "lending_volume_delta", "unit"))
    # Omit the complete TDCC distributions and stream in date order. A malformed
    # report or another replay of the same date must not displace a valid week.
    statement = (
        select(row.symbol, row.context_type, row.as_of_date, row.applicable_consumers,
               row.payload["data_dates"].as_json().label("data_dates"),
               *(row.payload[key].as_string().label(key) for key in fields))
        .where(row.symbol.in_(symbols), row.freshness == "fresh", row.as_of_date <= run_date, include)
        .order_by(row.symbol, row.as_of_date.desc(), row.updated_at.desc(), row.id.desc())
        .execution_options(yield_per=500)
    )
    for record in session.execute(statement).mappings():
        if {"daily_radar", "*"}.intersection(record["applicable_consumers"]):
            yield record


def _chips(
    session: Session,
    symbols: list[str],
    run_date: date,
    supplied: Mapping[str, Sequence[Mapping[str, Any]]] | None,
) -> dict[str, dict[str, Any]]:
    weekly = defaultdict(dict)
    lending = defaultdict(dict)

    def collect(symbol, kind, day, payload):
        if day is None or day > run_date or not isinstance(payload, Mapping):
            return
        data_dates = payload.get("data_dates") or []
        if not isinstance(data_dates, (list, tuple)) or any((_date(item) or date.max) > day for item in data_dates):
            return
        if kind == "weekly_major_holders":
            ratios = {key: _number(payload.get(key)) for key in _HOLDER_DELTAS}
            if any(value is not None for value in ratios.values()):
                reports = weekly[symbol]
                reports.setdefault(day, ratios)
                if len(reports) > 2:
                    del reports[min(reports)]
        elif kind == "lending" and (run_date - day).days <= 5:
            lending[symbol].setdefault(day, payload)

    # Prefer the already loaded trace on a shared date. Weekly history is always
    # queried, since the daily trace normally includes just the current record.
    for key, contexts in (supplied or {}).items():
        for context in contexts:
            if context.get("freshness") == "fresh":
                collect(normalize_taiwan_symbol(key), context.get("context_type"),
                        _date(context.get("as_of_date")), context.get("payload"))
    for record in _stored_chip_contexts(session, symbols, run_date, include_lending=supplied is None):
        symbol, kind, day = record["symbol"], record["context_type"], record["as_of_date"]
        if kind == "weekly_major_holders" and len(weekly[symbol]) >= 2 and day <= min(weekly[symbol]):
            continue
        collect(symbol, kind, day, record)

    result = {}
    for symbol in symbols:
        dates = sorted(weekly[symbol], reverse=True)
        latest = dates[0] if dates else None
        previous = dates[1] if len(dates) == 2 else None
        freshness = "missing" if not latest else "fresh" if (run_date - latest).days <= 14 else "stale"
        chip = {
            "major_holders_freshness": freshness,
            "major_holders_as_of_date": latest.isoformat() if latest else None,
            "major_holders_previous_as_of_date": previous.isoformat() if previous else None,
        }
        for name, delta in _HOLDER_DELTAS.items():
            value = weekly[symbol][latest][name] if latest else None
            prior = weekly[symbol][previous][name] if previous else None
            chip[name] = value
            chip[delta] = round(value - prior, 6) if value is not None and prior is not None else None
        day = max(lending[symbol], default=None)
        payload = lending[symbol].get(day, {})
        volume = _number(payload.get("latest_daily_lending_volume"))
        change = _number(payload.get("lending_volume_delta"))
        # Both providers report last minus first, but their volume units differ.
        pressure = "missing"
        if volume is not None and volume >= 0 and change is not None:
            pressure = "elevated" if volume > 0 and change > 0 else "normal"
        unit = payload.get("unit")
        chip.update(
            lending_as_of_date=day.isoformat() if day else None, lending_pressure=pressure,
            lending_unit=unit if isinstance(unit, str) else None, latest_daily_lending_volume=volume,
            period_lending_volume=_number(payload.get("period_lending_volume")), lending_volume_delta=change,
        )
        result[symbol] = chip
    return result


def _avwap(context: Mapping[str, Any], run_date: date) -> dict[str, Any]:
    day = _date(context.get("data_date"))
    if day is None or day > run_date:
        day = None
    freshness = context.get("freshness")
    if day is None or freshness not in ("fresh", "stale", "unknown"):
        freshness = "missing"
    source = context.get("anchors")
    anchors = {}
    for name in ("high_volume_60d", "swing_low_60d", "breakout_20d"):
        anchor = source.get(name) if isinstance(source, Mapping) else None
        if not isinstance(anchor, Mapping):
            anchor = {}
        anchor_date = _date(anchor.get("anchor_date", day))
        available = (freshness == "fresh" and anchor.get("available") is True
                     and anchor_date is not None and anchor_date <= day)
        anchors[name] = {
            "available": available,
            "avwap": _number(anchor.get("avwap")) if available else None,
            "distance_to_avwap_pct": _number(anchor.get("distance_to_avwap_pct")) if available else None,
        }
    return {"freshness": freshness, "data_date": day.isoformat() if day else None, "anchors": anchors}


def _returns_20d(session: Session, run_date: date) -> dict[str, float]:
    bar = TaiwanDailyBar
    prices = defaultdict(list)
    for symbol, market, day, close in session.execute(
        recent_final_bars(bar.symbol, bar.market, bar.trade_date, bar.close, run_date=run_date, days=21)
        .order_by(bar.symbol, bar.trade_date)
    ):
        if (is_supported_taiwan_symbol(symbol) and symbol.endswith("." + market)
                and is_daily_radar_supported_tw_stock_id(symbol.split(".")[0])):
            prices[symbol].append((day, close))

    returns = {}
    for symbol, rows in prices.items():
        if len(rows) != 21 or len({day for day, _ in rows}) != 21:
            continue
        closes = [close for _, close in rows]
        if any(not price.is_finite() or price <= 0 for price in closes):
            continue
        if any(abs(curr - prev) * 4 >= prev for prev, curr in zip(closes, closes[1:])):
            continue
        returns[symbol] = float(closes[-1] / closes[0] - 1)
    return returns


def _industries(session: Session, symbols: Sequence[str], run_date: date) -> dict[str, str]:
    if not symbols:
        return {}
    raw = StockRawData
    industry = func.trim(raw.fundamental["industry"].as_string())
    ranked = (
        select(raw.symbol, industry.label("industry"),
               func.row_number().over(partition_by=raw.symbol, order_by=raw.record_date.desc()).label("n"))
        .where(raw.symbol.in_(symbols), raw.record_date <= run_date, industry != "")
        .subquery()
    )
    return dict(session.execute(select(ranked.c.symbol, ranked.c.industry).where(ranked.c.n == 1)).all())


def _peer_strength(session: Session, symbols: list[str], run_date: date, market: str) -> dict[str, dict[str, Any]]:
    """Returns and excess returns are fractions. Percentiles range from 0 to 100."""
    returns = _returns_20d(session, run_date)
    industries = _industries(session, list(returns), run_date)
    markets, groups = defaultdict(list), defaultdict(list)
    for symbol, value in returns.items():
        markets[symbol.split(".")[1]].append(value)
        if symbol in industries:
            groups[industries[symbol]].append(value)
    for values in markets.values():
        values.sort()
    market_medians = {key: median(values) for key, values in markets.items()}
    industry_medians = {key: median(values) for key, values in groups.items() if len(values) >= 3}
    ordered_medians = sorted(industry_medians.values())

    result = {}
    for symbol in symbols:
        exchange = symbol.partition(".")[2] or market
        value = returns.get(symbol)
        baseline = market_medians.get(exchange)
        industry = industries.get(symbol)
        group_median = industry_medians.get(industry)
        result[symbol] = {
            "return_20d": value,
            "market_median_return_20d": baseline, "market_peer_count": len(markets[exchange]),
            "market_excess_return_20d": value - baseline if value is not None else None,
            "market_return_percentile": _percentile(markets[exchange], value) if value is not None else None,
            "industry_name": industry if group_median is not None else None,
            "industry_median_return_20d": group_median,
            "industry_peer_count": len(groups[industry]) if group_median is not None else None,
            "industry_excess_return_20d": value - group_median if group_median is not None else None,
            "industry_rank_percentile": (
                _percentile(ordered_medians, group_median) if group_median is not None else None
            ),
        }
    return result
