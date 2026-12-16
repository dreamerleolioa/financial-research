"""Point-in-time selection inputs from local Radar archives only."""
from __future__ import annotations

from bisect import bisect_right
from calendar import monthrange
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from statistics import mean, median, stdev
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ai_stock_sentinel.active_etf_holdings.service import _changes_for_snapshots
from ai_stock_sentinel.clock import TAIPEI_TZ
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.market_events import (
    RECEIPT, RECEIPT_SYMBOLS, RIGHTS, RIGHTS_SNAPSHOT_DAYS, SURVEILLANCE, SURVEILLANCE_DAYS,
)
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_tw_stock_id
from ai_stock_sentinel.data_sources.fundamental.normalizers import official_financial_number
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
    consumer: str = "daily_radar",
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
    returns = _returns_20d(session, run_date)
    peer_symbols = sorted(set(normalized).union(returns))
    revenues = _latest_monthly_revenue(session, peer_symbols, run_date, consumer=consumer)
    fundamentals = _fundamentals(session, periods, closes, run_date, revenues)
    etfs = _active_etfs(session, normalized, run_date)
    chips = _chips(session, normalized, run_date, background_contexts_by_symbol, consumer=consumer)
    events = _event_risks(session, normalized, run_date, consumer=consumer)
    if avwap_contexts_by_symbol is None:
        avwap_contexts_by_symbol = read_phase1_avwap_contexts_for_daily_radar(
            session, symbols=normalized, data_date=run_date,
        )
    avwaps = {normalize_taiwan_symbol(k): v for k, v in avwap_contexts_by_symbol.items()}
    industries = _industries(session, peer_symbols, run_date, consumer=consumer, revenues=revenues)
    peers = _peer_strength(normalized, market, returns, industries)
    return {
        symbol: {
            "fundamental": fundamentals[symbol],
            "active_etf": etfs[symbol],
            "chip": chips[symbol],
            "event_risk": events[symbol],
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


def final_bars(*columns, run_date: date):
    return select(*columns).where(
        TaiwanDailyBar.dataset == DEFAULT_MARKET_BAR_DATASET,
        TaiwanDailyBar.trade_date <= run_date,
        TaiwanDailyBar.adjustment_mode == "unadjusted",
        TaiwanDailyBar.is_final.is_(True),
    )


def recent_final_bar_dates(*, run_date: date, days: int):
    """Fix the market calendar before checking individual stocks for missing days."""
    return (final_bars(TaiwanDailyBar.trade_date, run_date=run_date).distinct()
            .order_by(TaiwanDailyBar.trade_date.desc()).limit(days))


def recent_final_bars(*columns, run_date: date, days: int):
    dates = recent_final_bar_dates(run_date=run_date, days=days)
    return final_bars(*columns, run_date=run_date).where(TaiwanDailyBar.trade_date.in_(dates))


def valid_unadjusted_closes(prices: Sequence[Decimal]) -> bool:
    """Large unadjusted gaps can reflect corporate actions rather than market moves."""
    return (all(price.is_finite() and price > 0 for price in prices)
            and all(abs(curr - prev) * 4 < prev for prev, curr in pairwise(prices)))


def _ttm(window: list[LoadedFundamentalPeriod]) -> float | None:
    values = [p.quarter_eps for p in window if p.quarter_eps is not None]
    if len(values) != 4 or not _periods_are_contiguous(window):
        return None
    # Sum the stored Decimals first. A float residual at break-even can flip
    # the loss screen and incorrectly turn a zero denominator into a valid PE.
    return _number(sum(values))


@dataclass(frozen=True)
class _MonthlyRevenue:
    as_of_date: date
    period_end: date
    payload: Mapping[str, Any]


def _applies_to_consumer(consumers: Any, consumer: str) -> bool:
    return isinstance(consumers, list) and bool({consumer, "*"}.intersection(consumers))


def _event_contexts(session: Session, symbols: list[str], run_date: date, consumer: str):
    row = SharedBackgroundContext
    surveillance_since = run_date - timedelta(days=SURVEILLANCE_DAYS)
    rights_since = run_date - timedelta(days=RIGHTS_SNAPSHOT_DAYS)
    statement = (
        select(row.symbol, row.context_type, row.as_of_date, row.payload, row.applicable_consumers, row.source)
        .where(
            row.symbol.in_([*symbols, *RECEIPT_SYMBOLS.values()]), row.freshness == "fresh",
            row.as_of_date <= run_date,
            (row.context_type.in_([SURVEILLANCE, RECEIPT]) & (row.as_of_date >= surveillance_since))
            | ((row.context_type == RIGHTS) & (row.as_of_date >= rights_since)),
        )
        # Read all market receipts first, then stream symbol snapshots newest first.
        .order_by((row.context_type == RECEIPT).desc(), row.as_of_date.desc(), row.updated_at.desc(), row.id.desc())
        .execution_options(yield_per=500)
    )
    for symbol, kind, day, payload, consumers, source in session.execute(statement):
        if not _applies_to_consumer(consumers, consumer) or not isinstance(payload, Mapping):
            continue
        dates = payload.get("data_dates", [])
        if not isinstance(dates, list) or any((_date(item) or date.max) > day for item in dates):
            continue
        yield symbol, kind, day, payload, source


def _event_rows(payload: Mapping, key: str):
    rows = payload.get(key)
    if isinstance(rows, list):
        yield from (row for row in rows if isinstance(row, Mapping))


def _nearest_distribution(payload: Mapping, run_date: date) -> tuple[date | None, Mapping]:
    nearest, rights = None, {}
    for event in _event_rows(payload, "events"):
        ex_date = _date(event.get("ex_date"))
        if ex_date and 0 <= (ex_date - run_date).days <= 10 and (not nearest or ex_date < nearest):
            nearest, rights = ex_date, event
    return nearest, rights


def _event_risks(session: Session, symbols: list[str], run_date: date, *, consumer: str) -> dict[str, dict]:
    rights_since = run_date - timedelta(days=RIGHTS_SNAPSHOT_DAYS)
    disposal_dates, attention_dates = {}, {}
    direct_dates = {}
    rights_dates = {}
    latest_rights = {}
    observed = set()
    disposals, attentions = {}, {}
    for symbol, kind, day, payload, source in _event_contexts(session, symbols, run_date, consumer):
        if kind == RECEIPT:
            datasets = payload.get("datasets")
            if not isinstance(datasets, list) or not all(isinstance(item, str) for item in datasets):
                continue
            if "disposals" in datasets:
                disposal_dates.setdefault(symbol, day)
            if "attentions" in datasets:
                attention_dates.setdefault(symbol, day)
            if "events" in datasets and day >= rights_since:
                rights_dates.setdefault(symbol, day)
            continue
        if kind == RIGHTS:
            latest_rights.setdefault(symbol, (day, payload))
            continue
        observed.add(symbol)
        receipt = RECEIPT_SYMBOLS.get(symbol.partition(".")[2])
        # Only a complete report clears earlier evidence. Later partial reports
        # can add notices without retracting the last complete report.
        selected = {}
        for key, dates in (("disposals", disposal_dates), ("attentions", attention_dates)):
            latest = dates.get(receipt)
            if latest is not None:
                include = day >= latest
            else:
                include = (key in payload and (not source or key in source)
                           and direct_dates.setdefault((symbol, key), day) == day)
            if include:
                selected[key] = payload.get(key)
        for event in _event_rows(selected, "disposals"):
            announce = _date(event.get("announce_date"))
            start, end = _date(event.get("start_date")), _date(event.get("end_date"))
            if not announce or announce > day or not start or not end or end < start:
                continue
            active = start <= run_date <= end
            if not active and not (announce == run_date and 0 <= (start - run_date).days <= 5):
                continue
            rank = (active, announce)
            if symbol not in disposals or rank > disposals[symbol][0]:
                disposals[symbol] = (rank, event)
        for event in _event_rows(selected, "attentions"):
            notice = _date(event.get("notice_date"))
            if not notice or notice > day or (run_date - notice).days > 5:
                continue
            if symbol not in attentions or notice > attentions[symbol][0]:
                attentions[symbol] = (notice, event)

    result = {}
    for symbol in symbols:
        receipt = RECEIPT_SYMBOLS.get(symbol.partition(".")[2])
        fresh = symbol in observed or receipt in disposal_dates or receipt in attention_dates or receipt in rights_dates
        nearest, rights = None, {}
        if symbol in latest_rights:
            day, payload = latest_rights[symbol]
            # A newer complete market list may have withdrawn this forecast.
            if day >= rights_dates.get(receipt, day):
                fresh = True
                nearest, rights = _nearest_distribution(payload, run_date)
        disposal_status = None
        disposal = {}
        if symbol in disposals:
            (active, _), disposal = disposals[symbol]
            disposal_status = "active" if active else "upcoming"
        attention = attentions[symbol][1] if symbol in attentions else {}
        result[symbol] = {
            "freshness": "fresh" if fresh else "missing",
            "is_disposal": symbol in disposals, "disposal_status": disposal_status,
            "disposal_start_date": disposal.get("start_date"), "disposal_end_date": disposal.get("end_date"),
            "disposal_measures": disposal.get("measures"), "disposal_reason": disposal.get("reason"),
            "is_attention": symbol in attentions, "attention_date": attention.get("notice_date"),
            "attention_reason": attention.get("reason"), "attention_count": attention.get("count"),
            "upcoming_ex_dividend": nearest is not None, "ex_dividend_date": nearest.isoformat() if nearest else None,
            "days_to_ex_dividend": (nearest - run_date).days if nearest else None,
            "rights_type": rights.get("rights_type"), "cash_dividend_per_share": rights.get("cash_dividend_per_share"),
            "stock_dividend_ratio": rights.get("stock_dividend_ratio"),
        }
    return result


def _latest_monthly_revenue(
    session: Session, symbols: Sequence[str], run_date: date, *, consumer: str,
) -> dict[str, _MonthlyRevenue]:
    row = SharedBackgroundContext
    statement = (
        select(row.symbol, row.as_of_date, row.payload, row.applicable_consumers)
        .where(row.symbol.in_(symbols), row.context_type == "monthly_revenue",
               row.freshness == "fresh", row.as_of_date <= run_date)
        .order_by(row.symbol, row.as_of_date.desc(), row.id.desc())
        .execution_options(yield_per=500)
    )
    latest: dict[str, _MonthlyRevenue] = {}
    for symbol, day, payload, consumers in session.execute(statement):
        if not _applies_to_consumer(consumers, consumer):
            continue
        if not isinstance(payload, Mapping):
            continue
        ym = payload.get("revenue_ym")
        start = _date(f"{ym}-01")
        if start is None or start.isoformat()[:7] != ym:
            continue
        end = start.replace(day=monthrange(start.year, start.month)[1])
        # Newest revision wins within each month, even after a late older filing.
        if end > run_date or (symbol in latest and end <= latest[symbol].period_end):
            continue
        dates = payload.get("data_dates")
        if not isinstance(dates, list) or not dates or any((_date(d) or date.max) > run_date for d in dates):
            continue
        latest[symbol] = _MonthlyRevenue(day, end, payload)
    return latest


def _revenue_signals(snapshot: _MonthlyRevenue | None, run_date: date) -> dict[str, Any]:
    payload = snapshot.payload if snapshot else {}
    available = snapshot is not None and (run_date - snapshot.period_end).days <= 75
    mom = _number(payload.get("mom_pct"))
    yoy = _number(payload.get("yoy_pct"))
    cumulative = _number(payload.get("cumulative_yoy_pct"))
    return {
        "revenue_status": "available" if available else "stale" if snapshot else "unavailable",
        "revenue_as_of_date": snapshot.as_of_date.isoformat() if snapshot else None,
        "revenue_ym": payload.get("revenue_ym"),
        "revenue_mom_pct": mom, "revenue_yoy_pct": yoy, "revenue_cumulative_yoy_pct": cumulative,
        "revenue_accelerating": (
            available and yoy is not None and yoy > 0 and mom is not None and mom > 0
            and (cumulative is None or yoy > cumulative)
        ),
        "revenue_contracting": available and yoy is not None and yoy <= -20,
    }


def _operating_profit_signals(
    latest: LoadedFundamentalPeriod | None, *, positive_eps: bool,
) -> dict[str, Any]:
    applicability = "unavailable"
    income = margin = None
    if latest and latest.industry_schema in {"fh", "basi", "ins", "bd"}:
        applicability = "not_applicable"
    elif (
        latest and latest.availability_quality == "observed"
        and latest.source_provider not in {"mops_historical", "finmind_bootstrap"}
        and latest.industry_schema not in {"mops_historical", "mops_historical_eps", "finmind_bootstrap"}
        and isinstance(latest.raw_payload, Mapping)
    ):
        income = official_financial_number(latest.raw_payload.get("營業利益（損失）"))
        if income is not None:
            applicability = "applicable"
            revenue = official_financial_number(latest.raw_payload.get("營業收入"))
            if revenue is not None and revenue > 0:
                margin = _number(income / revenue * 100)
    return {
        "operating_profit_applicability": applicability,
        "operating_income": income, "operating_margin_pct": margin,
        "non_operating_earnings_reliance": positive_eps and income is not None and income <= 0,
    }


def _fundamentals(
    session: Session,
    periods_by_symbol: Mapping[str, list[LoadedFundamentalPeriod]],
    closes: Mapping[str, float | None],
    run_date: date,
    revenues: Mapping[str, _MonthlyRevenue],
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
            **_revenue_signals(revenues.get(symbol), run_date),
            **_operating_profit_signals(
                latest, positive_eps=any(value is not None and value > 0 for value in (quarter, cumulative, ttm)),
            ),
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
        final_bars(bar.symbol, bar.trade_date, bar.close, run_date=run_date)
        .where(bar.symbol.in_(windows), bar.trade_date.in_(days))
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


def _stored_chip_contexts(
    session: Session, symbols: list[str], run_date: date, *, consumer: str, include_lending: bool,
):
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
        if _applies_to_consumer(record["applicable_consumers"], consumer):
            yield record


def _chips(
    session: Session,
    symbols: list[str],
    run_date: date,
    supplied: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    *,
    consumer: str,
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
    for record in _stored_chip_contexts(
        session, symbols, run_date, consumer=consumer, include_lending=supplied is None,
    ):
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
        if not valid_unadjusted_closes(closes):
            continue
        returns[symbol] = float(closes[-1] / closes[0] - 1)
    return returns


def _industries(
    session: Session, symbols: Sequence[str], run_date: date, *,
    consumer: str,
    revenues: Mapping[str, _MonthlyRevenue] | None = None,
) -> dict[str, str]:
    if revenues is None:
        revenues = _latest_monthly_revenue(session, symbols, run_date, consumer=consumer)
    industries = {}
    fallback = []
    for symbol in symbols:
        revenue = revenues.get(symbol)
        name = revenue.payload.get("industry_name") if revenue else None
        if isinstance(name, str) and name.strip() not in {"", "-", "--"}:
            industries[symbol] = name.strip()
        else:
            fallback.append(symbol)
    if not fallback:
        return industries
    raw = StockRawData
    industry = func.trim(raw.fundamental["industry"].as_string())
    ranked = (
        select(raw.symbol, industry.label("industry"),
               func.row_number().over(partition_by=raw.symbol, order_by=raw.record_date.desc()).label("n"))
        .where(raw.symbol.in_(fallback), raw.record_date <= run_date, industry != "")
        .subquery()
    )
    industries.update(session.execute(select(ranked.c.symbol, ranked.c.industry).where(ranked.c.n == 1)).all())
    return industries


def _peer_strength(
    symbols: list[str], market: str, returns: Mapping[str, float], industries: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Returns and excess returns are fractions. Percentiles range from 0 to 100."""
    markets, groups = defaultdict(list), defaultdict(list)
    for symbol, value in returns.items():
        markets[symbol.split(".")[1]].append(value)
        if symbol in industries:
            groups[industries[symbol]].append(value)
    for values in (*markets.values(), *groups.values()):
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
        group_median = industry_medians.get(industry) if value is not None else None
        result[symbol] = {
            "return_20d": value,
            "market_median_return_20d": baseline, "market_peer_count": len(markets[exchange]),
            "market_excess_return_20d": value - baseline if value is not None else None,
            "market_return_percentile": _percentile(markets[exchange], value) if value is not None else None,
            "industry_name": industry,
            "industry_median_return_20d": group_median,
            "industry_peer_count": len(groups[industry]) if group_median is not None else None,
            "industry_excess_return_20d": value - group_median if group_median is not None else None,
            # Stock within its industry, distinct from the industry's rank across industries.
            "industry_return_percentile": (
                _percentile(groups[industry], value) if group_median is not None else None
            ),
            "industry_rank_percentile": (
                _percentile(ordered_medians, group_median) if group_median is not None else None
            ),
        }
    return result
