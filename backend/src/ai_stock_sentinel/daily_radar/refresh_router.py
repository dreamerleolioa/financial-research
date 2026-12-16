"""Prepare the Radar universe and refresh the required source datasets."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.market_session import MarketSessionProvider, require_open_session
from ai_stock_sentinel.daily_radar.trading_calendar import SESSION_STEP
from ai_stock_sentinel.daily_radar import dependencies
from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.daily_radar.background_context import BackgroundChipContextProvider
from ai_stock_sentinel.daily_radar.data_quality import missing_daily_radar_candidate_technical_fields
from ai_stock_sentinel.daily_radar.dependencies import (
    get_daily_radar_background_chip_context_provider,
    get_daily_radar_market_context_provider,
    get_daily_radar_technical_fetcher,
    get_daily_radar_universe_provider,
    get_phase1_avwap_daily_price_provider,
    get_taiwan_institutional_report_provider,
    get_taiwan_market_bar_provider,
)
from ai_stock_sentinel.daily_radar.institutional_flow_service import (
    InstitutionalReportProvider,
    refresh_taiwan_institutional_flows,
)
from ai_stock_sentinel.daily_radar.institutional_payloads import (
    _prepared_universe_entries,
    _universe_entry_payload,
)
from ai_stock_sentinel.daily_radar.institutional_universe_provider import (
    InstitutionalUniverseProviderError,
)
from ai_stock_sentinel.daily_radar.market_bar_provider import OfficialTaiwanMarketBarProvider, OfficialMarketBarProviderError
from ai_stock_sentinel.daily_radar.market_bar_repository import upsert_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.market_bar_service import refresh_taiwan_market_bars
from ai_stock_sentinel.daily_radar.market_events import (
    collect_market_events, get_corporate_actions_request_get, persist_market_events,
)
from ai_stock_sentinel.daily_radar.official_adjusted_bars import (
    load_official_corporate_actions_archives, refresh_official_corporate_actions_archive,
)
from ai_stock_sentinel.daily_radar.market_context import (
    MarketIndexContextProvider,
    market_context_refresh_error,
    with_taiwan_market_breadth,
)
from ai_stock_sentinel.daily_radar.pipeline_support import (
    _capped_daily_radar_universe,
    _full_margin_contexts_by_symbol,
    _institutional_payloads_by_symbol,
    _prepare_daily_radar_avwap,
    _prepared_run_or_404,
    _refresh_daily_radar_context_step,
    _required_institutional_archive_details,
    _supported_daily_radar_symbols,
    _universe_provider_error_type,
    _universe_provider_name,
)
from ai_stock_sentinel.daily_radar.raw_data import (
    BatchTechnicalFetcher,
    ensure_daily_radar_raw_rows,
    prepare_daily_radar_raw_payloads,
    insufficient_history_daily_radar_raw_rows,
    reusable_daily_radar_raw_rows,
)
from ai_stock_sentinel.daily_radar.repository import (
    get_final_raw_data_rows_for_date,
    update_daily_radar_prepared_market_context,
    update_daily_radar_prepared_step_status,
    upsert_daily_radar_prepared_run,
)
from ai_stock_sentinel.daily_radar.market_exploration import load_market_exploration, MarketExplorationReadinessError, attach_official_turnover
from ai_stock_sentinel.daily_radar.universe import merge_discovery_universe
from ai_stock_sentinel.daily_radar.schemas import (
    DailyRadarInstitutionalFlowsRefreshRequest,
    DailyRadarInstitutionalFlowsRefreshResponse,
    DailyRadarMarketBarsRefreshRequest,
    DailyRadarMarketBarsRefreshResponse,
    DailyRadarMarketEventsRefreshRequest,
    DailyRadarMarketEventsRefreshResponse,
    DailyRadarPreparedRunRequest,
    DailyRadarPreparedRunResponse,
    DailyRadarRefreshStepRequest,
    DailyRadarRefreshStepResponse,
)
from ai_stock_sentinel.daily_radar.universe import (
    DailyRadarUniverseProvider,
    refresh_daily_radar_universe_technical_tracks,
    select_daily_radar_universe,
)
from ai_stock_sentinel.db.models import StockRawData
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.phase1_avwap.service import (
    DailyPriceProvider,
    collect_phase1_avwap_refresh,
    persist_phase1_avwap_refresh,
)


router = APIRouter()


logger = logging.getLogger(__name__)


def _refresh_corporate_actions(db, day, request_get, *, only_if_missing=False):
    """Run after the primary commit. No database transaction spans the exchange requests."""
    try:
        if only_if_missing:
            archives = load_official_corporate_actions_archives(db)
            db.rollback()
            if all(m in archives and archives[m].start_date <= day <= archives[m].end_date
                   for m in ("TW", "TWO")):
                return None
        result = refresh_official_corporate_actions_archive(
            db, as_of_date=day, request_get=request_get, max_as_of_date=dependencies._backend_today())
        db.commit()
    except Exception as exc:
        db.rollback()
        result = {"status": "failed", "records_written": 0, "markets_written": [],
                  "errors": [{"error": type(exc).__name__}]}
    if result["errors"]:
        logger.warning("Corporate actions archive incomplete for %s: %s", day, result["errors"])
    return result


@router.post(
    "/internal/daily-radar/refresh-market-events",
    response_model=DailyRadarMarketEventsRefreshResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_market_events_endpoint(
    payload: DailyRadarMarketEventsRefreshRequest | None = None,
    db: Session = Depends(get_db),
    archive_get: Callable = Depends(get_corporate_actions_request_get),
) -> DailyRadarMarketEventsRefreshResponse:
    request = payload or DailyRadarMarketEventsRefreshRequest()
    today = dependencies._backend_today()
    run_date = request.run_date or today
    db.rollback()
    batch = collect_market_events(run_date=run_date, observed_date=today)
    try:
        result = DailyRadarMarketEventsRefreshResponse(**persist_market_events(db, batch))
        db.commit()
    except Exception:
        db.rollback()
        raise
    result.corporate_actions_archive = _refresh_corporate_actions(db, run_date, archive_get)
    return result


@router.post(
    "/internal/daily-radar/prepare-universe",
    response_model=DailyRadarPreparedRunResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def prepare_daily_radar_universe_endpoint(
    payload: DailyRadarPreparedRunRequest | None = None,
    db: Session = Depends(get_db),
    universe_provider: DailyRadarUniverseProvider = Depends(get_daily_radar_universe_provider),
    market_session_provider: MarketSessionProvider = Depends(dependencies.get_daily_radar_market_session_provider),
) -> DailyRadarPreparedRunResponse:
    request = payload or DailyRadarPreparedRunRequest()
    run_date = request.run_date or dependencies._backend_today()
    session_proof = require_open_session(market_session_provider, run_date=run_date, market=request.market)
    return persist_prepared_universe(db, request=request, run_date=run_date,
        universe_provider=universe_provider, session_proof=session_proof)


def persist_prepared_universe(db, *, request, run_date, universe_provider, session_proof, commit=True):
    institutional_archive = _required_institutional_archive_details(
        db,
        run_date=run_date,
    )
    existing_technical_rows = get_final_raw_data_rows_for_date(db, run_date=run_date)
    try:
        discoveries, exploration_audit = load_market_exploration(db, run_date=run_date)
    except MarketExplorationReadinessError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "market_exploration_archive_incomplete", "run_date": run_date.isoformat(),
            "missing_markets": exc.missing_markets,
            "missing_market_dates": exc.missing_market_dates, "archive_dates": exc.archive_dates,
        }) from exc
    try:
        universe = select_daily_radar_universe(
            universe_provider,
            run_date=run_date,
            market=request.market,
            track_limit=50,
            technical_records=existing_technical_rows,
        )
    except Exception as exc:
        with suppress(Exception):
            db.rollback()
        error_type = _universe_provider_error_type(exc)
        provider_name = _universe_provider_name(universe_provider)
        if isinstance(exc, InstitutionalUniverseProviderError):
            logger.warning(
                "Daily Radar universe provider failed provider=twse_rwd report_id=%s query_date=%s error_type=%s",
                exc.report_id,
                exc.query_date.isoformat(),
                error_type,
            )
        else:
            logger.exception(
                "Daily Radar universe selection failed provider=%s error_type=%s",
                provider_name,
                error_type,
            )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "daily_radar_universe_provider_failed",
                "message": "Daily Radar universe provider request failed.",
                "error_type": error_type,
                "provider": provider_name,
            },
        ) from exc
    capped_universe = _capped_daily_radar_universe(
        merge_discovery_universe(universe, discoveries),
        max_symbols=request.max_symbols,
    )
    if not capped_universe:
        raise HTTPException(
            status_code=409,
            detail=f"Daily Radar universe is empty for {request.market} on {run_date.isoformat()}.",
        )
    selected_symbols = [entry.symbol for entry in capped_universe]
    prepared = upsert_daily_radar_prepared_run(
        db,
        run_date=run_date,
        market=request.market,
        selected_symbols=selected_symbols,
        universe=[_universe_entry_payload(entry) for entry in capped_universe],
        status="prepared",
        errors=[],
    )
    prepared.step_statuses = dict(prepared.step_statuses or {}) | {SESSION_STEP: session_proof}
    update_daily_radar_prepared_step_status(
        db,
        prepared,
        step="refresh-institutional-flows",
        status="completed",
        details=institutional_archive,
    )
    update_daily_radar_prepared_step_status(
        db,
        prepared,
        step="prepare-universe",
        status="completed",
        details={"symbol_count": len(selected_symbols), "market_exploration": exploration_audit},
    )
    if commit:
        db.commit()
    return DailyRadarPreparedRunResponse(
        status="prepared",
        run_date=prepared.run_date,
        market=prepared.market,
        symbol_count=prepared.symbol_count,
        selected_symbols=list(prepared.selected_symbols),
        step_statuses=dict(prepared.step_statuses or {}),
        errors=list(prepared.errors or []),
    )


@router.post(
    "/internal/daily-radar/refresh-avwap",
    response_model=DailyRadarRefreshStepResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_avwap_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    provider: DailyPriceProvider = Depends(get_phase1_avwap_daily_price_provider),
) -> DailyRadarRefreshStepResponse:
    from ai_stock_sentinel.daily_radar.jobs import prepared_generation

    request = payload or DailyRadarRefreshStepRequest()
    run_date = request.run_date or dependencies._backend_today()
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    generation = prepared_generation(prepared)
    refresh_symbol_set, preparation = _prepare_daily_radar_avwap(
        db, symbols=list(prepared.selected_symbols), run_date=run_date, provider=provider)
    refresh_symbols = refresh_symbol_set.symbols
    db.rollback()
    result = persist_phase1_avwap_refresh(db, collect_phase1_avwap_refresh(preparation))
    # A concurrent validation may have committed a calendar during collection.
    if db.get_bind().dialect.name == 'sqlite':
        db.execute(text('UPDATE daily_radar_prepared_runs SET id=id WHERE 0'))
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    db.refresh(prepared, with_for_update=True)
    if prepared_generation(prepared) != generation:
        db.rollback()
        raise HTTPException(status_code=409, detail={'code': 'daily_radar_prepared_run_changed'})
    selected_set = set(prepared.selected_symbols)
    missing_symbols = [s for s in result.missing_symbols if s in selected_set]
    status = "failed" if missing_symbols else "completed"
    skipped = {**refresh_symbol_set.skipped_symbol_reasons, **result.skipped_symbol_reasons}
    skipped_symbol_reasons = {s: reason for s, reason in skipped.items() if s in selected_set}
    # Both the workflow response and the readiness artifact expose these diagnostics.
    diagnostics = {
        "symbol_count": len(refresh_symbols),
        "records_written": len(result.fetched_symbols),
        "reused_symbols": [s for s in result.reused_symbols if s in selected_set],
        "fetched_symbols": [s for s in result.fetched_symbols if s in selected_set],
        "missing_symbols": missing_symbols,
        "missing_symbol_reasons": {
            s: reason for s, reason in result.missing_symbol_reasons.items() if s in selected_set
        },
        "skipped_symbols": list(skipped_symbol_reasons),
        "skipped_symbol_reasons": skipped_symbol_reasons,
    }
    sentinel_only = refresh_symbol_set.sentinel_only_symbols
    sentinel_missing_reasons = Counter(
        reason for s, reason in result.missing_symbol_reasons.items() if s in sentinel_only
    )
    update_daily_radar_prepared_step_status(
        db,
        prepared,
        step="refresh-avwap",
        status=status,
        details={
            **diagnostics,
            "selected_symbol_count": len(prepared.selected_symbols),
            "sentinel_symbol_count": len(sentinel_only),
            "sentinel_missing_count": sentinel_missing_reasons.total(),
            "sentinel_missing_reason_counts": dict(sentinel_missing_reasons),
        },
    )
    db.commit()
    return DailyRadarRefreshStepResponse(
        status=status,
        step="refresh-avwap",
        run_date=run_date,
        market=request.market,
        **diagnostics,
    )


@router.post(
    "/internal/daily-radar/refresh-lending",
    response_model=DailyRadarRefreshStepResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_lending_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    provider: BackgroundChipContextProvider = Depends(get_daily_radar_background_chip_context_provider),
) -> DailyRadarRefreshStepResponse:
    return _refresh_daily_radar_context_step(
        db,
        payload=payload,
        provider=provider,
        context_type="lending",
        step="refresh-lending",
    )


@router.post(
    "/internal/daily-radar/refresh-full-margin",
    response_model=DailyRadarRefreshStepResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_full_margin_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    provider: BackgroundChipContextProvider = Depends(get_daily_radar_background_chip_context_provider),
) -> DailyRadarRefreshStepResponse:
    return _refresh_daily_radar_context_step(
        db,
        payload=payload,
        provider=provider,
        context_type="full_margin",
        step="refresh-full-margin",
    )


@router.post(
    "/internal/daily-radar/refresh-institutional-flows",
    response_model=DailyRadarInstitutionalFlowsRefreshResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_institutional_flows_endpoint(
    payload: DailyRadarInstitutionalFlowsRefreshRequest | None = None,
    db: Session = Depends(get_db),
    provider: InstitutionalReportProvider = Depends(
        get_taiwan_institutional_report_provider
    ),
) -> DailyRadarInstitutionalFlowsRefreshResponse:
    request = payload or DailyRadarInstitutionalFlowsRefreshRequest()
    run_date = request.run_date or dependencies._backend_today()
    try:
        result = refresh_taiwan_institutional_flows(
            db,
            trade_date=run_date,
            provider=provider,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Taiwan institutional flow archive refresh failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "institutional_flow_archive_refresh_failed",
                "error_type": exc.__class__.__name__,
            },
        ) from exc
    return DailyRadarInstitutionalFlowsRefreshResponse(
        status=result["status"],
        run_date=run_date,
        market=request.market,
        records_written=result["records_written"],
        markets_attempted=result["markets_attempted"],
        markets_completed=result["markets_completed"],
        snapshots=result["snapshots"],
        errors=result["errors"],
    )


@router.post(
    "/internal/daily-radar/refresh-market-bars",
    response_model=DailyRadarMarketBarsRefreshResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_market_bars_endpoint(
    payload: DailyRadarMarketBarsRefreshRequest | None = None,
    db: Session = Depends(get_db),
    provider: OfficialTaiwanMarketBarProvider = Depends(get_taiwan_market_bar_provider),
    archive_get: Callable = Depends(get_corporate_actions_request_get),
) -> DailyRadarMarketBarsRefreshResponse:
    request = payload or DailyRadarMarketBarsRefreshRequest()
    if request.start_date is not None or request.end_date is not None:
        if request.start_date is None or request.end_date is None:
            raise HTTPException(
                status_code=422,
                detail={"code": "market_bar_range_incomplete"},
            )
        start_date = request.start_date
        end_date = request.end_date
    else:
        start_date = end_date = request.run_date or dependencies._backend_today()
    try:
        result = refresh_taiwan_market_bars(
            db,
            start_date=start_date,
            end_date=end_date,
            provider=provider,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={"code": "market_bar_range_invalid", "message": str(exc)},
        ) from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Taiwan market bar refresh failed")
        raise HTTPException(
            status_code=503,
            detail={"code": "market_bar_refresh_failed", "error_type": exc.__class__.__name__},
        ) from exc
    archive = None
    if start_date == end_date and result["status"] == "completed" and result["records_written"]:
        archive = _refresh_corporate_actions(db, end_date, archive_get, only_if_missing=True)
    return DailyRadarMarketBarsRefreshResponse(
        corporate_actions_archive=archive,
        status=result["status"],
        start_date=start_date,
        end_date=end_date,
        market=request.market,
        records_written=result["records_written"],
        dates_attempted=result["dates_attempted"],
        dates_with_data=result["dates_with_data"],
        skipped_dates=result["skipped_dates"],
        errors=result["errors"],
    )


@router.post(
    "/internal/daily-radar/refresh-ohlcv",
    response_model=DailyRadarRefreshStepResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_ohlcv_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    technical_fetcher: BatchTechnicalFetcher = Depends(get_daily_radar_technical_fetcher),
    market_bar_provider: OfficialTaiwanMarketBarProvider = Depends(get_taiwan_market_bar_provider),
) -> DailyRadarRefreshStepResponse:
    request = payload or DailyRadarRefreshStepRequest()
    run_date = request.run_date or dependencies._backend_today()
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    snapshot = (prepared.id, deepcopy(prepared.selected_symbols), deepcopy(prepared.universe))
    selected_symbols, _ = _supported_daily_radar_symbols(snapshot[1])
    db.rollback()
    try:
        market_bars = []
        if (os.getenv("DAILY_RADAR_TW_OHLCV_PROVIDER_MODE", "yfinance_only") != "yfinance_only"
                and run_date.weekday() < 5):
            for market in ("TW", "TWO"):
                try:
                    market_bars.extend(market_bar_provider.fetch_market(market=market, trade_date=run_date))
                except OfficialMarketBarProviderError as exc:
                    logger.warning("OHLCV official archive refresh failed market=%s code=%s", market, exc.code)
        collection = prepare_daily_radar_raw_payloads(
            db, run_date, selected_symbols, technical_fetcher=technical_fetcher, official_bars=market_bars,
        )
        db.rollback()
        fetched_payloads = collection.fetch()
        return _persist_ohlcv_refresh(db, request=request, run_date=run_date, snapshot=snapshot,
            technical_fetcher=technical_fetcher, fetched_payloads=fetched_payloads, market_bars=market_bars)
    except Exception:
        db.rollback()
        raise


def _persist_ohlcv_refresh(db, *, request, run_date, snapshot, technical_fetcher, fetched_payloads, market_bars, commit=True, captured_diagnostics=None):
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    db.refresh(prepared, with_for_update=True)
    if (prepared.id, prepared.selected_symbols, prepared.universe) != snapshot:
        raise HTTPException(status_code=409, detail={"code": "daily_radar_prepared_run_changed",
            "message": "Prepared inputs changed during OHLCV fetch; retry with the current universe."})
    universe = _prepared_universe_entries(prepared.universe)
    selected_symbols, skipped_symbol_reasons = _supported_daily_radar_symbols(prepared.selected_symbols)
    if skipped_symbol_reasons:
        skipped_symbols = set(skipped_symbol_reasons)
        universe = [entry for entry in universe if entry.symbol not in skipped_symbols]
        prepared.selected_symbols = selected_symbols
        prepared.symbol_count = len(selected_symbols)
    if market_bars:
        upsert_taiwan_daily_bars(db, market_bars)
        db.flush()
    rows = ensure_daily_radar_raw_rows(
        db,
        run_date,
        selected_symbols,
        technical_fetcher=technical_fetcher,
        fetched_payloads=fetched_payloads,
        institutional_payloads_by_symbol=_institutional_payloads_by_symbol(universe, run_date=run_date),
        margin_contexts_by_symbol=_full_margin_contexts_by_symbol(
            db,
            symbols=selected_symbols,
            run_date=run_date,
        ),
    )
    from ai_stock_sentinel.daily_radar.price_acceptance import verify_signal_bars
    from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled

    rejected_bars = {}
    if request.market == "TW" and snapshots_enabled():
        verified_bars, rejected_bars = verify_signal_bars(db, rows, run_date=run_date)
        rows = [row for row in rows if row.symbol in verified_bars]
        for row in rows:
            technical = dict(row.technical)
            sources = dict(technical.get("source_provenance") or {})
            sources["official_signal_anchor"] = verified_bars[row.symbol]
            row.technical = technical | {"source_provenance": sources}
    attach_official_turnover(db, rows, run_date=run_date)
    refreshed_universe = refresh_daily_radar_universe_technical_tracks(universe, rows)
    prepared.universe = [_universe_entry_payload(entry) for entry in refreshed_universe]
    row_symbols = {row.symbol for row in rows}
    # 最新日線存在但歷史不足屬於候選資格問題，保留原 universe 交給 prefilter 排除。
    stored_rows = db.scalars(select(StockRawData).where(
        StockRawData.record_date == run_date,
        StockRawData.symbol.in_(selected_symbols),
    )).all()
    short_history_symbols = {
        row.symbol for row in insufficient_history_daily_radar_raw_rows(stored_rows, run_date=run_date)
        if row.raw_data_is_final
    }
    skipped_symbol_reasons.update({symbol: "insufficient_technical_history"
                                   for symbol in selected_symbols if symbol in short_history_symbols})
    missing_symbols = [symbol for symbol in selected_symbols
                       if symbol not in row_symbols and symbol not in short_history_symbols]
    structurally_reusable_symbols = {
        row.symbol
        for row in reusable_daily_radar_raw_rows(stored_rows)
    }
    missing_symbol_reasons = {
        symbol: (
            "technical_data_dates_not_run_date"
            if symbol in structurally_reusable_symbols
            else "technical_record_missing_or_incomplete"
        )
        for symbol in missing_symbols
    }
    missing_symbol_reasons.update(rejected_bars)
    status = "failed" if missing_symbols else "completed"
    rows_by_symbol = {row.symbol: row for row in stored_rows}
    attempts_by_symbol = {**getattr(technical_fetcher, "diagnostics", {}), **(captured_diagnostics or {})}
    symbol_diagnostics = {}
    symbols_requiring_diagnostics = set(missing_symbols) | short_history_symbols
    for symbol in selected_symbols:
        row = rows_by_symbol.get(symbol)
        technical = (row.technical or {}) if row is not None else {}
        diagnostic = dict(attempts_by_symbol.get(symbol) or technical.get("refresh_diagnostics") or {})
        if not diagnostic and symbol not in symbols_requiring_diagnostics:
            continue
        if symbol in missing_symbols and diagnostic.get("conflicting_ohlc"):
            missing_symbol_reasons[symbol] = "official_signal_bar_mismatch"
        diagnostic.update({
            "requested_run_date": run_date.isoformat(),
            "data_dates": technical.get("data_dates", {}),
            "is_final": bool(row is not None and row.raw_data_is_final),
            "missing_fields": missing_daily_radar_candidate_technical_fields(technical, record_date=run_date),
        })
        symbol_diagnostics[symbol] = diagnostic
    update_daily_radar_prepared_step_status(
        db,
        prepared,
        step="refresh-ohlcv",
        status=status,
        details={
            "symbol_count": len(selected_symbols),
            "records_written": len(rows),
            "missing_symbols": missing_symbols,
            "missing_symbol_reasons": missing_symbol_reasons,
            "symbol_diagnostics": symbol_diagnostics,
            "skipped_symbols": list(skipped_symbol_reasons),
            "skipped_symbol_reasons": skipped_symbol_reasons,
        },
    )
    if commit:
        db.commit()
    return DailyRadarRefreshStepResponse(
        status=status,
        step="refresh-ohlcv",
        run_date=run_date,
        market=request.market,
        symbol_count=len(selected_symbols),
        records_written=len(rows),
        missing_symbols=missing_symbols,
        missing_symbol_reasons=missing_symbol_reasons,
        symbol_diagnostics=symbol_diagnostics,
        skipped_symbols=list(skipped_symbol_reasons),
        skipped_symbol_reasons=skipped_symbol_reasons,
    )


@router.post(
    "/internal/daily-radar/refresh-market-context",
    response_model=DailyRadarRefreshStepResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def refresh_daily_radar_market_context_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    market_context_provider: MarketIndexContextProvider = Depends(get_daily_radar_market_context_provider),
) -> DailyRadarRefreshStepResponse:
    request = payload or DailyRadarRefreshStepRequest()
    run_date = request.run_date or dependencies._backend_today()
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    db.rollback()
    market_context = dict(market_context_provider.build(run_date=run_date, market=request.market))
    return persist_market_context(db, request=request, run_date=run_date, market_context=market_context)


def persist_market_context(db, *, request, run_date, market_context, commit=True):
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    db.refresh(prepared, with_for_update=True)
    error = market_context_refresh_error(market_context, run_date=run_date)
    reused_existing_context = False
    if error is not None and prepared.market_context:
        reused_existing_context = (
            market_context_refresh_error(dict(prepared.market_context), run_date=run_date) is None
        )
    status = "completed" if error is None or reused_existing_context else "failed"
    errors = [] if status == "completed" else [error]
    records_written = 0 if reused_existing_context else 1
    if not reused_existing_context:
        market_context = with_taiwan_market_breadth(
            db, market_context, run_date=run_date, market=request.market,
        )
        update_daily_radar_prepared_market_context(
            db,
            prepared,
            market_context=market_context,
            status=(
                "market_context_ready"
                if status == "completed"
                else f"market_context_{error['freshness']}"
            ),
        )
    update_daily_radar_prepared_step_status(
        db,
        prepared,
        step="refresh-market-context",
        status=status,
        details={
            "symbol_count": len(prepared.selected_symbols),
            "records_written": records_written,
            "reused_existing_context": reused_existing_context,
            "provider_trace": market_context.get("provider_trace", {}),
            "errors": errors,
        },
    )
    if commit:
        db.commit()
    return DailyRadarRefreshStepResponse(
        status=status,
        step="refresh-market-context",
        run_date=run_date,
        market=request.market,
        symbol_count=len(prepared.selected_symbols),
        records_written=records_written,
        errors=errors,
    )
