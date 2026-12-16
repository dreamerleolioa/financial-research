"""Read-only Radar evidence for both newly computed and cached analyses."""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy.orm import Session

from ai_stock_sentinel.analysis.application.response_builder import dedupe_strings
from ai_stock_sentinel.analysis.schemas import AnalyzeResponse
from ai_stock_sentinel.analysis.strategy_generator import resolve_close
from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.clock import TAIPEI_TZ
from ai_stock_sentinel.daily_radar.local_selection_signals import build_local_selection_signals
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_symbol
from ai_stock_sentinel.shared_context import SHARED_CONTEXT_CONSUMER_ANALYZE
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


logger = logging.getLogger(__name__)


def _effective_date(snapshot: dict[str, Any], today: date) -> date:
    dates = snapshot.get("data_dates")
    closes = snapshot.get("recent_close_dates")
    day = dates.get("ohlcv") if isinstance(dates, dict) else None
    day = day or snapshot.get("data_date") or (closes[-1] if isinstance(closes, list) and closes else None)
    if day:
        return min(today, date.fromisoformat(day))
    if snapshot.get("fetched_at"):
        fetched = datetime.fromisoformat(snapshot["fetched_at"])
        if fetched.tzinfo:
            fetched = fetched.astimezone(TAIPEI_TZ)
        return min(today, fetched.date())
    return today


def _project_signals(signals: dict[str, Any], day: date) -> dict[str, Any] | None:
    # Radar emits a row even for a symbol with no local history. Do not present
    # empty accumulators as verified zero changes in the analysis response.
    fundamental = signals.get("fundamental") or {}
    chip = signals.get("chip") or {}
    etf = signals.get("active_etf") or {}
    avwap = signals.get("avwap") or {}
    peer = signals.get("peer_strength") or {}
    event = signals.get("event_risk") or {}
    has_event_snapshot = event.get("freshness") == "fresh" or any(
        event.get(key) is True for key in ("is_disposal", "is_attention", "upcoming_ex_dividend")
    )
    if (
        fundamental.get("status") == "unavailable" and fundamental.get("revenue_status") == "unavailable"
        and etf.get("freshness") == "missing" and avwap.get("freshness") == "missing"
        and chip.get("major_holders_freshness") == "missing" and chip.get("lending_pressure") == "missing"
        and peer.get("return_20d") is None and not peer.get("industry_name")
        and not has_event_snapshot
    ):
        return None
    if etf.get("freshness") == "missing":
        etf = {"freshness": "missing", "as_of_date": None, "direction": None,
               "active_buy_fund_count": None, "active_sell_fund_count": None}
    return {
        "as_of_date": day.isoformat(), "fundamental": fundamental, "active_etf": etf,
        "chip": chip, "avwap": avwap, "peer_strength": peer,
        **({"event_risk": event} if has_event_snapshot else {}),
    }


def _conditions(signals: dict[str, Any]) -> tuple[list[str], list[str]]:
    observations, risks = [], []
    fundamental = signals.get("fundamental") or {}
    if fundamental.get("revenue_status") == "available" and fundamental.get("revenue_accelerating") is True:
        observations.append("當月營收年增加速")
    if fundamental.get("non_operating_earnings_reliance") is True:
        risks.append("稅後有盈餘但本業未獲利，留意業外依賴")

    event = signals.get("event_risk") or {}
    if event.get("is_disposal") is True:
        status = "即將進入" if event.get("disposal_status") == "upcoming" else "目前處於"
        risks.append(f"{status}處置交易管制期間，暫停建立新部位")
    if event.get("is_attention") is True:
        risks.append("近期列為注意股，留意異常波動與後續處置公告")
    if event.get("upcoming_ex_dividend") is True:
        risks.append("近 10 日內預定除權息，留意價格調整與稅費影響")

    etf = signals.get("active_etf") or {}
    if etf.get("freshness") == "fresh":
        increased = number(etf.get("active_buy_fund_count"))
        decreased = number(etf.get("active_sell_fund_count"))
        if increased is not None and increased >= 2 and decreased == 0:
            observations.append("多檔主動式 ETF 同步增持")
        if decreased is not None and decreased >= 2 and increased == 0:
            risks.append("多檔主動式 ETF 同步減持")

    chip = signals.get("chip") or {}
    delta = number(chip.get("thousand_lot_delta_pct_pts"))
    if chip.get("major_holders_freshness") == "fresh" and delta is not None:
        if delta > 0:
            observations.append("千張大戶持股比重上升")
        elif delta < 0 and chip.get("lending_pressure") == "elevated":
            risks.append("大戶持股比重下降且借券壓力偏高")
    return observations, risks


def attach_local_signals(
    response: AnalyzeResponse, db: Session, *, symbol: str, today: date,
) -> Literal["ok", "empty", "read_failed"]:
    response.local_signals = None
    if not isinstance(db, Session) or not (
        is_supported_taiwan_symbol(symbol) and is_daily_radar_supported_symbol(symbol)
    ):
        return "empty"
    snapshot = response.snapshot
    if not snapshot or snapshot.get("symbol", symbol) != symbol:
        return "empty"
    try:
        effective_date = _effective_date(snapshot, today)
        current_price = resolve_close(snapshot)
        # A connection savepoint isolates missing optional tables on PostgreSQL
        # without flushing pending application changes via Session.begin_nested().
        with db.no_autoflush, db.connection().begin_nested():
            evidence = build_local_selection_signals(
                db, symbols=[symbol], run_date=effective_date, close_by_symbol={symbol: current_price},
                consumer=SHARED_CONTEXT_CONSUMER_ANALYZE,
            ).get(symbol)
        signals = _project_signals(evidence, effective_date) if evidence else None
        if not signals:
            return "empty"
        observations, risks = _conditions(signals)
    except Exception as exc:
        logger.warning("local_signals_read_failed", extra={"symbol": symbol, "error_type": type(exc).__name__})
        return "read_failed"
    response.local_signals = signals
    response.observation_conditions = dedupe_strings([*response.observation_conditions, *observations])
    response.discipline_triggers = dedupe_strings([*response.discipline_triggers, *risks])
    return "ok"
