"""Local, date-pinned Radar preview. Only the shared snapshot is written here."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from itertools import groupby, takewhile
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.institutional_flow_repository import DEFAULT_INSTITUTIONAL_FLOW_DATASET
from ai_stock_sentinel.daily_radar.local_selection_signals import (
    build_local_selection_signals, final_bars, recent_final_bar_dates, recent_final_bars,
    valid_unadjusted_closes,
)
from ai_stock_sentinel.daily_radar.market_session import MarketSessionProvider, MarketSessionProviderError
from ai_stock_sentinel.daily_radar.prefilter import REASON_TEXT
from ai_stock_sentinel.daily_radar.repository import get_daily_radar_run_by_date, public_run_predicate
from ai_stock_sentinel.daily_radar.schemas import (
    DailyRadarEarlyFlashResponse, EarlyFlashCandidate, EarlyFlashRunResponse, EveningReview,
    EveningReviewDrop, EveningReviewSelection,
)
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_tw_stock_id
from ai_stock_sentinel.daily_radar.work_queue import database_now, insert
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate, DailyRadarRun, SharedBackgroundContext as Context,
    TaiwanDailyBar as Bar, TaiwanInstitutionalFlow as Flow, TaiwanInstitutionalReportSnapshot as Report,
)
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


FLASH_CONTEXT = "daily_radar_early_flash"
_EXCHANGES = ("TW", "TWO")
_POOL_SIZE = 80


def _missing_archives(db: Session, day: date) -> list[str]:
    reports = set(db.scalars(select(Report.market).where(
        Report.trade_date == day, Report.dataset == DEFAULT_INSTITUTIONAL_FLOW_DATASET,
        Report.status == "completed", Report.row_count > 0,
    )))
    bars = set(db.scalars(final_bars(Bar.market, run_date=day).where(Bar.trade_date == day).distinct()))
    return [f"{kind}:{exchange}" for kind, ready in (("institutional_flows", reports), ("market_bars", bars))
            for exchange in _EXCHANGES if exchange not in ready]


def _flows(db: Session, days: list[date]) -> dict:
    query = (select(Flow.symbol, Flow.market, Flow.trade_date, Flow.name, Flow.foreign_net_shares,
                    Flow.investment_trust_net_shares, Flow.total_net_shares)
             .join(Report, Report.id == Flow.snapshot_id)
             .where(Flow.trade_date.in_(days), Flow.dataset == DEFAULT_INSTITUTIONAL_FLOW_DATASET,
                    Report.market == Flow.market, Report.trade_date == Flow.trade_date,
                    Report.dataset == Flow.dataset, Report.status == "completed", Report.row_count > 0))
    return {(row.symbol, row.trade_date): row for row in db.execute(query) if row.symbol.endswith("." + row.market)}


def _price_history(db: Session, day: date, days: list[date]):
    # Fix the calendar across symbols. A trading halt must not pull in older bars.
    query = recent_final_bars(
        Bar.symbol, Bar.market, Bar.name, Bar.trade_date, Bar.close, Bar.low, Bar.high,
        Bar.volume, Bar.amount, run_date=day, days=60,
    ).order_by(Bar.symbol, Bar.trade_date.desc()).execution_options(yield_per=2000)
    for symbol, rows in groupby(db.execute(query), key=lambda row: row.symbol):
        if not is_supported_taiwan_symbol(symbol) or not is_daily_radar_supported_tw_stock_id(symbol.split(".")[0]):
            continue
        history = [r for r in rows if symbol.endswith("." + r.market)]
        if len(history) < 21 or [r.trade_date for r in history[:21]] != days[:21]:
            continue
        closes = [r.close for r in reversed(history)]
        if not valid_unadjusted_closes(closes[-21:]):
            continue
        ma20 = float(sum(closes[-20:]) / 20)
        ma60 = float(sum(closes) / 60) if len(closes) == 60 and valid_unadjusted_closes(closes) else None
        yield history[:21], ma20, ma60


def _screen(history, ma20, ma60, flows: dict) -> dict[str, Any] | None:
    today, *prior = history
    close, previous = float(today.close), float(prior[0].close)
    if close < 20 or today.volume <= 0 or any(
        r.volume < 0 or not (0 < r.low <= r.close <= r.high) for r in history
    ):
        return None
    low, high = float(min(r.low for r in prior)), float(max(r.high for r in prior))
    # Require actual proximity to the floor when trading below the moving average.
    retest = low <= close and float(today.low) <= low * 1.03
    if close < ma20 and not retest:
        return None
    recent = [flows.get((today.symbol, r.trade_date)) for r in history[:5]]
    flow = recent[0]
    if not flow or max(flow.total_net_shares, flow.foreign_net_shares, flow.investment_trust_net_shares) <= 0:
        return None

    def streak(field: str) -> int:
        return sum(1 for _ in takewhile(lambda r: r is not None and getattr(r, field) > 0, recent))

    foreign_days = streak("foreign_net_shares")
    trust_days = streak("investment_trust_net_shares")
    consecutive = max(foreign_days, trust_days, streak("total_net_shares"))
    average_volume = sum(r.volume for r in prior) / 20
    if average_volume <= 0:
        return None
    amounts = [r.amount for r in history[:20]]
    turnover = (sum(amounts) / 20 if all(a is not None and a > 0 for a in amounts)
                else close * average_volume) / 1_000_000
    if turnover < (60 if consecutive >= 2 else 150):
        return None
    volume_ratio = today.volume / average_volume
    net_ratio = flow.total_net_shares / average_volume
    breakout = close > high and volume_ratio >= 1.2
    rebound = previous < ma20 <= close and close > previous
    if breakout:
        bucket = "price_volume_strengthening"
    elif close < ma20:
        bucket = "support_retest"
    elif rebound:
        bucket = "bottoming_reversal"
    elif consecutive >= 2 or (foreign_days and trust_days):
        bucket = "institutional_accumulation"
    else:
        bucket = "support_retest" if retest else "price_volume_strengthening"

    # Rank locally before loading more expensive per-symbol evidence.
    strength = 4 * consecutive + round(max(-10, min(20, net_ratio * 100)))
    if foreign_days and trust_days:
        strength += 8
    structure = (10 if close >= ma20 else 0) + (8 if close >= ma20 and volume_ratio >= 1.2 else 0)
    structure += 10 if breakout else 6 if retest or rebound else 0
    return dict(
        symbol=today.symbol, name=today.name or flow.name or "", close=close, previous_close=previous,
        change_pct=round((close / previous - 1) * 100, 4), ma20=ma20, ma60=ma60,
        bias20=round((close / ma20 - 1) * 100, 4), prior_low_20d=low, prior_high_20d=high,
        volume=today.volume, avg_volume_20=average_volume, volume_ratio=round(volume_ratio, 6),
        avg_turnover_value_million=round(turnover, 4), total_net_shares=flow.total_net_shares,
        institutional_net_shares=flow.total_net_shares, foreign_net_shares=flow.foreign_net_shares,
        investment_trust_net_shares=flow.investment_trust_net_shares,
        institutional_net_shares_5d=sum(r.total_net_shares for r in recent) if all(recent) else None,
        institutional_volume_ratio=round(net_ratio, 6), consecutive_buy_days=consecutive,
        foreign_buy_days=foreign_days, investment_trust_buy_days=trust_days,
        primary_bucket=bucket, early_score=15 + strength + structure,
    )


def _apply_signals(row: dict, signals: dict) -> EarlyFlashCandidate | None:
    fundamental = signals.get("fundamental", {})
    event = signals.get("event_risk", {})
    if event.get("is_disposal") is True or any(fundamental.get(flag) is True for flag in (
        "is_loss_making", "non_operating_earnings_reliance", "revenue_contracting",
    )):
        return None
    score = row["early_score"]
    warnings = []
    if event.get("is_attention"):
        warnings.append("注意股警示")
    days = event.get("days_to_ex_dividend")
    if event.get("upcoming_ex_dividend") and days is not None and 0 <= days <= 10:
        warnings.append(f"近 {days} 日除權息")
    if fundamental.get("revenue_accelerating"):
        score += 5
    etf = signals.get("active_etf", {})
    if etf.get("freshness") == "fresh":
        buyers, sellers = etf.get("active_buy_fund_count"), etf.get("active_sell_fund_count")
        if buyers == 0 and sellers is not None and sellers >= 2:
            warnings.append("主動式 ETF 減持")
        if sellers == 0 and buyers is not None and buyers >= 2:
            score += 5
    chip = signals.get("chip", {})
    if (chip.get("major_holders_freshness") == "fresh" and chip.get("lending_pressure") == "elevated"
            and any(chip.get(k) is not None and chip[k] < 0
                    for k in ("large_holder_400_delta_pct_pts", "thousand_lot_delta_pct_pts"))):
        warnings.append("借券壓力偏高")
    if row["bias20"] > 10:
        warnings.append("短線偏熱")
    avwap = signals.get("avwap", {})
    if avwap.get("freshness") == "fresh" and any(
        a.get("available") and a.get("avwap") is not None and 0 < a["avwap"] <= row["close"]
        for a in avwap.get("anchors", {}).values()
    ):
        score += 5
    score = max(0, min(100, score - 5 * len(warnings)))
    return EarlyFlashCandidate(**(row | {"warnings": warnings, "early_score": score}))


def _build_snapshot(db: Session, day: date) -> dict:
    days = list(db.scalars(recent_final_bar_dates(run_date=day, days=60)))
    flows = _flows(db, days[:5])
    breadth = {m: {"total": 0, "above_ma20": 0} for m in (*_EXCHANGES, "all")}
    screened = []
    for history, ma20, ma60 in _price_history(db, day, days):
        for market in (history[0].market, "all"):
            breadth[market]["total"] += 1
            breadth[market]["above_ma20"] += int(float(history[0].close) >= ma20)
        if row := _screen(history, ma20, ma60, flows):
            screened.append(row)
    for item in breadth.values():
        item["pct_above_ma20"] = item["above_ma20"] / item["total"] if item["total"] else None
    screened.sort(key=lambda r: (-r["early_score"], -r["institutional_volume_ratio"], r["symbol"]))
    pool = screened[:_POOL_SIZE]
    closes = {r["symbol"]: r["close"] for r in pool}
    signals = build_local_selection_signals(db, symbols=list(closes), run_date=day, close_by_symbol=closes)
    candidates = [c for r in pool if (c := _apply_signals(r, signals.get(r["symbol"], {})))]
    candidates.sort(key=lambda c: (-c.early_score, -c.institutional_volume_ratio, c.symbol))
    return {"generated_at": database_now(db).isoformat(), "market_overview": breadth,
            "candidates": [c.model_dump() for c in candidates[:10]]}


def flash_snapshot(db: Session, *, market: str, run_date: date | None) -> Context | None:
    query = select(Context).where(
        Context.symbol == f"__MARKET_{market}__", Context.context_type == FLASH_CONTEXT,
        Context.freshness == "fresh", Context.as_of_date.is_not(None),
    )
    if run_date is not None:
        query = query.where(Context.as_of_date == run_date)
    return db.scalar(query.order_by(Context.as_of_date.desc(), Context.id.desc()).limit(1))


def run_early_flash(db: Session, *, market: str, run_date: date, provider: MarketSessionProvider) -> EarlyFlashRunResponse:
    session = provider.resolve(market=market, run_date=run_date)
    if session.market != market or session.run_date != run_date or session.status not in ("open", "closed"):
        raise MarketSessionProviderError("market_session_mismatch")
    if session.status == "closed":
        return EarlyFlashRunResponse(status="market_closed", market=market, run_date=run_date)
    missing = _missing_archives(db, run_date)
    if missing:
        return EarlyFlashRunResponse(status="waiting_official_archive", market=market,
                                     run_date=run_date, missing_archives=missing)
    # The 17:45 retry must preserve the exact preview against which the evening is compared.
    snapshot = flash_snapshot(db, market=market, run_date=run_date)
    if snapshot is None:
        payload = _build_snapshot(db, run_date)
        db.execute(insert(db, Context).values(
            symbol=f"__MARKET_{market}__", context_type=FLASH_CONTEXT, as_of_date=run_date,
            replay_key=f"{FLASH_CONTEXT}:{market}:{run_date}", freshness="fresh",
            applicable_consumers=["daily_radar", "*"], payload=payload,
            source={"provider": "daily_radar", "trade_date": str(run_date)},
        ).on_conflict_do_nothing(index_elements=["symbol", "context_type", "replay_key"]))
        db.commit()
        snapshot = flash_snapshot(db, market=market, run_date=run_date)
    return EarlyFlashRunResponse(status="completed", market=market, run_date=run_date,
                                 candidate_count=len(snapshot.payload["candidates"]))


def focus_order(candidate: DailyRadarCandidate):
    """Match the formal Discord Top 5, including its new/upgraded priority."""
    return candidate.repeat_status not in {"new", "upgraded"}, -candidate.observation_score, candidate.symbol


def _drop_reason(candidate, errors: list) -> str:
    reasons = list(candidate.prefilter_reasons or []) if candidate else []
    rejected = candidate and candidate.prefilter_status in {"rejected", "prefilter_rejected", "stale_data"}
    for error in errors:
        if error.get("code") in {"prefilter_rejected", "prefilter_stale_data"}:
            rejected = True
            reasons.extend(error.get("reasons") or [])
        elif error.get("code") in REASON_TEXT:
            reasons.append(error["code"])
    codes = [reason.get("code") if isinstance(reason, dict) else reason for reason in reasons]
    if "margin_crowding" in codes or (candidate and "margin_crowding" in (candidate.risk_labels or [])):
        return "融資偏擁擠剔除"
    for code in codes:
        if code in REASON_TEXT:
            return f"初篩未過・{REASON_TEXT[code]}"
    return "初篩未過" if rejected or codes else "排序退居榜外"


def evening_review(snapshot: Context, run: DailyRadarRun, current: dict[str, DailyRadarCandidate]) -> EveningReview:
    first = {r["symbol"]: r for r in snapshot.payload["candidates"][:5]}
    selected = sorted((c for c in current.values() if c.selection_status == "selected"), key=focus_order)
    ranks = {c.symbol: rank for rank, c in enumerate(selected, 1)}
    errors = defaultdict(list)
    for error in run.errors or []:
        if isinstance(error, dict) and error.get("symbol") in first:
            errors[error["symbol"]].append(error)

    def selection(c):
        return EveningReviewSelection(symbol=c.symbol, name=c.name, formal_rank=ranks[c.symbol],
                                      formal_score=c.observation_score,
                                      margin_crowding="margin_crowding" in (c.risk_labels or []))

    return EveningReview(
        retained=[selection(current[s]) for s in first if s in ranks],
        dropped=[EveningReviewDrop(symbol=s, name=r["name"], reason=_drop_reason(current.get(s), errors[s]))
                 for s, r in first.items() if s not in ranks],
        newly_promoted=[selection(c) for c in selected[:5] if c.symbol not in first],
    )


def read_early_flash(db: Session, *, market: str, run_date: date | None) -> DailyRadarEarlyFlashResponse:
    snapshot = flash_snapshot(db, market=market, run_date=run_date)
    if snapshot is None or (run_date is None and db.scalar(select(DailyRadarRun.id).where(
        DailyRadarRun.market == market, public_run_predicate(), DailyRadarRun.run_date > snapshot.as_of_date,
    ).limit(1)) is not None):
        return DailyRadarEarlyFlashResponse(status="none", market=market, run_date=run_date)
    formal = get_daily_radar_run_by_date(db, market=market, run_date=snapshot.as_of_date)
    review = None
    if formal:
        current = {c.symbol: c for c in formal.candidates if market != "TW" or is_supported_taiwan_symbol(c.symbol)}
        review = evening_review(snapshot, formal, current)
    return DailyRadarEarlyFlashResponse(
        status="completed", market=market, run_date=snapshot.as_of_date,
        generated_at=snapshot.payload["generated_at"], market_overview=snapshot.payload["market_overview"],
        candidates=snapshot.payload["candidates"], formal_published=formal is not None,
        formal_run_id=formal.id if formal else None, evening_review=review,
    )
