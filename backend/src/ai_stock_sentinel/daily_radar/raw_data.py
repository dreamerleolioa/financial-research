from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from types import SimpleNamespace
from datetime import date, datetime, timedelta, timezone
import logging
import math
import os
from typing import Any, Protocol

import yfinance as yf
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
from ai_stock_sentinel.data_sources.symbol_metadata import resolve_symbol_name
from ai_stock_sentinel.daily_radar.data_quality import (
    missing_daily_radar_candidate_technical_fields,
    missing_technical_scoring_fields,
    technical_data_dates_match_record_date,
)
from ai_stock_sentinel.daily_radar.margin_applicability import margin_is_not_applicable
from ai_stock_sentinel.daily_radar.signal_quote import archive_time, capture_quote, valid_raw_quote
from ai_stock_sentinel.daily_radar.market_bar_provider import MarketDailyBar
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET, get_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.official_adjusted_bars import (
    AdjustedDailyBar, CorporateActionsArchive, compute_official_adjusted_bars, load_official_corporate_actions_archives,
)
from ai_stock_sentinel.daily_radar.repository import get_final_raw_data_rows_for_symbols
from ai_stock_sentinel.daily_radar.technical_repair import (
    POST_SESSION_ACTION,
    TechnicalRepairRejected,
    verify_face_value_change,
    verified_repaired_frame,
)
from ai_stock_sentinel.db.models import StockRawData, TaiwanDailyBar
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol
from ai_stock_sentinel.technical.profile import build_technical_profile_payload


REQUIRED_TECHNICAL_ADJUSTMENT_MODE = "adjusted"
logger = logging.getLogger(__name__)


class BatchTechnicalFetcher(Protocol):
    def fetch(self, symbols: Sequence[str], *, run_date: date) -> Mapping[str, Mapping[str, Any]]:
        ...


class OfficialDailyBarLoader(Protocol):
    def __call__(self, symbols: Sequence[str], *, run_date: date) -> Mapping[str, TaiwanDailyBar]:
        ...


class YFinanceBatchTechnicalFetcher:
    def __init__(
        self,
        *,
        name_resolver: Callable[[str], str | None] = resolve_symbol_name,
        official_bar_loader: OfficialDailyBarLoader | None = None,
        source_store=None,
        face_value_reports: Callable | None = None,
    ) -> None:
        self._name_resolver = name_resolver
        self._official_bar_loader = official_bar_loader
        self.diagnostics: dict[str, dict[str, Any]] = {}
        self.source_store = source_store
        self._face_value_reports = face_value_reports

    def fetch(self, symbols: Sequence[str], *, run_date: date) -> Mapping[str, Mapping[str, Any]]:
        ordered_symbols = _ordered_unique_symbols(symbols)
        self.diagnostics = {
            symbol: {"requested_run_date": run_date.isoformat(), "attempts": []}
            for symbol in ordered_symbols
        }
        if not ordered_symbols:
            return {}

        start_date = run_date - timedelta(days=120)
        end_date = run_date + timedelta(days=1)
        history = yf.download(
            ordered_symbols,
            group_by="ticker",
            start=start_date,
            end=end_date,
            interval="1d",
            auto_adjust=True,
            threads=True,
            progress=False,
        )
        frames = {
            symbol: _trim_trailing_incomplete_ohlcv_rows(
                _frame_on_or_before_run_date(
                    _symbol_frame(history, symbol), run_date=run_date, start_date=start_date,
                )
            ) for symbol in ordered_symbols
        }
        for symbol, frame in frames.items():
            self.diagnostics[symbol]["attempts"].append({
                "stage": "initial_download", "actual_data_date": _last_index_date(frame),
            })
        stale_symbols = [symbol for symbol, frame in frames.items()
                         if _last_index_date(frame) != run_date.isoformat()]
        if stale_symbols:
            # 固定 end 的歷史查詢可能命中 yfinance 程序內快取；只補抓落後標的一次。
            # 省略 end 讓 SDK 發出截至目前的請求，計算前仍截到原 run_date。
            try:
                fresh_history = yf.download(
                    stale_symbols, group_by="ticker", start=start_date,
                    interval="1d", auto_adjust=True, threads=True, progress=False,
                )
                for symbol in stale_symbols:
                    frame = _trim_trailing_incomplete_ohlcv_rows(
                        _frame_on_or_before_run_date(
                            _symbol_frame(fresh_history, symbol), run_date=run_date, start_date=start_date,
                        )
                    )
                    if (_last_index_date(frame) or "") > (_last_index_date(frames[symbol]) or ""):
                        frames[symbol] = frame
                    self.diagnostics[symbol]["attempts"].append({
                        "stage": "fresh_retry", "actual_data_date": _last_index_date(frame),
                    })
            except Exception as exc:
                # 保留首次回應的日期證據，讓完整性檢查維持失敗，不偽造當日資料。
                for symbol in stale_symbols:
                    self._record_attempt(symbol, "fresh_retry", "yahoo_refresh_unavailable", exc)
        provenance_by_symbol = self._repair_stale_frames(frames, run_date=run_date, start_date=start_date)
        rejected = set()
        if self.source_store is not None and self._official_bar_loader is not None:
            from ai_stock_sentinel.daily_radar.price_acceptance import quotes_match
            from ai_stock_sentinel.daily_radar.technical_rights_extension import (
                recover, recover_post_session_corporate_action,
            )
            from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
            from ai_stock_sentinel.daily_radar.work_queue import LostLease
            current = [s for s in ordered_symbols if _is_supported_local_bar_symbol(s) and s not in provenance_by_symbol
                       and _last_index_date(frames[s]) == str(run_date)]
            bars = self._official_bar_loader(current, run_date=run_date) if current else {}
            for symbol in current:
                if (bar := bars.get(symbol)) is None:
                    continue
                raw = {k: float(getattr(bar, k)) for k in ("open", "high", "low", "close")}
                observed = {k: float(frames[symbol].iloc[-1][k.title()]) for k in raw}
                if quotes_match(observed, raw):
                    continue
                self._record_attempt(symbol, "official_signal_bar", "official_signal_bar_mismatch")
                self.diagnostics[symbol]["conflicting_ohlc"] = {"provider": observed, "official": raw}
                stage = "post_session_corporate_action"
                try:
                    result = recover_post_session_corporate_action(
                        self.source_store, symbol, frames[symbol], run_date=run_date, current=bar,
                    )
                    if result is None:
                        if not symbol.endswith(".TW"):
                            raise TechnicalRepairRejected("post_session_action_missing")
                        self._record_attempt(symbol, stage, "post_session_action_missing")
                        stage = "post_session_rights"
                        result = recover(self.source_store, symbol, frames[symbol],
                                         run_date=run_date, start=start_date, current=bar)
                    frames[symbol], provenance_by_symbol[symbol] = result
                except (SourceDependencyBusy, LostLease):
                    raise
                except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError) as exc:
                    reason = str(exc) if isinstance(exc, TechnicalRepairRejected) else (
                        "post_session_action_evidence_unavailable" if stage == "post_session_corporate_action"
                        else "rights_extension_evidence_unavailable")
                    self._record_attempt(symbol, stage, reason, exc)
                    rejected.add(symbol)
                else:
                    self._record_attempt(symbol, stage, "accepted")
        payloads: dict[str, Mapping[str, Any]] = {}
        for symbol in ordered_symbols:
            self.diagnostics[symbol].update({
                "actual_data_date": _last_index_date(frames[symbol]),
                "is_final": _last_index_date(frames[symbol]) == run_date.isoformat(),
            })
            if symbol in rejected:
                self.diagnostics[symbol]["is_final"] = False
                continue
            payload = _build_technical_payload(
                symbol,
                frames[symbol],
                run_date=run_date,
                name=self._safe_resolve_name(symbol),
            )
            if payload is not None:
                payload["refresh_diagnostics"] = self.diagnostics[symbol]
                if symbol in provenance_by_symbol:
                    payload["source_provenance"] = provenance_by_symbol[symbol]
                if self.source_store is not None:
                    frame = frames[symbol]
                    rows = [{"date": str(index.date()), **{
                        str(key): None if pd.isna(value) else value.item() if hasattr(value, "item") else value
                        for key, value in row.items()}} for index, row in frame.iterrows()]
                    _, proof = self.source_store.capture_sdk(operation="technical-adjusted-history",
                        params={"symbol": symbol, "run_date": str(run_date), "start_date": str(start_date),
                                "stage": "accepted_after_existing_integrity_checks", "price_basis": "adjusted_price"},
                        fetch=lambda: {"records": rows, "price_basis": "adjusted_price"}, reuse=False)
                    payload["source_provenance"] = dict(payload.get("source_provenance") or {}) | {
                        "accepted_adjusted_history": proof}
                provenance = payload.get("source_provenance") or {}
                history = provenance.get("accepted_adjusted_history")
                payload["signal_quote"] = capture_quote(
                    symbol=symbol, trade_date=payload["data_dates"]["ohlcv"], ohlcv=payload["ohlcv"],
                    provider=provenance.get("provider", "yfinance"), basis="adjusted_price",
                    captured_at=history["captured_at"] if history else datetime.now(timezone.utc).isoformat(),
                    history_receipt=history, adjustment=provenance.get("repair"),
                )
                payloads[symbol] = payload
        return payloads

    def _record_attempt(self, symbol: str, stage: str, reason: str, exc: Exception | None = None) -> None:
        detail = {"stage": stage, "reason": reason}
        if exc is not None:
            detail["error_type"] = type(exc).__name__
            if isinstance(exc, TechnicalRepairRejected) and exc.details:
                detail["evidence"] = exc.details
        self.diagnostics[symbol]["attempts"].append(detail)
        logger.info("Daily Radar technical recovery symbol=%s stage=%s reason=%s", symbol, stage, reason)

    def _repair_stale_frames(
        self, frames: dict[str, Any], *, run_date: date, start_date: date,
    ) -> dict[str, dict[str, Any]]:
        stale = [symbol for symbol, frame in frames.items()
                 if _is_supported_local_bar_symbol(symbol)
                 and _last_index_date(frame) != run_date.isoformat()]
        if not stale or self._official_bar_loader is None:
            return {}
        provenance: dict[str, dict[str, Any]] = {}
        try:
            official_by_symbol = self._official_bar_loader(stale, run_date=run_date)
        except Exception as exc:
            for symbol in stale:
                self._record_attempt(symbol, "official_bar", "official_bar_lookup_failed", exc)
            return provenance
        repair_symbols = [symbol for symbol in stale if symbol in official_by_symbol]
        for symbol in stale:
            if symbol not in official_by_symbol:
                self._record_attempt(symbol, "official_bar", "official_bar_unavailable")
        if not repair_symbols:
            return provenance

        # One independent raw batch supplies adjustment evidence and, when
        # needed later, historical validation. Never fetch it a second time.
        raw_frames: dict[str, Any] = {}
        try:
            history = yf.download(
                repair_symbols, group_by="ticker", start=start_date, interval="1d",
                auto_adjust=False, repair=False, keepna=True, actions=True,
                threads=True, progress=False,
            )
            for symbol in repair_symbols:
                raw = _frame_on_or_before_run_date(
                    _symbol_frame(history, symbol), run_date=run_date, start_date=start_date,
                )
                raw_frames[symbol] = raw
                try:
                    frame, source = verified_repaired_frame(
                        frames[symbol], raw, official_by_symbol[symbol], symbol=symbol,
                        run_date=run_date, adjustment_from_repaired_data=False,
                    )
                except TechnicalRepairRejected as exc:
                    self._record_attempt(symbol, "raw_adjustment", str(exc), exc)
                    continue
                frames[symbol], provenance[symbol] = frame, source
                self._record_attempt(symbol, "raw_adjustment", "accepted")
        except Exception as exc:
            for symbol in repair_symbols:
                if symbol not in provenance:
                    self._record_attempt(symbol, "raw_adjustment", "yahoo_raw_adjustment_unavailable", exc)

        pending = [symbol for symbol in repair_symbols if symbol not in provenance]
        if not pending:
            return provenance
        try:
            history = yf.download(
                pending, group_by="ticker", start=start_date, interval="1d",
                auto_adjust=False, repair=True, keepna=True, actions=True,
                threads=True, progress=False,
            )
        except Exception as exc:
            for symbol in pending:
                self._record_attempt(symbol, "repaired_adjustment", "yahoo_repair_unavailable", exc)
            return provenance
        face_value_reports = self._face_value_reports or RecoveringResearchPriceProvider(
            total_timeout=12, max_requests=8, source_store=self.source_store,
        ).capture_twse_report
        for symbol in pending:
            try:
                repaired = _frame_on_or_before_run_date(
                    _symbol_frame(history, symbol), run_date=run_date, start_date=start_date,
                )
                try:
                    frame, source = verified_repaired_frame(
                        frames[symbol], repaired, official_by_symbol[symbol],
                        symbol=symbol, run_date=run_date,
                    )
                except TechnicalRepairRejected as exc:
                    raw_history_can_help = str(exc) == "repair_history_values_missing" or (
                        str(exc) == "adjusted_history_changed" and symbol.endswith(".TW")
                    )
                    if not raw_history_can_help or symbol not in raw_frames:
                        raise
                    frame, source = self._verify_with_raw_history(
                        frames[symbol], repaired, official_by_symbol[symbol], raw_frames[symbol],
                        symbol=symbol, run_date=run_date, capture=face_value_reports,
                    )
            except TechnicalRepairRejected as exc:
                self._record_attempt(symbol, "repaired_adjustment", str(exc), exc)
                continue
            except Exception as exc:
                self._record_attempt(symbol, "repaired_adjustment", "yahoo_repair_validation_unavailable", exc)
                continue
            frames[symbol], provenance[symbol] = frame, source
            self._record_attempt(symbol, "repaired_adjustment", "accepted")
        return provenance

    def _verify_with_raw_history(self, original, repaired, official, raw, *, symbol, run_date, capture):
        try:
            return verified_repaired_frame(
                original, repaired, official, symbol=symbol, run_date=run_date, unrepaired_history=raw,
            )
        except TechnicalRepairRejected as exc:
            conflict = exc.details.get("conflict", {})
            if not symbol.endswith(".TW") or conflict.get("source") != "repaired_raw":
                raise
            self._record_attempt(symbol, "repaired_history", str(exc), exc)
            try:
                change = verify_face_value_change(
                    symbol, start_date=original.index[0].date(),
                    conflict_date=date.fromisoformat(conflict["date"]),
                    end_date=original.index[-1].date(), capture=capture,
                )
            except TechnicalRepairRejected:
                raise
            except Exception as error:
                raise TechnicalRepairRejected("face_value_evidence_unavailable") from error
        return verified_repaired_frame(
            original, repaired, official, symbol=symbol, run_date=run_date, unrepaired_history=raw,
            face_value_change=change,
        )

    def _safe_resolve_name(self, symbol: str) -> str | None:
        try:
            return self._name_resolver(symbol)
        except Exception:
            return None


@dataclass(frozen=True)
class _LocalHistory:
    unadjusted: dict[str, list[TaiwanDailyBar]]
    archives: dict[str, CorporateActionsArchive]
    adjusted: dict[str, list[TaiwanDailyBar]]


class LocalFirstBatchTechnicalFetcher:
    """Prefer verified official adjustments, then adjusted snapshots, then Yahoo."""

    _MODES = {"yfinance_only", "official_first", "official_only"}

    def __init__(
        self,
        session: Session,
        *,
        fallback_fetcher: BatchTechnicalFetcher | None = None,
        provider_mode: str | None = None,
        min_trading_bars: int = 60,
        name_resolver: Callable[[str], str | None] = resolve_symbol_name,
        source_store=None,
    ) -> None:
        self._session = session
        from ai_stock_sentinel.daily_radar.source_snapshots import store_for_session
        self._fallback_fetcher = fallback_fetcher or YFinanceBatchTechnicalFetcher(
            name_resolver=name_resolver, official_bar_loader=self._load_official_bars,
            source_store=source_store if source_store is not None else store_for_session(session),
        )
        self._provider_mode = provider_mode or os.getenv(
            "DAILY_RADAR_TW_OHLCV_PROVIDER_MODE",
            "yfinance_only",
        )
        if self._provider_mode not in self._MODES:
            raise ValueError("invalid DAILY_RADAR_TW_OHLCV_PROVIDER_MODE")
        self._min_trading_bars = max(1, min_trading_bars)
        self._name_resolver = name_resolver
        self._snapshot_date: date | None = None
        self._snapshot_symbols: set[str] = set()
        self._official_snapshot: dict[str, TaiwanDailyBar] = {}
        self._history: _LocalHistory | None = None
        self._diagnostics: dict[str, dict[str, Any]] = {}

    def _read_history(self, symbols, run_date, official_bars=()) -> _LocalHistory:
        local = self._provider_mode != "yfinance_only"
        start = run_date - timedelta(days=120) if local else run_date

        def group(mode):
            grouped: dict[str, list[TaiwanDailyBar]] = {}
            for row in get_taiwan_daily_bars(self._session, symbols=symbols, start_date=start,
                                             end_date=run_date, adjustment_mode=mode):
                # Copy only column values, never retain session-bound instances across rollback.
                bar = TaiwanDailyBar(**{c.key: getattr(row, c.key) for c in TaiwanDailyBar.__table__.columns})
                grouped.setdefault(bar.symbol, []).append(bar)
            return grouped

        raw = group("unadjusted")
        requested = set(symbols)
        now = datetime.now(timezone.utc)
        for bar in official_bars:
            if bar.symbol not in requested or bar.trade_date != run_date or not bar.is_final:
                continue
            history = raw.setdefault(bar.symbol, [])
            if history and history[-1].trade_date == run_date:
                history.pop()
            history.append(TaiwanDailyBar(**asdict(bar), dataset=DEFAULT_MARKET_BAR_DATASET,
                                          adjustment_mode="unadjusted", fetched_at=now))
        if not local:
            return _LocalHistory(raw, {}, {})
        return _LocalHistory(raw, load_official_corporate_actions_archives(self._session),
                             group(REQUIRED_TECHNICAL_ADJUSTMENT_MODE))

    def prepare_fetch(self, symbols: Sequence[str], *, run_date: date,
                      official_bars: Sequence[MarketDailyBar] = ()) -> None:
        """Materialize archive inputs before the caller releases its read transaction."""
        self._history = self._read_history(symbols, run_date, official_bars)
        self._official_snapshot = {s: rows[-1] for s, rows in self._history.unadjusted.items()
                                   if rows[-1].trade_date == run_date}
        self._snapshot_date = run_date
        self._snapshot_symbols = set(symbols)

    @property
    def diagnostics(self) -> Mapping[str, Any]:
        if self._provider_mode == "yfinance_only":
            return getattr(self._fallback_fetcher, "diagnostics", {})
        return self._diagnostics

    def _load_official_bars(self, symbols: Sequence[str], *, run_date: date) -> Mapping[str, TaiwanDailyBar]:
        if self._snapshot_date is not None:
            self._require_snapshot(symbols, run_date)
            return {symbol: self._official_snapshot[symbol] for symbol in symbols if symbol in self._official_snapshot}
        return {row.symbol: row for row in get_taiwan_daily_bars(
            self._session, symbols=symbols, start_date=run_date, end_date=run_date,
        )}

    def fetch(self, symbols: Sequence[str], *, run_date: date) -> Mapping[str, Mapping[str, Any]]:
        ordered_symbols = _ordered_unique_symbols(symbols)
        if not ordered_symbols:
            return {}
        if self._snapshot_date is not None:
            self._require_snapshot(ordered_symbols, run_date)
        if self._provider_mode == "yfinance_only":
            return self._fallback_fetcher.fetch(ordered_symbols, run_date=run_date)

        supported = [s for s in ordered_symbols if is_supported_taiwan_symbol(s)]
        history = self._history or (self._read_history(supported, run_date) if supported else None)
        self._diagnostics = {}
        payloads: dict[str, Mapping[str, Any]] = {}
        for symbol in supported:
            raw = history.unadjusted.get(symbol, [])
            archive = history.archives.get(symbol.split(".")[1])
            rows, info = compute_official_adjusted_bars(symbol, raw, archive)
            diagnostic = self._diagnostics[symbol] = {}
            if rows is None:
                diagnostic["official_adjustment"] = info
            elif len(rows) < self._min_trading_bars or rows[-1].trade_date != run_date:
                diagnostic["official_adjustment"] = "incomplete_bar_history"
            else:
                payload = self._local_payload(symbol, rows, run_date, basis="adjusted_price")
                if payload is not None:
                    payload["source_provenance"] = {
                        "provider": "taiwan_daily_bars", "adjustment_provider": "official_corporate_actions",
                        "events_applied": info["events_applied"],
                        "archive_coverage": {"start_date": info["archive_start_date"],
                                             "end_date": info["archive_end_date"]},
                    }
                    diagnostic["official_adjustment"] = "accepted"
                    payloads[symbol] = payload
                    continue
                diagnostic["official_adjustment"] = "incomplete_technical_payload"

            legacy = history.adjusted.get(symbol, [])
            if (len(legacy) >= self._min_trading_bars and legacy[-1].trade_date == run_date
                    and all(row.adjustment_mode == REQUIRED_TECHNICAL_ADJUSTMENT_MODE for row in legacy)):
                payload = self._local_payload(symbol, legacy, run_date, basis=legacy[-1].adjustment_mode)
                if payload is not None:
                    payloads[symbol] = payload

        if self._provider_mode == "official_first":
            fallback_symbols = [symbol for symbol in ordered_symbols if symbol not in payloads]
            if fallback_symbols:
                payloads.update(self._fallback_fetcher.fetch(fallback_symbols, run_date=run_date))
                fallback_diagnostics = getattr(self._fallback_fetcher, "diagnostics", {})
                for symbol in fallback_symbols:
                    self._diagnostics.setdefault(symbol, {}).update(fallback_diagnostics.get(symbol, {}))
        return payloads

    def _local_payload(self, symbol, rows, run_date, *, basis):
        source = rows[-1]
        payload = _build_local_technical_payload(
            symbol, rows, run_date=run_date, name=source.name or self._safe_resolve_name(symbol),
        )
        if payload is not None:
            payload["signal_quote"] = capture_quote(
                symbol=symbol, trade_date=source.trade_date, ohlcv=payload["ohlcv"],
                provider=source.source_provider, basis=basis, captured_at=archive_time(source.fetched_at),
            )
        return payload

    def _require_snapshot(self, symbols: Sequence[str], run_date: date) -> None:
        if run_date != self._snapshot_date or not set(symbols).issubset(self._snapshot_symbols):
            raise ValueError("technical_fetch_snapshot_mismatch")

    def _safe_resolve_name(self, symbol: str) -> str | None:
        try:
            return self._name_resolver(symbol)
        except Exception:
            return None


@dataclass(frozen=True)
class RawPayloadCollection:
    run_date: date
    symbols: tuple[str, ...]
    technical_fetcher: BatchTechnicalFetcher

    def fetch(self) -> Mapping[str, Mapping[str, Any]]:
        return self.technical_fetcher.fetch(list(self.symbols), run_date=self.run_date) if self.symbols else {}


def prepare_daily_radar_raw_payloads(
    session: Session, run_date: date, symbols: Iterable[str], *,
    technical_fetcher: BatchTechnicalFetcher,
    official_bars: Sequence[MarketDailyBar] = (),
) -> RawPayloadCollection:
    """Freeze archive inputs; the caller owns release of its read transaction."""
    ordered = _ordered_unique_symbols(symbols)
    existing = get_final_raw_data_rows_for_symbols(session, run_date=run_date, symbols=ordered)
    reusable = reusable_final_raw_symbols(session, existing, run_date=run_date)
    missing = [symbol for symbol in ordered if symbol not in reusable]
    if missing and isinstance(technical_fetcher, LocalFirstBatchTechnicalFetcher):
        technical_fetcher.prepare_fetch(missing, run_date=run_date, official_bars=official_bars)
    return RawPayloadCollection(run_date, tuple(missing), technical_fetcher)


def fetch_daily_radar_raw_payloads(
    session: Session, run_date: date, symbols: Iterable[str], *,
    technical_fetcher: BatchTechnicalFetcher,
    official_bars: Sequence[MarketDailyBar] = (),
) -> Mapping[str, Mapping[str, Any]]:
    """Compatibility collector; never commit or roll back the caller's work.

    Network owners should prepare, release their read transaction, then fetch.
    """
    return prepare_daily_radar_raw_payloads(session, run_date, symbols,
        technical_fetcher=technical_fetcher, official_bars=official_bars).fetch()


def ensure_daily_radar_raw_rows(
    session: Session,
    run_date: date,
    symbols: Iterable[str],
    *,
    technical_fetcher: BatchTechnicalFetcher | None = None,
    institutional_payloads_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    margin_contexts_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    fetched_payloads: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[StockRawData]:
    ordered_symbols = _ordered_unique_symbols(symbols)
    if not ordered_symbols:
        return []

    institutional_payloads = institutional_payloads_by_symbol or {}
    existing_final = get_final_raw_data_rows_for_symbols(session, run_date=run_date, symbols=ordered_symbols)
    reusable_final_symbols = reusable_final_raw_symbols(session, existing_final, run_date=run_date)
    missing_symbols = [symbol for symbol in ordered_symbols if symbol not in reusable_final_symbols]
    if missing_symbols:
        if fetched_payloads is None:
            fetcher = technical_fetcher or YFinanceBatchTechnicalFetcher()
            fetched_payloads = fetcher.fetch(missing_symbols, run_date=run_date)
        for symbol, technical in fetched_payloads.items():
            repair = (technical.get("source_provenance") or {}).get("repair") or {}
            if repair.get("kind") == "verified_post_session_rights":
                from ai_stock_sentinel.daily_radar.technical_rights_extension import verify_at_persistence
                verify_at_persistence(session, symbol, run_date, repair)

        _store_missing_rows(
            session,
            run_date=run_date,
            symbols=missing_symbols,
            fetched_payloads=fetched_payloads,
            institutional_payloads_by_symbol=institutional_payloads,
        )
        # Production sessions disable autoflush, so projection queries below
        # cannot see newly added rows until they are explicitly flushed.
        session.flush()
    _apply_institutional_payloads(
        session,
        run_date=run_date,
        symbols=ordered_symbols,
        institutional_payloads_by_symbol=institutional_payloads,
    )
    if margin_contexts_by_symbol is not None:
        _apply_margin_contexts(
            session,
            run_date=run_date,
            symbols=ordered_symbols,
            margin_contexts_by_symbol=margin_contexts_by_symbol,
        )
    if missing_symbols or institutional_payloads or margin_contexts_by_symbol is not None:
        session.flush()

    final_rows = get_final_raw_data_rows_for_symbols(session, run_date=run_date, symbols=ordered_symbols)
    # A rejected replacement can leave a structurally complete but conflicting old row.
    if missing_symbols:
        refreshed = [row for row in final_rows if row.symbol not in reusable_final_symbols]
        reusable_final_symbols.update(reusable_final_raw_symbols(session, refreshed, run_date=run_date))
    return [row for row in final_rows if row.symbol in reusable_final_symbols]


def reusable_final_raw_symbols(session, existing, *, run_date):
    from ai_stock_sentinel.daily_radar.price_acceptance import verify_signal_bars
    from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled

    rows = current_daily_radar_raw_rows(existing, run_date=run_date)
    if not snapshots_enabled():
        return {row.symbol for row in rows}
    _, rejected = verify_signal_bars(session,
        [row for row in rows if _is_supported_local_bar_symbol(row.symbol)], run_date=run_date)
    return {row.symbol for row in rows if rejected.get(row.symbol) != "official_signal_bar_mismatch"}


def reusable_daily_radar_raw_rows(rows: Iterable[StockRawData]) -> list[StockRawData]:
    return [
        row
        for row in rows
        if valid_raw_quote(_mapping(row.technical), row.symbol, row.record_date)
        and not missing_daily_radar_candidate_technical_fields(
            _mapping(row.technical),
            record_date=row.record_date,
        )
    ]


def current_daily_radar_raw_rows(
    rows: Iterable[StockRawData],
    *,
    run_date: date,
) -> list[StockRawData]:
    return [
        row
        for row in reusable_daily_radar_raw_rows(rows)
        if technical_data_dates_match_record_date(
            _mapping(row.technical),
            record_date=run_date,
        )
    ]


def insufficient_history_daily_radar_raw_rows(
    rows: Iterable[StockRawData], *, run_date: date,
) -> list[StockRawData]:
    """Current bars with proven short history may reach prefilter, never scoring."""
    result = []
    for row in rows:
        technical = _mapping(row.technical)
        quality = _mapping(_mapping(technical.get("technical_profile")).get("data_quality"))
        count = quality.get("lookback_days_available")
        history = technical.get("price_history")
        if (row.record_date != run_date
                or not valid_raw_quote(technical, row.symbol, run_date)
                or not technical_data_dates_match_record_date(technical, record_date=run_date)
                or type(count) is not int or not 0 < count < 60
                or not isinstance(history, list) or len(history) != count
                or quality.get("ohlcv_aligned") is not True
                or quality.get("volume_aligned") is not True
                or quality.get("data_date") != run_date.isoformat()
                or quality.get("is_final") is not True
                or _mapping(technical.get("indicators")).get("missing_trading_days_60") != 60 - count):
            continue
        missing = missing_daily_radar_candidate_technical_fields(technical, record_date=run_date)
        indicators = _mapping(technical.get("indicators"))
        expected_missing_indicators = {
            "ma5", "ma20", "ma60", "rsi14", "bias20", "macd_histogram", "macd_hist_pct",
            "kd_k", "kd_d", "atr14", "volume_ratio", "support_level", "resistance_level",
        }
        if (any(field.startswith("ohlcv.") for field in missing_technical_scoring_fields(technical))
                or quality.get("price_level_missing_reason") not in (None, "insufficient_completed_bars")
                or not any(field in missing for field in ("indicators.ma60", "indicators.ma20"))
                or any(field != "technical_profile.data_quality.price_level_missing_reason"
                       and (not field.startswith("indicators.")
                            or field.removeprefix("indicators.") not in expected_missing_indicators
                            or indicators.get(field.removeprefix("indicators.")) is not None)
                       for field in missing)):
            continue
        history_dates = [str(bar["date"]) for bar in history]
        closes = [_to_float(bar["close"]) for bar in history]
        if (any(close is None or close <= 0 for close in closes)
                or history_dates != sorted(set(history_dates))
                or history_dates[-1] != run_date.isoformat()
                or closes[-1] != _to_float(_mapping(technical.get("ohlcv")).get("close"))):
            continue
        result.append(row)
    return result


def _apply_institutional_payloads(
    session: Session,
    *,
    run_date: date,
    symbols: Sequence[str],
    institutional_payloads_by_symbol: Mapping[str, Mapping[str, Any]],
) -> None:
    payload_symbols = [symbol for symbol in symbols if symbol in institutional_payloads_by_symbol]
    if not payload_symbols:
        return

    rows = session.scalars(
        select(StockRawData).where(
            StockRawData.record_date == run_date,
            StockRawData.symbol.in_(payload_symbols),
        )
    ).all()
    for row in rows:
        payload = dict(institutional_payloads_by_symbol[row.symbol])
        previous = _mapping(row.institutional)
        coverage = _mapping(previous.get("history_coverage"))
        history = _mapping(previous.get("institutional_daily_flow"))
        history_rows = history.get("rows")
        try:
            valid_history = isinstance(history_rows, list) and bool(history_rows) and all(
                isinstance(item, Mapping) and date.fromisoformat(item["source_date"]) <= run_date
                for item in history_rows)
        except (KeyError, ValueError, TypeError):
            valid_history = False
        if (coverage.get("as_of_date") == run_date.isoformat() and valid_history
                and not any(field in payload for field in ("institutional_daily_flow", "history_coverage"))):
            for field in ("institutional_daily_flow", "history_coverage"):
                if field not in payload and field in previous:
                    payload[field] = previous[field]
        row.institutional = payload


def _apply_margin_contexts(
    session: Session,
    *,
    run_date: date,
    symbols: Sequence[str],
    margin_contexts_by_symbol: Mapping[str, Mapping[str, Any]],
) -> None:
    context_symbols = [
        symbol
        for symbol in symbols
        if _is_fresh_full_margin_context(margin_contexts_by_symbol.get(symbol))
        and str(_mapping(margin_contexts_by_symbol.get(symbol)).get("as_of_date")) == run_date.isoformat()
    ]
    if not context_symbols:
        return

    rows = session.scalars(
        select(StockRawData).where(
            StockRawData.record_date == run_date,
            StockRawData.symbol.in_(context_symbols),
        )
    ).all()
    for row in rows:
        context = _mapping(margin_contexts_by_symbol.get(row.symbol))
        payload = _mapping(context.get("payload"))
        if payload.get("applicability") == "not_applicable" and (
            str(context.get("as_of_date")) != run_date.isoformat()
            or not margin_is_not_applicable(payload, run_date=run_date, symbol=row.symbol)
        ):
            continue
        fundamental = dict(_mapping(row.fundamental))
        data_dates = dict(_mapping(fundamental.get("data_dates")))
        fundamental["margin"] = _project_margin_context(context, technical=_mapping(row.technical))
        as_of_date = context.get("as_of_date")
        if as_of_date is None:
            data_dates.pop("margin", None)
        else:
            data_dates["margin"] = str(as_of_date)
        fundamental["data_dates"] = data_dates
        row.fundamental = fundamental


def _is_fresh_full_margin_context(value: Any) -> bool:
    context = _mapping(value)
    return context.get("context_type") == "full_margin" and context.get("freshness") == "fresh"


def _project_margin_context(
    context: Mapping[str, Any],
    *,
    technical: Mapping[str, Any],
) -> dict[str, Any]:
    if context.get("context_type") != "full_margin" or context.get("freshness") != "fresh":
        return {}

    payload = _mapping(context.get("payload"))
    if margin_is_not_applicable(payload):
        return {
            "applicability": "not_applicable",
            "eligibility": dict(payload["eligibility"]),
            "risk_flags": [],
        }
    margin_balance = _to_float(payload.get("latest_margin_balance"))
    volume = _to_float(_mapping(technical.get("ohlcv")).get("volume"))
    margin_to_volume = (
        margin_balance * 1_000 / volume
        if margin_balance is not None and volume is not None and volume > 0
        else None
    )
    projected = {
        "margin_balance": margin_balance,
        "short_balance": _to_float(payload.get("latest_short_balance")),
        "margin_delta": _to_float(payload.get("margin_balance_delta")),
        "margin_delta_pct": _to_float(payload.get("margin_balance_delta_pct")),
        "margin_delta_pct_unavailable_reason": payload.get(
            "margin_balance_delta_pct_unavailable_reason"
        ),
        "short_delta": _to_float(payload.get("short_balance_delta")),
        "short_delta_pct": _to_float(payload.get("short_balance_delta_pct")),
        "margin_to_volume": margin_to_volume,
        "risk_flags": [],
    }
    return {key: value for key, value in projected.items() if value is not None}


def _store_missing_rows(
    session: Session,
    *,
    run_date: date,
    symbols: Sequence[str],
    fetched_payloads: Mapping[str, Mapping[str, Any]],
    institutional_payloads_by_symbol: Mapping[str, Mapping[str, Any]],
) -> None:
    from ai_stock_sentinel.daily_radar.price_acceptance import verify_signal_bars
    from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled

    stored_rows = session.scalars(
        select(StockRawData).where(
            StockRawData.record_date == run_date,
            StockRawData.symbol.in_(symbols),
        ).order_by(StockRawData.symbol).with_for_update().execution_options(populate_existing=True)
    ).all()
    stored_by_symbol = {row.symbol: row for row in stored_rows}
    anchored = {row.symbol for row in stored_rows if row.raw_data_is_final
                and ((row.technical or {}).get("source_provenance") or {}).get("official_signal_anchor")}
    require_anchor = anchored.copy()
    for symbol, payload in fetched_payloads.items():
        source = payload.get("source_provenance") or {}
        if source.get("official_signal_anchor") or (source.get("repair") or {}).get("kind") == POST_SESSION_ACTION:
            require_anchor.add(symbol)
    check_all = snapshots_enabled()
    candidates = [SimpleNamespace(symbol=symbol, technical=fetched_payloads[symbol]) for symbol in symbols
                  if symbol in fetched_payloads and _is_supported_local_bar_symbol(symbol)
                  and (check_all or symbol in require_anchor)]
    verified, rejected = verify_signal_bars(session, candidates, run_date=run_date)

    for symbol in symbols:
        payload = fetched_payloads.get(symbol)
        row = stored_by_symbol.get(symbol)
        if symbol in require_anchor and symbol not in verified:
            continue
        if rejected.get(symbol) == "official_signal_bar_mismatch":
            payload = None
        if payload is None:
            if row is not None and not technical_data_dates_match_record_date(
                _mapping(row.technical), record_date=run_date,
            ):
                row.raw_data_is_final = False
            continue
        technical = _normalize_technical_payload(symbol, payload)
        is_final = (technical_data_dates_match_record_date(technical, record_date=run_date)
                    and valid_raw_quote(technical, symbol, run_date))
        if symbol in require_anchor and not is_final:
            continue
        if is_final and symbol in verified:
            technical["source_provenance"] = (technical.get("source_provenance") or {}) | {
                "official_signal_anchor": verified[symbol]}
        if row is None:
            row = StockRawData(symbol=symbol, record_date=run_date)
            row.institutional = dict(institutional_payloads_by_symbol.get(symbol) or {})
            row.fundamental = {"margin": {}, "data_dates": {"margin": run_date.isoformat()}}
            session.add(row)
        row.technical = technical
        row.raw_data_is_final = is_final


def _normalize_technical_payload(symbol: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    technical = dict(payload)
    if "ohlcv" not in technical:
        technical["ohlcv"] = {}
    if "indicators" not in technical:
        technical["indicators"] = {}
    if "technical_profile" not in technical:
        technical["technical_profile"] = {}
    technical["name"] = str(technical.get("name") or symbol)
    technical["ohlcv"] = dict(_mapping(technical.get("ohlcv")))
    technical["indicators"] = dict(_mapping(technical.get("indicators")))
    technical["technical_profile"] = dict(_mapping(technical.get("technical_profile")))
    technical["data_dates"] = {
        key: str(value)
        for key, value in _mapping(technical.get("data_dates")).items()
    }
    return technical


def _build_technical_payload(
    symbol: str, frame: Any, *, run_date: date, name: str | None = None, require_volume: bool = True,
) -> dict[str, Any] | None:
    if not _has_required_ohlcv_data(frame, require_volume=require_volume):
        return None

    closes = _series_numbers(frame, "Close")
    opens = _series_numbers(frame, "Open")
    highs = _series_numbers(frame, "High")
    lows = _series_numbers(frame, "Low")
    volumes = _series_numbers(frame, "Volume")
    close = _last(closes)
    previous_close = closes[-2] if len(closes) >= 2 else close
    open_price = _last(opens)
    high = _last(highs)
    low = _last(lows)
    # Price-only index series (TPEX inx) have no reported volume.
    volume = int(_last(volumes)) if volumes else None
    avg_volume_20 = _mean(volumes[-20:]) if volumes else None
    data_date = _last_index_date(frame) or run_date.isoformat()
    profile_payload = build_technical_profile_payload(
        closes=closes,
        highs=highs,
        lows=lows,
        volumes=volumes,
        close_dates=_series_dates(frame, "Close"),
        high_dates=_series_dates(frame, "High"),
        low_dates=_series_dates(frame, "Low"),
        current_price=close,
        data_date=data_date,
        is_final=True,
    )
    if profile_payload is None:
        return None
    technical_indicators = dict(_mapping(profile_payload.get("technical_indicators")))
    technical_profile = dict(_mapping(profile_payload.get("technical_profile")))

    return {
        "name": name or symbol,
        "price_history": _price_history(frame),
        "ohlcv": {
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "previous_close": previous_close,
            "volume": volume,
            "avg_volume_20": avg_volume_20,
        },
        "indicators": _daily_radar_indicators_from_profile(
            technical_indicators,
            technical_profile=technical_profile,
            lookback_days=len(closes),
        ),
        "technical_profile": technical_profile,
        "data_dates": {
            "ohlcv": data_date,
            "technical_indicators": data_date,
            "technical_profile": data_date,
        },
    }


def _build_local_technical_payload(
    symbol: str,
    rows: Sequence[TaiwanDailyBar | AdjustedDailyBar],
    *,
    run_date: date,
    name: str | None,
) -> dict[str, Any] | None:
    if not rows:
        return None
    closes = [float(row.close) for row in rows]
    opens = [float(row.open) for row in rows]
    highs = [float(row.high) for row in rows]
    lows = [float(row.low) for row in rows]
    volumes = [float(row.volume) for row in rows]
    data_date = rows[-1].trade_date.isoformat()
    close = closes[-1]
    bar_dates = [row.trade_date.isoformat() for row in rows]
    profile_payload = build_technical_profile_payload(
        closes=closes,
        highs=highs,
        lows=lows,
        volumes=volumes,
        close_dates=bar_dates,
        high_dates=bar_dates,
        low_dates=bar_dates,
        current_price=close,
        data_date=data_date,
        is_final=True,
    )
    if profile_payload is None:
        return None
    technical_indicators = dict(_mapping(profile_payload.get("technical_indicators")))
    technical_profile = dict(_mapping(profile_payload.get("technical_profile")))
    return {
        "name": name or symbol,
        "price_history": [
            {"date": row.trade_date.isoformat(), "close": float(row.close)}
            for row in rows[-80:]
        ],
        "ohlcv": {
            "open": opens[-1],
            "high": highs[-1],
            "low": lows[-1],
            "close": close,
            "previous_close": closes[-2] if len(closes) >= 2 else close,
            "volume": int(rows[-1].volume),
            "avg_volume_20": _mean(volumes[-20:]),
        },
        "indicators": _daily_radar_indicators_from_profile(
            technical_indicators,
            technical_profile=technical_profile,
            lookback_days=len(closes),
        ),
        "technical_profile": technical_profile,
        "data_dates": {
            "ohlcv": data_date,
            "technical_indicators": data_date,
            "technical_profile": data_date,
        },
        "source_provider": "taiwan_daily_bars",
    }


def _daily_radar_indicators_from_profile(
    technical_indicators: Mapping[str, Any],
    *,
    technical_profile: Mapping[str, Any],
    lookback_days: int,
) -> dict[str, Any]:
    has_ohlc_price_levels = _has_ohlc_price_levels(technical_profile)
    support = technical_indicators.get("prior_low_20d") if has_ohlc_price_levels else None
    resistance = technical_indicators.get("prior_high_20d") if has_ohlc_price_levels else None
    return {
        "ma5": technical_indicators.get("ma5"),
        "ma20": technical_indicators.get("ma20"),
        "ma60": technical_indicators.get("ma60"),
        "rsi14": technical_indicators.get("rsi14"),
        "bias20": technical_indicators.get("bias20"),
        "volume_ratio": technical_indicators.get("volume_ratio"),
        "missing_trading_days_60": max(0, 60 - lookback_days),
        "mfi14": technical_indicators.get("mfi"),
        "macd": technical_indicators.get("macd_line"),
        "macd_signal": technical_indicators.get("macd_signal"),
        "macd_histogram": technical_indicators.get("macd_hist"),
        "macd_hist_pct": technical_indicators.get("macd_hist_pct"),
        "kd_k": technical_indicators.get("kd_k"),
        "kd_d": technical_indicators.get("kd_d"),
        "atr14": technical_indicators.get("atr"),
        "atr_pct_percentile_60d": technical_indicators.get("atr_pct_percentile_60d"),
        "bollinger_bandwidth_percentile_60d": technical_indicators.get("bollinger_bandwidth_percentile_60d"),
        "support": support,
        "resistance": resistance,
        "support_level": support,
        "resistance_level": resistance,
        "obv": technical_indicators.get("obv"),
        "obv_trend": technical_indicators.get("obv_trend_20d"),
    }


def _has_ohlc_price_levels(technical_profile: Mapping[str, Any]) -> bool:
    data_quality = _mapping(technical_profile.get("data_quality"))
    return (
        data_quality.get("ohlcv_aligned") is True
        and data_quality.get("price_level_basis") == "ohlc_high_low"
    )


def _symbol_frame(history: Any, symbol: str) -> Any:
    columns = getattr(history, "columns", None)
    if columns is None:
        return history
    nlevels = getattr(columns, "nlevels", 1)
    if nlevels < 2:
        return history
    level_zero = set(str(value) for value in columns.get_level_values(0))
    if symbol in level_zero:
        return history[symbol]
    level_one = set(str(value) for value in columns.get_level_values(1))
    if symbol in level_one:
        return history.xs(symbol, axis=1, level=1)
    if hasattr(history, "iloc"):
        return history.iloc[0:0]
    return history


def _frame_on_or_before_run_date(frame: Any, *, run_date: date, start_date: date | None = None) -> Any:
    index = getattr(frame, "index", None)
    if index is None or len(index) == 0:
        return frame
    mask = [(start_date is None or start_date <= _index_value_date(value))
            and _index_value_date(value) <= run_date for value in index]
    if hasattr(frame, "loc"):
        return frame.loc[mask]
    return frame


def _trim_trailing_incomplete_ohlcv_rows(frame: Any) -> Any:
    if getattr(frame, "empty", False) or not hasattr(frame, "iloc"):
        return frame
    columns = {
        field_name: _matching_column_name(frame, field_name)
        for field_name in ("Open", "High", "Low", "Close", "Volume")
    }
    if any(column_name is None for column_name in columns.values()):
        return frame.iloc[0:0]
    for position in range(len(frame) - 1, -1, -1):
        row = frame.iloc[position]
        values = {
            field_name: _to_float(row[column_name])
            for field_name, column_name in columns.items()
        }
        if all(
            value is not None
            and (value >= 0 if field_name == "Volume" else value > 0)
            for field_name, value in values.items()
        ):
            return frame.iloc[: position + 1]
    return frame.iloc[0:0]


def _has_required_ohlcv_data(frame: Any, *, require_volume: bool = True) -> bool:
    if getattr(frame, "empty", False):
        return False
    fields = ("Open", "High", "Low", "Close")
    if require_volume:
        fields += ("Volume",)
    return all(_series_numbers(frame, field_name) for field_name in fields)


def _series_numbers(frame: Any, field_name: str) -> list[float]:
    column_name = _matching_column_name(frame, field_name)
    if column_name is None:
        return []
    series = frame[column_name]
    if hasattr(series, "dropna"):
        series = series.dropna()
    values = series.tolist() if hasattr(series, "tolist") else list(series)
    return [_to_float(value) for value in values if _to_float(value) is not None]


def _series_dates(frame: Any, field_name: str) -> list[str]:
    column_name = _matching_column_name(frame, field_name)
    index = getattr(frame, "index", None)
    if column_name is None or index is None:
        return []
    series = frame[column_name]
    items = list(series.items()) if hasattr(series, "items") else list(zip(index, list(series)))
    return [
        _index_value_date(index_value).isoformat()
        for index_value, raw_value in items
        if _to_float(raw_value) is not None
    ]


def _matching_column_name(frame: Any, field_name: str) -> Any:
    columns = getattr(frame, "columns", [])
    for column in columns:
        if str(column).lower() == field_name.lower():
            return column
    return None


def _last_index_date(frame: Any) -> str | None:
    index = getattr(frame, "index", None)
    if index is None or len(index) == 0:
        return None
    value = index[-1]
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value)[:10] or None


def _price_history(frame: Any) -> list[dict[str, Any]]:
    column_name = _matching_column_name(frame, "Close")
    index = getattr(frame, "index", None)
    if column_name is None or index is None:
        return []
    series = frame[column_name]
    if hasattr(series, "items"):
        items = list(series.items())
    else:
        items = list(zip(index, list(series)))

    history: list[dict[str, Any]] = []
    for index_value, close_value in items[-80:]:
        close = _to_float(close_value)
        if close is None:
            continue
        history.append({"date": _index_value_date(index_value).isoformat(), "close": close})
    return history


def _index_value_date(value: Any) -> date:
    if hasattr(value, "date"):
        return value.date()
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return date.max


def _last(values: Sequence[float]) -> float:
    return float(values[-1]) if values else 0.0


def _mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


def _ordered_unique_symbols(symbols: Iterable[str]) -> list[str]:
    ordered_symbols: list[str] = []
    seen: set[str] = set()
    for symbol in symbols:
        normalized = str(symbol).strip()
        if not normalized or normalized in seen:
            continue
        ordered_symbols.append(normalized)
        seen.add(normalized)
    return ordered_symbols


def _is_supported_local_bar_symbol(symbol: str) -> bool:
    normalized = symbol.upper()
    if normalized.endswith(".TWO"):
        stock_id = normalized.removesuffix(".TWO")
    elif normalized.endswith(".TW"):
        stock_id = normalized.removesuffix(".TW")
    else:
        return False
    return len(stock_id) == 4 and stock_id.isdigit() and not stock_id.startswith("0")


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    return {}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


__all__ = [
    "BatchTechnicalFetcher",
    "LocalFirstBatchTechnicalFetcher",
    "YFinanceBatchTechnicalFetcher",
    "current_daily_radar_raw_rows",
    "ensure_daily_radar_raw_rows",
    "reusable_daily_radar_raw_rows",
]
