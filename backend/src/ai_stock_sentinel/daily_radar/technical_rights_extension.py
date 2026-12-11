"""Verify changes in Yahoo's price basis against dated exchange evidence."""
from calendar import monthrange
from contextlib import contextmanager
from datetime import date, timedelta
from math import isclose, prod

import pandas as pd
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
from ai_stock_sentinel.clock import today_taipei
from ai_stock_sentinel.daily_radar.disclosed_rights import dated_subscription_filing
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_ADJUSTMENT_MODE, DEFAULT_MARKET_BAR_DATASET, get_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.next_open_action_scope import _events
from ai_stock_sentinel.daily_radar.price_acceptance import quotes_match, verify_signal_bars
from ai_stock_sentinel.daily_radar.rights_terms import read_terms
from ai_stock_sentinel.daily_radar.signal_quote import checked_quote
from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore, fingerprint
from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
from ai_stock_sentinel.daily_radar.technical_repair import (
    POST_SESSION_ACTION, PRICE_FIELDS, TechnicalRepairRejected, unscale_post_session_history, verified_rights_extension,
)
from ai_stock_sentinel.daily_radar.trading_calendar import OfficialTradingCalendarProvider, months
from ai_stock_sentinel.daily_radar.work_queue import LostLease
from ai_stock_sentinel.db.models import RadarSourceSnapshot, StockRawData


def _official_bars(db, symbol, start, run_date, *, lock=False, current=None):
    end = run_date if current is None else run_date - timedelta(days=1)
    bars = get_taiwan_daily_bars(db, symbols=[symbol], start_date=start,
                                 end_date=end, lock_for_read=lock)
    if current is not None:
        if (current.symbol != symbol or current.trade_date != run_date or not current.is_final
                or current.dataset != DEFAULT_MARKET_BAR_DATASET or current.adjustment_mode != DEFAULT_ADJUSTMENT_MODE):
            raise TechnicalRepairRejected("official_bar_invalid")
        bars.append(current)
    market, provider = ("TWO", "tpex") if symbol.endswith(".TWO") else ("TW", "twse")
    if any(b.source_provider != provider or b.market != market for b in bars):
        raise TechnicalRepairRejected("official_bar_invalid")
    return [{"date": str(b.trade_date), **{f.lower(): float(getattr(b, f.lower())) for f in PRICE_FIELDS},
             "volume": b.volume} for b in bars]


def _prior_rows(symbol, run_date):
    return select(StockRawData).where(
        StockRawData.symbol == symbol, StockRawData.record_date < run_date,
        StockRawData.record_date >= run_date - timedelta(days=14), StockRawData.raw_data_is_final.is_(True),
    ).order_by(StockRawData.record_date.desc())


def verify_at_persistence(db, symbol, run_date, proof):
    """Fence the mutable inputs of a cached repair until the raw row is committed."""
    previous = date.fromisoformat(proof["previous_anchor"]["date"])
    # A range archive can hold yesterday while an inline upsert already holds today.
    # Contention aborts the repair without waiting for another writer's row.
    try:
        with db.begin_nested():
            bars = _official_bars(db, symbol, previous, run_date, lock=True)
            row = db.scalar(_prior_rows(symbol, run_date).limit(1).with_for_update(read=True, nowait=True)
                            .execution_options(populate_existing=True))
    except OperationalError as exc:
        if getattr(exc.orig, "pgcode", None) != "55P03":
            raise
        raise TechnicalRepairRejected("rights_extension_inputs_busy") from exc
    sources = ((row.technical or {}).get("source_provenance") or {}) if row else {}
    if (row is None or row.record_date != previous or sources.get("accepted_adjusted_history") != proof["previous_history"]
            or sources.get("official_signal_anchor") != proof["previous_anchor"]
            or bars != proof["official_bars"]):
        raise TechnicalRepairRejected("rights_extension_inputs_changed")


def _accepted_frame(db, store, row, start, receipt):
    capture = db.get(RadarSourceSnapshot, receipt["snapshot_id"])
    if capture is None:
        raise TechnicalRepairRejected("prior_accepted_history_missing")
    payload, actual = store._read(capture)
    params = capture.request.get("params", {})
    if (actual != receipt or capture.request.get("operation") != "technical-adjusted-history"
            or params.get("stage") != "accepted_after_existing_integrity_checks"
            or params.get("symbol") != row.symbol or params.get("run_date") != str(row.record_date)
            or params.get("start_date", "9999") > str(start)
            or payload.get("price_basis") != "adjusted_price"):
        raise TechnicalRepairRejected("prior_history_identity_mismatch")
    frame = pd.DataFrame.from_records(payload["records"]).set_index("date")
    frame.index = pd.to_datetime(frame.index)
    frame = frame.loc[frame.index >= pd.Timestamp(start), [*PRICE_FIELDS, "Volume"]]
    days = list(frame.index.date)
    if not days or days[-1] != row.record_date or days != sorted(set(days)):
        raise TechnicalRepairRejected("prior_history_dates_invalid")
    return frame


def _previous_history(db, store, symbol, run_date, start, current):
    row = db.scalar(_prior_rows(symbol, run_date).limit(1))
    if row is None:
        raise TechnicalRepairRejected("prior_accepted_history_missing")
    tech = row.technical or {}
    sources = tech.get("source_provenance") or {}
    anchor = sources.get("official_signal_anchor")
    receipt = sources.get("accepted_adjusted_history") or {}
    quote = checked_quote(tech.get("signal_quote"), symbol=symbol, trade_date=row.record_date, ohlcv=tech.get("ohlcv"))
    verified, _ = verify_signal_bars(db, [row], run_date=row.record_date)
    if (not anchor or anchor != verified.get(symbol) or not receipt.get("snapshot_id")
            or quote.get("history_receipt") != receipt):
        raise TechnicalRepairRejected("prior_official_anchor_mismatch")
    frame = _accepted_frame(db, store, row, start, receipt)
    if float(frame.iloc[-1]["Volume"]) != quote["ohlcv"]["volume"]:
        raise TechnicalRepairRejected("prior_official_anchor_mismatch")
    candles = _official_bars(db, symbol, row.record_date, run_date, current=current)
    return row.record_date, frame, candles, receipt, anchor


def _post_session_baselines(db, store, symbol, frame, run_date, current):
    start = frame.index[0].date()
    bars = _official_bars(db, symbol, start, run_date, current=current)
    by_date = {bar["date"]: bar for bar in bars}
    needed = set(frame.index[:-1].date)
    candidates = _prior_rows(symbol, run_date).where(StockRawData.record_date >= max(needed, default=start))
    for row in db.scalars(candidates):
        source = (row.technical or {}).get("source_provenance") or {}
        receipt = source.get("accepted_adjusted_history") or {}
        if not receipt.get("snapshot_id"):
            continue
        try:
            prior = _accepted_frame(db, store, row, start, receipt)
        except (KeyError, TypeError, ValueError):
            continue
        if not needed.issubset(prior.index.date):
            continue
        anchor = by_date.get(str(row.record_date))
        previous_quote = {k.lower(): prior.iloc[-1][k] for k in PRICE_FIELDS}
        if anchor is not None and quotes_match(previous_quote, anchor):
            return prior, bars
    return None, bars


@contextmanager
def _repair_evidence(store):
    # Include cache hits in the proof and forward dependency waits even on rejection.
    evidence = SourceSnapshotStore(store.bind, clock=store.clock, ttl=store.ttl)
    try:
        yield evidence
    finally:
        store.captured_count += evidence.captured_count
        store.dependencies.update(evidence.dependencies)
        store.seen.update(evidence.seen)


def _action_factor(event, terms):
    close = event["previous_close"]
    if event["notice"] in {"息", "除息"}:
        cash = event.get("cash_dividend")
        if cash is not None and 0 < cash < close:
            return (close - cash) / close
    elif terms and event["notice"] in {"權", "除權", "權息", "除權息"}:
        # read_terms validates the allocation and provides cash only on mixed notices.
        cash = terms.get("cash_per_share", 0)
        if 0 <= cash < close:
            if terms["kind"] == "stock_distribution":
                return (close - cash) / (close * (1 + terms["free_shares_per_thousand"] / 1000))
            if terms["kind"] == "cash_rights_issue":
                rate = terms["subscription_shares_per_thousand"] / 1000
                return (close - cash + terms["subscription_price"] * rate) / ((1 + rate) * close)
    raise TechnicalRepairRejected("post_session_action_terms_unverified")


def _verify_pre_ex_close(run_date, first_day, previous_close, current_close, evidence):
    if isclose(previous_close, current_close, rel_tol=1e-7, abs_tol=.005):
        return
    # An intervening trading session can explain a different pre-ex close.
    if first_day > run_date + timedelta(days=1):
        calendar = OfficialTradingCalendarProvider(source_store=evidence).fetch(start_date=run_date, end_date=first_day)
        if any(run_date < day < first_day for day in calendar.sessions):
            return
    raise TechnicalRepairRejected("post_session_action_previous_close_mismatch")


def _published_adjustments(symbol, start, end, provider):
    terms = {}

    def collect_terms(ticker, day, row, source):
        terms[str(day)] = read_terms(ticker, day, row, source, provider.capture_twse_report)

    adjustments = []
    seen_dates = set()
    for month in months(start, end):
        first = max(month, start)
        last = min(month.replace(day=monthrange(month.year, month.month)[1]), end)
        for event in _events(symbol, first, last, provider, record_rights=collect_terms):
            day = date.fromisoformat(event["effective_date"])
            if not first <= day <= last or day in seen_dates or event["family"] != "rights":
                raise TechnicalRepairRejected("post_session_action_scope_unverified")
            seen_dates.add(day)
            official_terms = terms.get(event["effective_date"])
            adjustment = event | {"factor": _action_factor(event, official_terms)}
            if official_terms:
                adjustment["terms"] = official_terms
            adjustments.append(adjustment)
    return sorted(adjustments, key=lambda event: event["effective_date"])


def recover_post_session_corporate_action(store, symbol, frame, *, run_date, current, as_of_date=None):
    """Return None only when there is no effective event to explain the mismatch."""
    start = run_date + timedelta(days=1)
    end = as_of_date or today_taipei(store.clock())
    if end < start:
        return None
    with _repair_evidence(store) as evidence:
        provider = RecoveringResearchPriceProvider(source_store=evidence)
        adjustments = _published_adjustments(symbol, start, end, provider)
        if not adjustments:
            return None
        with Session(store.bind) as reader:
            prior, bars = _post_session_baselines(reader, store, symbol, frame, run_date, current)
        first = adjustments[0]
        _verify_pre_ex_close(run_date, date.fromisoformat(first["effective_date"]), first["previous_close"],
                             bars[-1]["close"], evidence)
        factor = prod(event["factor"] for event in adjustments)
        try:
            restored, prices = unscale_post_session_history(frame, run_date=run_date, bars=bars, factor=factor, prior=prior)
        except TechnicalRepairRejected as exc:
            if prior is not None or len(frame) <= 1 or str(exc) != "post_session_action_history_mismatch":
                raise
            history_start = frame.index[0].date() + timedelta(days=1)
            try:
                history = _published_adjustments(symbol, history_start, run_date, provider)
            except (SourceDependencyBusy, LostLease, TechnicalRepairRejected):
                raise
            except (KeyError, TypeError, ValueError) as invalid:
                raise TechnicalRepairRejected("post_session_action_history_unverified") from invalid
            if not history:
                raise
            restored, prices = unscale_post_session_history(frame, run_date=run_date, bars=bars, factor=factor,
                                                            history_events=history)
        if not evidence.seen:
            raise TechnicalRepairRejected("post_session_action_sources_missing")
        proof = {"kind": POST_SESSION_ACTION, "symbol": symbol, "run_date": str(run_date),
                 "checked_through": str(end), "factor": factor, "events": adjustments, **prices,
                 "sources": list(evidence.seen.values())}
    return restored, {"provider": current.source_provider, "history_provider": "yfinance_unadjusted_to_run_date",
                      "price_basis": "adjusted_price", "repair": proof | {"sha256": fingerprint(proof)}}


def recover(store, symbol, frame, *, run_date, start, current):
    with Session(store.bind) as reader:
        previous, prior, bars, receipt, anchor = _previous_history(reader, store, symbol, run_date, start, current)
    with _repair_evidence(store) as evidence:
        provider = RecoveringResearchPriceProvider(source_store=evidence)
        matched = dated_subscription_filing(symbol, run_date, provider.capture_rights_disclosures)
        if not matched:
            raise TechnicalRepairRejected("post_session_rights_unverified")
        terms, filing = matched
        calendar = OfficialTradingCalendarProvider(None, source_store=evidence).fetch(start_date=previous, end_date=run_date)
        events = _events(symbol, previous.replace(day=1), run_date, provider)
        changes = [e for e in events if e['effective_date'] > str(previous)]
        verified = verified_rights_extension(run_date=run_date, prior=prior, observed=frame, bars=bars,
            sessions=[str(d) for d in calendar.sessions], terms=terms, events=changes)
    proof = {'kind': 'verified_post_session_rights', 'previous_history': receipt,
             'previous_anchor': anchor, 'filing': filing, 'terms': terms, 'official_bars': bars,
             'observed_pair': [{k: float(row[k]) for k in PRICE_FIELDS} | {'date': str(i.date())}
                               for i, row in frame.iterrows() if i.date() in (previous, run_date)],
             'sources': list(evidence.seen.values())}
    return verified, {'provider': 'twse', 'history_provider': 'accepted_adjusted_history',
                      'price_basis': 'adjusted_price', 'repair': proof | {'sha256': fingerprint(proof)}}
