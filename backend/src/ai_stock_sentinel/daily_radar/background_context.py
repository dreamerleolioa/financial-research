from __future__ import annotations

import math
from copy import deepcopy
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Protocol

from sqlalchemy import func, inspect, select, tuple_
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.margin_applicability import margin_inapplicability_description, margin_is_not_applicable
from ai_stock_sentinel.daily_radar.twse_margin_roster import twse_exemption_is_current
from ai_stock_sentinel.daily_radar.repository import (
    BACKGROUND_CONTEXT_CONSUMER_DAILY_RADAR,
    BACKGROUND_CONTEXT_TYPES,
    _background_context_replay_key,
    get_shared_background_context_rows,
    get_latest_daily_radar_run,
)
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_symbol
from ai_stock_sentinel.db.models import SharedBackgroundContext, TaiwanDailyBar
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


BACKGROUND_CONTEXT_LABELS: dict[str, str] = {
    "weekly_major_holders": "大戶持股集中背景",
    "lending": "借券空方壓力背景",
    "full_margin": "完整融資融券背景",
}

BACKGROUND_CONTEXT_MISSING_LABELS: dict[str, str] = {
    "weekly_major_holders": "大戶持股背景資料未更新",
    "lending": "借券背景資料未更新",
    "full_margin": "完整融資融券背景資料未更新",
}

BACKGROUND_CONTEXT_ALL_CONSUMERS = (
    "daily_radar",
    "analyze",
)


@dataclass(frozen=True)
class BackgroundContextPayload:
    symbol: str
    context_type: str
    applicable_consumers: tuple[str, ...]
    source: Mapping[str, Any]
    as_of_date: date | None
    freshness: str
    payload: Mapping[str, Any]
    missing_reason: str | None
    replay_key: str


class BackgroundChipContextProvider(Protocol):
    def fetch(
        self,
        *,
        symbols: list[str],
        context_types: list[str],
        run_date: date,
        market: str,
    ) -> Iterable[BackgroundContextPayload]:
        """Return consumer-neutral background context payloads for selected symbols."""


class StubBackgroundChipContextProvider:
    """Foundation provider that records explicit missing context without external calls."""

    provider_name = "stub_background_chip_context_provider"

    def fetch(
        self,
        *,
        symbols: list[str],
        context_types: list[str],
        run_date: date,
        market: str,
    ) -> Iterable[BackgroundContextPayload]:
        for symbol in symbols:
            for context_type in context_types:
                yield BackgroundContextPayload(
                    symbol=symbol,
                    context_type=context_type,
                    applicable_consumers=(BACKGROUND_CONTEXT_CONSUMER_DAILY_RADAR,),
                    source={
                        "domain": "background_context",
                        "provider": self.provider_name,
                        "market": market,
                    },
                    as_of_date=None,
                    freshness="missing",
                    payload={},
                    missing_reason="provider_not_configured",
                    replay_key=f"background_context:{symbol}:{context_type}:missing",
                )


def same_day_background_context_is_reusable(row: Any, *, run_date: date) -> bool:
    return background_context_gap_reason(
        symbol=row.symbol, context_type=row.context_type, run_date=run_date,
        as_of_date=str(row.as_of_date), freshness=row.freshness, payload=_mapping(row.payload),
        missing_reason=row.missing_reason,
    ) is None


def background_context_gap_reason(*, symbol, context_type, run_date, as_of_date, freshness,
                                  payload, missing_reason=None) -> str | None:
    if as_of_date != run_date.isoformat() or freshness != "fresh":
        return missing_reason or "same_day_context_missing"
    if context_type != "full_margin":
        return None
    if payload.get("applicability") == "not_applicable":
        if not margin_is_not_applicable(payload, run_date=run_date, symbol=symbol):
            return "invalid_margin_eligibility"
        if symbol.endswith(".TW") and not twse_exemption_is_current(payload["eligibility"], run_date):
            return "twse_margin_eligibility_requires_recheck"
        return None
    if (_is_finite_number(payload.get("margin_balance_delta_pct"))
            or payload.get("margin_balance_delta_pct_unavailable_reason") == "baseline_zero"):
        return None
    return missing_reason or "margin_delta_missing"


@dataclass(frozen=True)
class PreparedBackgroundContextRefresh:
    run_date: date
    market: str
    context_types: list[str]
    selected_symbols: list[str]
    fetch_symbols_by_context_type: dict[str, list[str]]
    reused_pairs: set[tuple[str, str]]
    not_applicable_symbols: set[str]
    source_errors: list[dict[str, Any]]
    provider: BackgroundChipContextProvider
    require_same_day_fresh: bool


@dataclass(frozen=True)
class CollectedBackgroundContextRefresh:
    preparation: PreparedBackgroundContextRefresh
    payloads: tuple[BackgroundContextPayload, ...]
    errors: tuple[dict[str, Any], ...]


def prepare_background_context_refresh(
    session: Session,
    *,
    run_date: date,
    market: str,
    provider: BackgroundChipContextProvider | None = None,
    symbols: Iterable[str] | None = None,
    context_types: Iterable[str] | None = None,
    reuse_same_day_fresh: bool = False,
    require_same_day_fresh: bool = False,
) -> PreparedBackgroundContextRefresh:
    """Read and freeze selection/reuse metadata; transaction release belongs to the owner."""
    active_provider = provider or StubBackgroundChipContextProvider()
    active_context_types = _ordered_unique(context_types or BACKGROUND_CONTEXT_TYPES)
    source_errors: list[dict[str, Any]] = []
    selected_symbols_by_context_type = _selected_symbols_by_context_type(
        session,
        run_date=run_date,
        market=market,
        context_types=active_context_types,
        symbols=symbols,
        errors=source_errors,
    )
    selected_symbols = _ordered_unique(
        symbol
        for context_type in active_context_types
        for symbol in selected_symbols_by_context_type.get(context_type, [])
    )
    not_applicable_symbols: set[str] = set()
    reused_pairs: set[tuple[str, str]] = set()
    fetch_symbols_by_context_type = {
        context_type: list(selected_symbols_by_context_type.get(context_type, []))
        for context_type in active_context_types
    }
    if reuse_same_day_fresh:
        fresh_rows = get_shared_background_context_rows(
            session,
            symbols=selected_symbols,
            context_types=active_context_types,
            reference_date=run_date,
            point_in_time=True,
        )
        reused_pairs = {
            (row.symbol, row.context_type)
            for row in fresh_rows
            if same_day_background_context_is_reusable(row, run_date=run_date)
        }
        not_applicable_symbols.update(
            row.symbol for row in fresh_rows
            if row.context_type == "full_margin" and (row.symbol, row.context_type) in reused_pairs
            and margin_is_not_applicable(_mapping(row.payload), run_date=run_date, symbol=row.symbol)
        )
        fetch_symbols_by_context_type = {
            context_type: [
                symbol
                for symbol in context_symbols
                if (symbol, context_type) not in reused_pairs
            ]
            for context_type, context_symbols in fetch_symbols_by_context_type.items()
        }
    return PreparedBackgroundContextRefresh(run_date=run_date, market=market,
        context_types=active_context_types, selected_symbols=selected_symbols,
        fetch_symbols_by_context_type=fetch_symbols_by_context_type, reused_pairs=reused_pairs,
        not_applicable_symbols=not_applicable_symbols, source_errors=source_errors,
        provider=active_provider, require_same_day_fresh=require_same_day_fresh)


def collect_background_context_refresh(preparation: PreparedBackgroundContextRefresh) -> CollectedBackgroundContextRefresh:
    """Finish every provider batch before any domain persistence, retaining partial failures."""
    payloads: list[BackgroundContextPayload] = []
    errors: list[dict[str, Any]] = []
    try:
        for symbols, context_types in _context_fetch_batches(
            preparation.fetch_symbols_by_context_type, context_types=preparation.context_types,
        ):
            for payload in preparation.provider.fetch(symbols=symbols, context_types=context_types,
                run_date=preparation.run_date, market=preparation.market):
                payloads.append(deepcopy(payload))
    except Exception as exc:
        errors.append({"code": "background_context_provider_failed", "message": str(exc),
            "error_type": exc.__class__.__name__})
    return CollectedBackgroundContextRefresh(preparation, tuple(payloads), tuple(errors))


def _write_background_context_batch(
    session: Session, pending: dict[tuple[str, str, str], BackgroundContextPayload],
) -> None:
    if not pending:
        return
    context = SharedBackgroundContext
    keys = tuple_(context.symbol, context.context_type, context.replay_key)
    existing = {
        (row.symbol, row.context_type, row.replay_key): row
        for row in session.scalars(select(context).where(keys.in_(list(pending))))
    }
    for key, payload in pending.items():
        row = existing.get(key)
        if row is None:
            row = SharedBackgroundContext(symbol=payload.symbol, context_type=payload.context_type, replay_key=key[2])
            session.add(row)
        row.applicable_consumers = _ordered_unique(payload.applicable_consumers)
        row.source = dict(payload.source)
        row.as_of_date = payload.as_of_date
        row.freshness = str(payload.freshness)
        row.payload = dict(payload.payload or {})
        row.missing_reason = payload.missing_reason
    session.flush()


def persist_background_context_refresh(session: Session, collected: CollectedBackgroundContextRefresh) -> dict[str, Any]:
    """Write collected payloads only; a persistence failure belongs to the transaction owner."""
    preparation = collected.preparation
    run_date, market = preparation.run_date, preparation.market
    active_context_types, selected_symbols = preparation.context_types, preparation.selected_symbols
    source_errors = preparation.source_errors
    require_same_day_fresh = preparation.require_same_day_fresh
    reused_pairs = preparation.reused_pairs
    not_applicable_symbols = set(preparation.not_applicable_symbols)
    fetch_symbols_by_context_type = preparation.fetch_symbols_by_context_type
    if not selected_symbols:
        return {
            "status": "completed" if not source_errors else "failed",
            "market": market,
            "run_date": run_date.isoformat(),
            "symbol_count": 0,
            "context_types": active_context_types,
            "records_written": 0,
            "errors": [
                *source_errors,
                {"code": "no_selected_symbols", "message": "No selected symbols were available for context update."},
            ],
        }

    records_written = 0
    pending: dict[tuple[str, str, str], BackgroundContextPayload] = {}
    errors = list(source_errors)
    returned_pairs: set[tuple[str, str]] = set()
    incomplete_reasons: dict[tuple[str, str], str] = {}
    expected_pairs = {
        (symbol, context_type)
        for context_type, context_symbols in fetch_symbols_by_context_type.items()
        for symbol in context_symbols
    }
    for payload in collected.payloads:
        pair = (payload.symbol, payload.context_type)
        if pair not in expected_pairs:
            errors.append(
                {
                    "code": "background_context_provider_unexpected_payload",
                    "symbol": payload.symbol,
                    "context_type": payload.context_type,
                }
            )
            continue
        returned_pairs.add(pair)
        if (
            payload.context_type == "full_margin"
            and same_day_background_context_is_reusable(payload, run_date=run_date)
            and margin_is_not_applicable(payload.payload, run_date=run_date, symbol=payload.symbol)
        ):
            not_applicable_symbols.add(payload.symbol)
        if require_same_day_fresh and not same_day_background_context_is_reusable(
            payload,
            run_date=run_date,
        ):
            incomplete_reasons[pair] = (
                payload.missing_reason
                or (
                    "source_stale"
                    if payload.freshness != "fresh" or payload.as_of_date != run_date
                    else "context_payload_incomplete"
                )
            )
        if incomplete_reasons.get(pair) == "context_payload_incomplete":
            payload = replace(payload, freshness="missing", payload={}, missing_reason="context_payload_incomplete")
        replay_key = payload.replay_key or _background_context_replay_key(
            *pair, as_of_date=payload.as_of_date, freshness=payload.freshness,
        )
        # Preserve sequential upsert semantics: count every accepted payload, last value wins.
        pending[(*pair, replay_key)] = payload
        records_written += 1
    _write_background_context_batch(session, pending)
    errors.extend(collected.errors)

    if require_same_day_fresh:
        for pair in expected_pairs - returned_pairs:
            incomplete_reasons.setdefault(pair, "provider_payload_missing")

    missing_symbol_reasons = {
        symbol: reason
        for (symbol, _context_type), reason in sorted(incomplete_reasons.items())
    }

    return {
        "status": "completed" if not errors and not incomplete_reasons else "failed",
        "market": market,
        "run_date": run_date.isoformat(),
        "symbol_count": len(selected_symbols),
        "context_types": active_context_types,
        "records_written": records_written,
        "reused_symbols": sorted({symbol for symbol, _context_type in reused_pairs}),
        "missing_symbols": sorted(missing_symbol_reasons),
        "not_applicable_symbols": sorted(not_applicable_symbols),
        "missing_symbol_reasons": missing_symbol_reasons,
        "errors": errors,
    }

def update_background_chip_context_cache(
    session: Session,
    *,
    run_date: date,
    market: str,
    provider: BackgroundChipContextProvider | None = None,
    symbols: Iterable[str] | None = None,
    context_types: Iterable[str] | None = None,
    reuse_same_day_fresh: bool = False,
    require_same_day_fresh: bool = False,
) -> dict[str, Any]:
    preparation = prepare_background_context_refresh(session, run_date=run_date, market=market,
        provider=provider, symbols=symbols, context_types=context_types,
        reuse_same_day_fresh=reuse_same_day_fresh, require_same_day_fresh=require_same_day_fresh)
    return persist_background_context_refresh(session, collect_background_context_refresh(preparation))


def _selected_symbols_by_context_type(
    session: Session,
    *,
    run_date: date,
    market: str,
    context_types: list[str],
    symbols: Iterable[str] | None,
    errors: list[dict[str, Any]],
) -> dict[str, list[str]]:
    if symbols is not None:
        selected_symbols = _ordered_unique(symbols)
        return {context_type: list(selected_symbols) for context_type in context_types}

    return _default_refresh_symbols_by_context_type(
        session,
        run_date=run_date,
        market=market,
        context_types=context_types,
        errors=errors,
    )


def _context_fetch_batches(
    symbols_by_context_type: Mapping[str, list[str]],
    *,
    context_types: list[str],
) -> Iterable[tuple[list[str], list[str]]]:
    batches: dict[tuple[str, ...], list[str]] = {}
    for context_type in context_types:
        fetch_symbols = tuple(symbols_by_context_type.get(context_type, []))
        if not fetch_symbols:
            continue
        batches.setdefault(fetch_symbols, []).append(context_type)
    for fetch_symbols, fetch_context_types in batches.items():
        yield list(fetch_symbols), fetch_context_types


def _default_refresh_symbols_by_context_type(
    session: Session,
    *,
    run_date: date,
    market: str,
    context_types: list[str],
    errors: list[dict[str, Any]],
) -> dict[str, list[str]]:
    latest_symbols = _collect_symbols(
        errors,
        source="latest_daily_radar_candidates",
        getter=lambda: _latest_daily_radar_symbols(session, market=market),
    )
    symbols_by_context_type: dict[str, list[str]] = {
        context_type: _ordered_unique(latest_symbols)
        for context_type in context_types
    }
    if market == "TW" and "weekly_major_holders" in symbols_by_context_type:
        liquid_symbols = _collect_symbols(
            errors,
            source="taiwan_daily_bars",
            getter=lambda: _liquid_weekly_symbols(session, run_date=run_date),
        )
        symbols_by_context_type["weekly_major_holders"] = _ordered_unique([*latest_symbols, *liquid_symbols])
    return symbols_by_context_type


def _liquid_weekly_symbols(session: Session, *, run_date: date) -> list[str]:
    from ai_stock_sentinel.daily_radar.local_selection_signals import recent_final_bars

    bar = TaiwanDailyBar
    if not inspect(session.connection()).has_table(bar.__tablename__):
        return []
    # Sunday refreshes use the last twenty archived trading dates. Missing
    # amounts, duplicate dates and short histories cannot qualify via AVG.
    statement = (
        recent_final_bars(bar.symbol, run_date=run_date, days=20)
        .group_by(bar.symbol)
        .having(func.count() == 20, func.count(bar.trade_date.distinct()) == 20,
                func.count(bar.amount) == 20, func.avg(bar.amount) >= 30_000_000)
        .order_by(bar.symbol)
    )
    return [
        symbol for symbol in session.scalars(statement)
        if is_supported_taiwan_symbol(symbol) and is_daily_radar_supported_symbol(symbol)
    ]


def build_background_context_labels(
    contexts: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    labels: list[dict[str, Any]] = []
    for context in contexts:
        context_type = str(context.get("context_type") or "").strip()
        if not context_type:
            continue
        freshness = str(context.get("freshness") or "unknown")
        missing_reason = context.get("missing_reason")
        is_missing = freshness == "missing" or missing_reason is not None
        label = (
            BACKGROUND_CONTEXT_MISSING_LABELS.get(context_type)
            if is_missing
            else BACKGROUND_CONTEXT_LABELS.get(context_type)
        ) or f"背景脈絡：{context_type}"
        if context_type == "full_margin" and margin_is_not_applicable(_mapping(context.get("payload"))):
            label = f"融資融券不適用（{margin_inapplicability_description(context['payload'])}）"
        labels.append(
            {
                "context_type": context_type,
                "label": label,
                "source": dict(_mapping(context.get("source"))),
                "as_of_date": context.get("as_of_date"),
                "freshness": freshness,
                "missing_reason": str(missing_reason) if missing_reason is not None else None,
                "replay_key": str(context.get("replay_key") or ""),
                "applicable_consumers": _list_of_strings(context.get("applicable_consumers")),
            }
        )
    return labels


def _latest_daily_radar_symbols(session: Session, *, market: str) -> list[str]:
    latest_run = get_latest_daily_radar_run(session, market=market)
    if latest_run is None:
        return []
    return [
        candidate.symbol
        for candidate in latest_run.candidates
        if candidate.selection_status == "selected"
    ]


def _collect_symbols(
    errors: list[dict[str, Any]],
    *,
    source: str,
    getter: Callable[[], Iterable[str]],
) -> list[str]:
    try:
        return list(getter())
    except Exception as exc:
        errors.append(
            {
                "code": "background_context_symbol_source_failed",
                "source": source,
                "message": str(exc),
                "error_type": exc.__class__.__name__,
            }
        )
        return []


def _ordered_unique(values: Iterable[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value).strip()
        if not normalized or normalized in seen:
            continue
        ordered.append(normalized)
        seen.add(normalized)
    return ordered


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    return {}


def _is_finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _list_of_strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item is not None]


__all__ = [
    "BACKGROUND_CONTEXT_ALL_CONSUMERS",
    "BACKGROUND_CONTEXT_LABELS",
    "BACKGROUND_CONTEXT_MISSING_LABELS",
    "BackgroundChipContextProvider",
    "BackgroundContextPayload",
    "StubBackgroundChipContextProvider",
    "build_background_context_labels",
    "same_day_background_context_is_reusable",
    "prepare_background_context_refresh",
    "collect_background_context_refresh",
    "persist_background_context_refresh",
    "update_background_chip_context_cache",
]
