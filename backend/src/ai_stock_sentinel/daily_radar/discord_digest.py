"""Private, date-pinned summary of public Radar selections and former leaders."""
from __future__ import annotations

from datetime import date, timedelta
import hashlib
from http.client import HTTPException, HTTPSConnection
from itertools import groupby
import json
import logging
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, load_only

from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.daily_radar.data_quality import technical_data_dates_match_record_date
from ai_stock_sentinel.daily_radar.institutional_flow_repository import get_institutional_flows
from ai_stock_sentinel.daily_radar.local_selection_signals import recent_final_bars, valid_unadjusted_closes
from ai_stock_sentinel.daily_radar.market_bar_repository import get_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.observation_validation import canonical_radar_run_ids
from ai_stock_sentinel.daily_radar.prefilter import REASON_TEXT, SHADOW_EXCLUDED_REASON_CODES
from ai_stock_sentinel.daily_radar.repository import get_final_raw_data_rows_for_symbols
from ai_stock_sentinel.daily_radar.work_queue import database_now, insert
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate as Candidate, DailyRadarRun as Run, SharedBackgroundContext as Receipt, TaiwanDailyBar,
)
from ai_stock_sentinel.taiwan_symbols import taiwan_stock_symbol_predicate


logger = logging.getLogger(__name__)
_WEBHOOK = re.compile(r"https://(?:discord|discordapp)\.com/api/webhooks/[0-9]+/(?!\.{1,2}/?$)[A-Za-z0-9._-]+/?")
_BUCKETS = {"institutional_accumulation": "法人籌碼延續", "price_volume_strengthening": "量價結構轉強",
            "bottoming_reversal": "低位修復", "support_retest": "支撐回測"}
_RISKS = {"overextended": "短線過熱", "flow_conflict": "量價籌碼分歧", "margin_crowding": "融資偏擁擠",
          "market_weakness": "大盤偏弱", "data_gap": "資料缺口"}
_REGIMES = {"constructive": "趨勢偏強", "neutral": "中性觀察", "risk_off": "風險偏高"}
_REASONS = REASON_TEXT | {"margin_risk": "融資風險"}


def _recent_focus(db, run):
    # Limit dates before joining candidates. An empty revision replaces the whole day's old list.
    prior = canonical_radar_run_ids(market=run.market, end_date=run.run_date - timedelta(days=1))
    days = (select(Run.id, Run.run_date).where(Run.id.in_(prior))
            .order_by(Run.run_date.desc()).limit(5).subquery())
    ranked = select(
        Candidate.symbol, Candidate.name, days.c.run_date,
        func.row_number().over(partition_by=Candidate.run_id,
            order_by=(Candidate.observation_score.desc(), Candidate.symbol)).label("rank"),
    ).join(days, days.c.id == Candidate.run_id).where(Candidate.selection_status == "selected")
    if run.market == "TW":
        ranked = ranked.where(taiwan_stock_symbol_predicate(Candidate.symbol))
    rows = ranked.subquery()
    recent = {}
    for row in db.execute(select(rows).where(rows.c.rank <= 10).order_by(rows.c.run_date.desc(), rows.c.rank)):
        recent.setdefault(row.symbol, row)
    return recent


def _label(symbol, name):
    return f"{symbol} {' '.join(name.split())[:16]}"


def _snapshot(row, day):
    snapshot = row.input_snapshot or {}
    dates = row.data_dates or snapshot.get("data_dates") or {}
    if any(str(dates[key]) != str(day) for key in ("ohlcv", "technical_indicators") if key in dates):
        return {}
    return snapshot


def _prices(snapshot):
    quote, indicators = snapshot.get("ohlcv") or {}, snapshot.get("indicators") or {}
    return number(quote.get("close")), number(indicators.get("ma20")), indicators


def _focus_line(row, day):
    close, ma20, indicators = _prices(_snapshot(row, day))
    low = number(indicators.get("prior_low_20d", indicators.get("support_level")))
    defense = f"MA20 {ma20:g}" if ma20 is not None else f"前低 {low:g}" if low is not None else "支撐缺資料"
    price = f"{close:g}" if close is not None else "缺資料"
    risks = "、".join(_RISKS.get(r, r) for r in (row.risk_labels or [])[:5])[:32]
    bucket = _BUCKETS.get(row.primary_bucket, row.primary_bucket[:12])
    return (f"{_label(row.symbol, row.name)}｜{bucket}｜收盤 {price}｜{defense}"
            + (f"｜{risks}" if risks else ""))


def _change(row, snapshot, rejected, net_selling, bar):
    # A risk event takes precedence even when the same candidate's score improved.
    if row and row.prefilter_status in {"rejected", "prefilter_rejected"}:
        rejected = row.prefilter_reasons or rejected or []
    if rejected is not None:
        codes = [r.get("code") if isinstance(r, dict) else r for r in rejected]
        reasons = [_REASONS[c] for c in codes if c in _REASONS and c not in SHADOW_EXCLUDED_REASON_CODES]
        if reasons or not codes:
            return "weak", "初篩未過" + ("・" + reasons[0] if reasons else "")
    close, ma20, indicators = _prices(snapshot)
    if close is not None and ma20 is not None and close < ma20:
        return "weak", f"跌破 MA20 {ma20:g}"
    if net_selling:
        return "weak", "法人轉賣達成交量 5%"
    if not row or row.selection_status != "selected":
        previous = number((snapshot.get("ohlcv") or {}).get("previous_close"))
        if close is not None and previous is not None:
            if close < previous:
                return "weak", "退榜且收低"
        elif bar and bar.close < bar.open:
            return "weak", "退榜且收黑"
    high = number(indicators.get("prior_high_20d", indicators.get("resistance_level")))
    volume_ratio = number(indicators.get("volume_ratio"))
    if (close is not None and high is not None and close > high > 0
            and volume_ratio is not None and volume_ratio >= 1.2):
        return "strong", f"帶量突破前高 {high:g}（量比 {volume_ratio:.2f}）"
    if row and row.selection_status == "selected" and row.repeat_status == "upgraded":
        return "strong", "觀察分數升級"
    return None


def _archive_tracking_snapshots(db: Session, symbols: set[str], day: date) -> dict[str, dict]:
    if not symbols:
        return {}
    bar = TaiwanDailyBar
    # Limit dates across the market before filtering symbols, so a suspension cannot pull in older bars.
    query = (
        recent_final_bars(bar.symbol, bar.market, bar.trade_date, bar.close, bar.high, bar.volume,
                          run_date=day, days=21)
        .where(bar.symbol.in_(symbols)).order_by(bar.symbol, bar.trade_date)
    )
    snapshots = {}
    for symbol, rows in groupby(db.execute(query), key=lambda row: row.symbol):
        history = [row for row in rows if symbol.endswith("." + row.market)]
        if len(history) != 21 or history[-1].trade_date != day or len({r.trade_date for r in history}) != 21:
            continue
        closes = [r.close for r in history]
        if not valid_unadjusted_closes(closes) or any(not isinstance(r.volume, int) or r.volume < 0 for r in history):
            continue
        prior = history[:-1]
        prior_volume = sum(r.volume for r in prior)
        indicators = {"ma20": sum(closes[-20:]) / 20}
        if all(r.high.is_finite() and r.high >= r.close for r in prior):
            indicators["prior_high_20d"] = max(r.high for r in prior)
        if prior_volume > 0:
            indicators["volume_ratio"] = history[-1].volume * 20 / prior_volume
        snapshots[symbol] = {
            "ohlcv": {"close": closes[-1], "previous_close": closes[-2]},
            "indicators": indicators,
        }
    return snapshots


def _tracking(db, run, recent, current):
    changes = {"strong": [], "weak": []}
    if not recent:
        return changes
    day = run.run_date
    rejected = {e["symbol"]: e.get("reasons") or [] for e in run.errors or []
                if e.get("code") == "prefilter_rejected" and e.get("symbol") in recent}
    snapshots = {symbol: _snapshot(current[symbol], day) for symbol in recent.keys() & current.keys()}
    missing_tech_symbols = {
        symbol for symbol in recent
        if symbol not in current
        or (current[symbol].selection_status != "selected" and not snapshots[symbol].get("indicators"))
    }
    raw = {r.symbol: r.technical for r in get_final_raw_data_rows_for_symbols(
        db, symbols=missing_tech_symbols, run_date=day)
        if r.technical and technical_data_dates_match_record_date(r.technical, record_date=day)}
    snapshots.update(raw)
    bars, flows = {}, {}
    if run.market == "TW":
        snapshots.update(_archive_tracking_snapshots(db, missing_tech_symbols - raw.keys(), day))
        bars = {bar.symbol: bar for bar in get_taiwan_daily_bars(
            db, symbols=list(recent), start_date=day, end_date=day)}
        # Daily official share counts, never the cumulative actor metric in the scoring snapshot.
        flows = {(f.symbol, f.trade_date): f.total_net_shares for f in get_institutional_flows(
            db, symbols=list(recent), start_date=min(r.run_date for r in recent.values()), end_date=day)}
    for symbol, prior in recent.items():
        row, bar = current.get(symbol), bars.get(symbol)
        snapshot = snapshots.get(symbol, {})
        before, now = flows.get((symbol, prior.run_date)), flows.get((symbol, day))
        selling = (bar is not None and bar.volume > 0 and before is not None and before >= 0
                   and now is not None and -now * 20 >= bar.volume)
        change = _change(row, snapshot, rejected.get(symbol), selling, bar)
        if change:
            side, reason = change
            if len(changes[side]) < 5:
                changes[side].append(f"{_label(symbol, prior.name)}｜{reason}")
    return changes


def build_digest(db: Session, run: Run) -> str:
    recent = _recent_focus(db, run)
    query = select(Candidate).where(
        Candidate.run_id == run.id,
        (Candidate.selection_status == "selected") | Candidate.symbol.in_(recent),
    ).options(load_only(Candidate.symbol, Candidate.name, Candidate.primary_bucket, Candidate.observation_score,
                        Candidate.selection_status, Candidate.repeat_status, Candidate.risk_labels,
                        Candidate.input_snapshot, Candidate.data_dates, Candidate.prefilter_status, Candidate.prefilter_reasons))
    if run.market == "TW":
        query = query.where(taiwan_stock_symbol_predicate(Candidate.symbol))
    current = {c.symbol: c for c in db.scalars(query)}
    selected = sorted((c for c in current.values() if c.selection_status == "selected"),
                      key=lambda c: (c.repeat_status not in {"new", "upgraded"}, -c.observation_score, c.symbol))
    market = next((c.input_snapshot["market_context"] for c in selected
                   if (c.input_snapshot or {}).get("market_context")), {})
    overview = f"大盤 {_REGIMES.get(market.get('regime'), '資料不足')}｜入選 {len(selected)} 檔"
    otc = market.get("otc_market")
    if isinstance(otc, dict):
        regime = otc.get("regime") if otc.get("freshness", "fresh") == "fresh" else None
        overview += f"｜櫃買 {_REGIMES.get(regime, '資料不足')}"
    # Current breadth stores a fraction. Legacy top-level snapshots store percent.
    summary = market.get("breadth")
    all_market = summary.get("all") if isinstance(summary, dict) and summary.get("freshness", "fresh") == "fresh" else None
    ratio = number(all_market.get("pct_above_ma20")) if isinstance(all_market, dict) else None
    breadth = ratio * 100 if ratio is not None and 0 <= ratio <= 1 else number(market.get("pct_above_ma20"))
    if breadth is not None:
        overview += f"｜站上 MA20 {round(breadth, 2):g}%"
    if market.get("index_breadth_divergence") is True:
        overview += "｜指數與廣度背離"
    changes = _tracking(db, run, recent, current)
    lines = [f"**{run.run_date} {run.market} 盤後雷達**", overview, "**今日 Top 5 焦點**",
             *([_focus_line(c, run.run_date) for c in selected[:5]] or ["無入選標的"]),
             "**近期焦點｜前 5 個公開交易日 Top 10**", "轉強／突破確認", *(changes["strong"] or ["無"]),
             "轉弱／破線失效", *(changes["weak"] or ["無"])]
    # Bound fields above so a long name cannot displace either tracking section.
    return "\n".join(lines).encode("utf-16-le")[:4000].decode("utf-16-le", errors="ignore")


def _digest_with_hash(db: Session, run: Run) -> tuple[str, str]:
    content = build_digest(db, run)
    return content, hashlib.sha256(content.encode("utf-8")).hexdigest()


def _send(url: str, content: str) -> None:
    parsed = urlsplit(url)
    connection = HTTPSConnection(parsed.hostname, timeout=8)
    try:
        body = json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode()
        connection.request("POST", parsed.path + "?wait=true", body, {"Content-Type": "application/json"})
        if not 200 <= connection.getresponse().status < 300:
            raise OSError("Discord rejected notification")
    finally:
        connection.close()


def notify_discord(db: Session, *, market: str, run_date: date, force: bool = False,
                   webhook_url: str | None = None) -> dict:
    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip() or (webhook_url or "").strip()
    if not url:
        return {"status": "skipped", "reason": "webhook_not_configured"}
    if not _WEBHOOK.fullmatch(url):
        logger.warning("Invalid Discord webhook URL. Skipping Radar notification.")
        return {"status": "skipped", "reason": "invalid_webhook_url"}

    published = canonical_radar_run_ids(market=market, start_date=run_date, end_date=run_date)
    run = db.scalar(select(Run).where(Run.id.in_(published)))
    if run is None or run.status != "completed":
        return {"status": "skipped", "reason": "no_published_run"}
    run_id = run.id
    symbol = f"__MARKET_{market}__"
    context_type = "discord_radar_digest"
    content = None
    if not force:
        latest_fresh = db.scalar(
            select(Receipt.payload).where(
                Receipt.symbol == symbol, Receipt.context_type == context_type,
                Receipt.as_of_date == run_date, Receipt.freshness == "fresh",
            ).order_by(Receipt.updated_at.desc(), Receipt.id.desc()).limit(1)
        )
        if latest_fresh is not None:
            if latest_fresh.get("run_id") == run_id:
                return {"status": "already_sent", "run_id": run_id}
            content, content_sha256 = _digest_with_hash(db, run)
            if latest_fresh.get("content_sha256") == content_sha256:
                return {"status": "already_sent", "run_id": run_id}

    key = f"discord_digest:{market}:{run_date}:run-{run_id}"
    receipt_key = (Receipt.symbol == symbol) & (Receipt.context_type == context_type) & (Receipt.replay_key == key)
    attempt = uuid4().hex
    now = database_now(db)
    # Reserve the unique receipt briefly. A crashed worker can be replaced after two minutes.
    pending = {"payload": {"attempt": attempt, "run_id": run_id}, "updated_at": now}
    claim = insert(db, Receipt).values(
        symbol=symbol, context_type=context_type, replay_key=key,
        applicable_consumers=["internal_digest"], source={"provider": "daily_radar"},
        as_of_date=run_date, freshness="unknown", **pending,
    ).on_conflict_do_update(
        index_elements=["symbol", "context_type", "replay_key"], set_=pending,
        where=(Receipt.freshness == "unknown") & (Receipt.updated_at < now - timedelta(minutes=2)),
    ).returning(Receipt.id)
    receipt_id = db.scalar(claim)
    if receipt_id is None:
        if db.scalar(select(Receipt.freshness).where(receipt_key)) != "fresh":
            return {"status": "skipped", "reason": "delivery_in_progress"}
        if not force:
            return {"status": "already_sent", "run_id": run_id}

    if content is None:
        content, content_sha256 = _digest_with_hash(db, run)
    db.commit()  # Do not hold a DB connection during network I/O.
    owned = (Receipt.id == receipt_id) & (Receipt.payload["attempt"].as_string() == attempt)
    try:
        _send(url, content)
    except (OSError, HTTPException):
        logger.warning("Discord delivery failed for Daily Radar run %s", run_id)
        if receipt_id is not None:
            db.execute(delete(Receipt).where(owned))
            db.commit()
        return {"status": "failed", "reason": "delivery_failed", "run_id": run_id}
    target = receipt_key if force and receipt_id is None else owned
    db.execute(update(Receipt).where(target).values(
        freshness="fresh", updated_at=database_now(db),
        payload={"run_id": run_id, "content_sha256": content_sha256},
    ))
    db.commit()
    return {"status": "sent", "run_id": run_id}
