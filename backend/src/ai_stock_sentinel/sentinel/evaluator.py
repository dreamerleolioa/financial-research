"""Risk signals from the local market archive, shared by the API and Discord."""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ai_stock_sentinel.analysis.strategy_generator import evaluate_red_flags
from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.daily_radar.institutional_flow_repository import get_institutional_flows
from ai_stock_sentinel.daily_radar.local_selection_signals import (
    build_local_selection_signals, recent_final_bar_dates, recent_final_bars, valid_unadjusted_closes,
)
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.repository import public_run_predicate
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarRun, Phase1AvwapSnapshot, TaiwanDailyBar, TaiwanInstitutionalFlow,
)
from ai_stock_sentinel.phase1_avwap.repository import get_phase1_avwap_snapshots


logger = logging.getLogger(__name__)
_SUPPORTS = {"swing_low_60d": "60 日低點 AVWAP", "high_volume_60d": "60 日大量 AVWAP"}


def resolve_latest_sentinel_trade_date(db: Session) -> date | None:
    latest = db.scalar(select(func.max(TaiwanDailyBar.trade_date)).where(
        TaiwanDailyBar.dataset == DEFAULT_MARKET_BAR_DATASET,
        TaiwanDailyBar.adjustment_mode == "unadjusted", TaiwanDailyBar.is_final.is_(True),
    ))
    return latest or db.scalar(select(func.max(DailyRadarRun.run_date)).where(
        DailyRadarRun.market == "TW", public_run_predicate(),
    ))


def _empty_item(symbol: str, day: date | None) -> dict[str, Any]:
    return {
        "symbol": symbol, "name": None, "as_of_date": day, "close": None, "previous_close": None,
        "change_pct": None, "ma20": None, "volume": None, "avwap_freshness": "missing",
        "avwap_anchors": [], "institutional_net_shares": None, "institutional_sell_volume_pct": None,
        "red_flags": [], "alerts": [], "status": "data_gap",
    }


def _load_prices(db: Session, items: dict[str, dict[str, Any]], day: date) -> None:
    # Check each window against the market calendar. A missing session must not
    # pull an older close into the MA or turn a suspension into a one-day move.
    dates = db.scalars(recent_final_bar_dates(run_date=day, days=21)).all()
    if not dates or dates[0] != day:
        return
    bar = TaiwanDailyBar
    rows = db.execute(recent_final_bars(
        bar.symbol, bar.market, bar.trade_date, bar.close, bar.volume, bar.name, run_date=day, days=21,
    ).where(bar.symbol.in_(items.keys())))
    histories = defaultdict(dict)
    for row in rows:
        if row.symbol.endswith("." + row.market):
            histories[row.symbol][row.trade_date] = row
    for symbol, history in histories.items():
        current = history.get(day)
        if current is None:
            continue
        item = items[symbol]
        item["name"] = (current.name or "").strip() or None
        if isinstance(current.volume, int) and current.volume >= 0:
            item["volume"] = current.volume
        if not valid_unadjusted_closes([current.close]):
            continue
        close = item["close"] = float(current.close)
        if len(dates) >= 2 and (previous := history.get(dates[1])) is not None:
            if valid_unadjusted_closes([previous.close, current.close]):
                item["previous_close"] = float(previous.close)
                item["change_pct"] = float(round((current.close - previous.close) * 100 / previous.close, 2))
        closes = [history[d].close for d in reversed(dates[:20]) if d in history]
        if len(closes) == 20 and valid_unadjusted_closes(closes):
            ma20 = item["ma20"] = float(sum(closes) / 20)
            if close < ma20:
                item["alerts"].append({
                    "code": "below_ma20", "severity": "critical", "label": f"跌破 MA20 {ma20:g}",
                    "detail": f"收盤 {close:g} 低於 20 日均線 {ma20:g}",
                })


def _fill_candidate_names(db: Session, items: dict[str, dict[str, Any]], day: date) -> None:
    missing = [symbol for symbol, item in items.items() if not item["name"]]
    if not missing:
        return
    candidate, run = DailyRadarCandidate, DailyRadarRun
    names = select(
        candidate.symbol, candidate.name,
        func.row_number().over(partition_by=candidate.symbol,
            order_by=(run.run_date.desc(), run.created_at.desc(), run.id.desc())).label("rank"),
    ).join(run, run.id == candidate.run_id).where(
        candidate.symbol.in_(missing), run.market == "TW", run.run_date <= day,
        public_run_predicate(), func.trim(candidate.name) != "",
    ).subquery()
    for symbol, name in db.execute(select(names.c.symbol, names.c.name).where(names.c.rank == 1)):
        items[symbol]["name"] = name.strip()


def _apply_supports(item: dict[str, Any], snapshot: Phase1AvwapSnapshot | None) -> None:
    if snapshot is None or snapshot.freshness != "fresh":
        return
    item["avwap_freshness"] = "fresh"
    anchors = (snapshot.payload or {}).get("anchors")
    if not isinstance(anchors, dict):
        return
    close = item["close"]
    for key, label in _SUPPORTS.items():
        anchor = anchors.get(key)
        if not isinstance(anchor, dict) or anchor.get("available", True) is not True:
            continue
        avwap = number(anchor.get("avwap"))
        if avwap is None or avwap <= 0:
            continue
        broken = close is not None and close < avwap
        anchor_date = anchor.get("anchor_date")
        item["avwap_anchors"].append({
            "anchor_key": key, "label": label, "avwap": avwap, "broken": broken,
            "anchor_date": anchor_date if isinstance(anchor_date, str) else None,
        })
        if broken:
            item["alerts"].append({
                "code": f"below_avwap_{key}", "severity": "critical", "label": f"跌破 {label} {avwap:g}",
                "detail": f"收盤 {close:g} 低於{label} {avwap:g}",
            })


def _apply_flow(item: dict[str, Any], flow: TaiwanInstitutionalFlow) -> None:
    item["name"] = item["name"] or (flow.name or "").strip() or None
    volume = item["volume"]
    if volume is None or volume <= 0:
        return
    net = item["institutional_net_shares"] = flow.total_net_shares
    if net is None or net >= 0:
        return
    pct = -net / volume * 100
    item["institutional_sell_volume_pct"] = round(pct, 2)
    if -net * 20 >= volume:
        display = f"{round(pct, 1):g}%"
        item["alerts"].append({
            "code": "institutional_net_selling", "severity": "critical",
            "label": f"法人賣超達成交量 {display}",
            "detail": f"當日三大法人淨賣超 {-net:,} 股，佔成交量 {display}",
        })


def _local_signals(db: Session, items: dict[str, dict[str, Any]], day: date) -> tuple[dict, bool]:
    try:
        # A connection savepoint isolates optional table failures without
        # flushing changes from the caller's session.
        with db.no_autoflush, db.connection().begin_nested():
            signals = build_local_selection_signals(
                db, symbols=list(items), run_date=day,
                close_by_symbol={symbol: item["close"] for symbol, item in items.items()},
                avwap_contexts_by_symbol={},  # Support anchors were already evaluated separately.
            )
        return signals, True
    except Exception as exc:
        logger.warning("Sentinel local signals unavailable (%s)", type(exc).__name__)
        return {}, False


def evaluate_sentinel_symbols(
    db: Session, *, symbols: Sequence[str], as_of_date: date | None,
) -> dict[str, dict[str, Any]]:
    items = {symbol: _empty_item(symbol, as_of_date) for symbol in symbols}
    if as_of_date is None or not items:
        return items
    _load_prices(db, items, as_of_date)
    snapshots = get_phase1_avwap_snapshots(db, symbols=symbols, data_date=as_of_date)
    for symbol, item in items.items():
        _apply_supports(item, snapshots.get(symbol))
    for flow in get_institutional_flows(db, symbols=symbols, start_date=as_of_date, end_date=as_of_date):
        _apply_flow(items[flow.symbol], flow)
    _fill_candidate_names(db, items, as_of_date)
    signals, local_signals_ok = _local_signals(db, items, as_of_date)
    for symbol, item in items.items():
        close, ma20 = item["close"], item["ma20"]
        bias20 = (close - ma20) / ma20 * 100 if close is not None and ma20 else None
        flags, _ = evaluate_red_flags(
            local_signals=signals.get(symbol, {}), market_context={}, fundamental_data={},
            bias=bias20, stop_loss_basis=None,
        )
        item["red_flags"] = flags
        alerts = item["alerts"]
        for flag in flags:
            alerts.append({
                "code": f"red_flag_{flag['code']}",
                "severity": "critical" if flag["severity"] == "veto" else "warning",
                "label": flag["title"], "detail": flag["detail"],
            })
        alerts.sort(key=lambda alert: alert["severity"] != "critical")
        if alerts:
            item["status"] = "alert"
        elif (close is not None and ma20 is not None and local_signals_ok
              and item["avwap_freshness"] == "fresh" and item["avwap_anchors"]
              and item["institutional_net_shares"] is not None):
            item["status"] = "watch"
    return items
