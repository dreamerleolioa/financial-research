"""Execute Radar scoring from validated prepared inputs."""

from __future__ import annotations

from ai_stock_sentinel.daily_radar.market_exploration import load_market_exploration, attach_official_turnover
from ai_stock_sentinel.daily_radar.universe import merge_discovery_universe
from ai_stock_sentinel.daily_radar.pool import freeze_discovery_summary

from contextlib import suppress
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.market_session import (
    MarketSessionProvider, MarketSessionProviderError, require_open_session, require_prepared_open_session,
)
from ai_stock_sentinel.daily_radar import dependencies
from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.daily_radar.background_context import (
    BackgroundChipContextProvider,
    prepare_background_context_refresh,
    collect_background_context_refresh,
    persist_background_context_refresh,
)
from ai_stock_sentinel.daily_radar.dependencies import (
    DAILY_RADAR_MAX_UNIVERSE_SYMBOLS,
    DAILY_RUN_REFRESH_CONTEXT_TYPES,
    get_daily_radar_background_chip_context_provider,
    get_daily_radar_market_context_provider,
    get_daily_radar_technical_fetcher,
    get_daily_radar_universe_provider,
    get_phase1_avwap_daily_price_provider,
)
from ai_stock_sentinel.daily_radar.discord_digest import notify_discord, notify_early_discord
from ai_stock_sentinel.daily_radar.early_flash import run_early_flash
from ai_stock_sentinel.daily_radar.market_context import MarketIndexContextProvider, with_taiwan_market_breadth
from ai_stock_sentinel.daily_radar.price_acceptance import current_signal_bars
from ai_stock_sentinel.daily_radar.pipeline_support import (
    _capped_daily_radar_universe,
    _full_margin_contexts_by_symbol,
    _institutional_payloads_by_symbol,
    _prepared_run_or_404,
    _raise_if_required_refresh_steps_missing,
    _collect_phase1_avwap_for_daily_radar,
    _persist_phase1_avwap_for_daily_radar,
    _require_complete_daily_radar_raw_rows,
    _should_refresh_daily_run_chip_context,
)
from ai_stock_sentinel.daily_radar.presenter import run_trigger_response
from ai_stock_sentinel.daily_radar.raw_data import (
    BatchTechnicalFetcher,
    ensure_daily_radar_raw_rows,
    prepare_daily_radar_raw_payloads,
)
from ai_stock_sentinel.daily_radar.repository import (
    BACKGROUND_CONTEXT_TYPES,
    get_final_raw_data_rows_for_date,
    get_final_raw_data_rows_for_symbols,
    get_shared_background_context_trace_by_symbol,
)
from ai_stock_sentinel.daily_radar.schemas import (
    DailyRadarRefreshStepRequest,
    DailyRadarRunRequest,
    DailyRadarRunTriggerResponse,
    DiscordDigestRequest,
    EarlyFlashRunResponse,
)
from ai_stock_sentinel.daily_radar.service import run_daily_radar
from ai_stock_sentinel.daily_radar.source_snapshots import snapshots_enabled
from ai_stock_sentinel.daily_radar.universe import (
    DailyRadarUniverseProvider,
    select_daily_radar_universe,
)
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.phase1_avwap.service import DailyPriceProvider


router = APIRouter()


logger = logging.getLogger(__name__)


@router.post(
    "/internal/daily-radar/run-early-flash",
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def run_early_flash_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
    provider: MarketSessionProvider = Depends(dependencies.get_daily_radar_market_session_provider),
) -> EarlyFlashRunResponse:
    request = payload or DailyRadarRefreshStepRequest()
    if request.market != "TW":
        raise HTTPException(status_code=422, detail="Unsupported early flash market")
    try:
        return run_early_flash(db, market=request.market, run_date=request.run_date or dependencies._backend_today(),
                               provider=provider)
    except MarketSessionProviderError as exc:
        raise HTTPException(status_code=503, detail={"code": exc.code}) from exc


@router.post(
    "/internal/daily-radar/notify-early-discord",
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def notify_early_discord_endpoint(payload: DiscordDigestRequest, db: Session = Depends(get_db)) -> dict:
    return notify_early_discord(
        db, market=payload.market, run_date=payload.run_date, force=payload.force,
        webhook_url=payload.webhook_url.get_secret_value() if payload.webhook_url else None,
    )


@router.post(
    "/internal/daily-radar/notify-discord",
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def notify_discord_endpoint(payload: DiscordDigestRequest, db: Session = Depends(get_db)) -> dict:
    return notify_discord(
        db, market=payload.market, run_date=payload.run_date, force=payload.force,
        webhook_url=payload.webhook_url.get_secret_value() if payload.webhook_url else None,
        sentinel_webhook_url=payload.sentinel_webhook_url.get_secret_value() if payload.sentinel_webhook_url else None,
    )


@router.post(
    "/internal/daily-radar/run-scoring",
    response_model=DailyRadarRunTriggerResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def run_daily_radar_scoring_endpoint(
    payload: DailyRadarRefreshStepRequest | None = None,
    db: Session = Depends(get_db),
) -> DailyRadarRunTriggerResponse:
    return execute_prepared_scoring(db, payload=payload)


def execute_prepared_scoring(db, *, payload, commit=True):
    request = payload or DailyRadarRefreshStepRequest()
    run_date = request.run_date or dependencies._backend_today()
    if snapshots_enabled():
        from ai_stock_sentinel.daily_radar.input_manifests import serialize_publication
        serialize_publication(db, market=request.market, run_date=run_date)
    prepared = _prepared_run_or_404(db, run_date=run_date, market=request.market)
    if snapshots_enabled():
        db.refresh(prepared, with_for_update=True)
    _raise_if_required_refresh_steps_missing(prepared)
    require_prepared_open_session(prepared)
    if not prepared.market_context:
        raise HTTPException(
            status_code=409,
            detail=f"Daily Radar market context is not prepared for {request.market} on {run_date.isoformat()}.",
        )
    selected_symbols = list(prepared.selected_symbols)
    cache_rows = _require_complete_daily_radar_raw_rows(
        get_final_raw_data_rows_for_symbols(db, run_date=run_date, symbols=selected_symbols),
        selected_symbols=selected_symbols,
        run_date=run_date,
    )
    signal_anchors = _require_official_signal_prices(db, cache_rows, market=request.market, run_date=run_date)
    background_contexts_by_symbol = get_shared_background_context_trace_by_symbol(
        db,
        symbols=selected_symbols,
        context_types=BACKGROUND_CONTEXT_TYPES,
        reference_date=run_date,
        point_in_time=True,
    )
    from ai_stock_sentinel.daily_radar.integrity import background_blockers, prepared_scoring_records
    blockers = background_blockers(prepared, background_contexts_by_symbol)
    if blockers:
        raise HTTPException(status_code=409, detail={
            "code": "daily_radar_live_background_context_incomplete", "run_date": str(run_date),
            "missing_symbols_by_step": {item["step"]: item["missing_symbols"] for item in blockers},
            "missing_symbol_reasons": {item["step"]: item["missing_symbol_reasons"] for item in blockers},
        })
    run = run_daily_radar(
        run_date,
        request.market,
        session=db,
        records=prepared_scoring_records(cache_rows, background_contexts_by_symbol),
        market_context=dict(prepared.market_context),
        background_contexts_by_symbol=background_contexts_by_symbol,
        allow_fixture_fallback=False,
        input_context=_scoring_input_context(prepared, cache_rows),
        signal_anchors=signal_anchors,
    )
    prepared.status = "scored"
    freeze_discovery_summary(run, (prepared.step_statuses.get("prepare-universe") or {}).get("market_exploration"))
    db.add(prepared)
    if commit:
        db.commit()
    return run_trigger_response(run)


def _scoring_input_context(prepared, rows):
    from ai_stock_sentinel.daily_radar.input_manifests import prepared_input_context
    return prepared_input_context(prepared, rows)


def _require_official_signal_prices(db, rows, *, market, run_date):
    if market != "TW" or not snapshots_enabled():
        return
    accepted, rejected = current_signal_bars(db, rows, run_date=run_date, include_quote=True)
    if rejected:
        raise HTTPException(409, detail={"code": "daily_radar_raw_data_incomplete",
            "run_date": str(run_date), "missing_symbols": sorted(rejected), "price_reasons": rejected})
    return accepted


@router.post(
    "/internal/daily-radar/run",
    response_model=DailyRadarRunTriggerResponse,
    dependencies=[Depends(require_daily_radar_internal_auth)],
)
def run_daily_radar_endpoint(
    payload: DailyRadarRunRequest | None = None,
    db: Session = Depends(get_db),
    universe_provider: DailyRadarUniverseProvider = Depends(get_daily_radar_universe_provider),
    technical_fetcher: BatchTechnicalFetcher = Depends(get_daily_radar_technical_fetcher),
    market_context_provider: MarketIndexContextProvider = Depends(get_daily_radar_market_context_provider),
    background_context_provider: BackgroundChipContextProvider = Depends(get_daily_radar_background_chip_context_provider),
    phase1_avwap_provider: DailyPriceProvider = Depends(get_phase1_avwap_daily_price_provider),
    market_session_provider: MarketSessionProvider = Depends(dependencies.get_daily_radar_market_session_provider),
) -> DailyRadarRunTriggerResponse:
    failure_stage = "request_initialization"
    try:
        request = payload or DailyRadarRunRequest()
        run_date = request.run_date or dependencies._backend_today()
        market = request.market
        require_open_session(market_session_provider, run_date=run_date, market=market)
        failure_stage = "universe_selection"
        existing_technical_rows = get_final_raw_data_rows_for_date(db, run_date=run_date)
        universe = select_daily_radar_universe(
            universe_provider,
            run_date=run_date,
            market=market,
            track_limit=50,
            technical_records=existing_technical_rows,
        )
        discoveries, discovery_audit = (
            load_market_exploration(db, run_date=run_date, required=False) if market == "TW" else ([], None)
        )
        universe = _capped_daily_radar_universe(
            merge_discovery_universe(universe, discoveries),
            max_symbols=DAILY_RADAR_MAX_UNIVERSE_SYMBOLS,
        )
        if not universe:
            raise HTTPException(
                status_code=409,
                detail=f"Daily Radar universe is empty for {market} on {run_date.isoformat()}.",
            )

        selected_symbols = [entry.symbol for entry in universe]
        # Flags control evidence capture, never transaction safety. Freeze all
        # DB inputs before any HTTP, then collect every source before domain writes.
        failure_stage = "raw_data_backfill"
        raw_collection = prepare_daily_radar_raw_payloads(
            db, run_date, selected_symbols, technical_fetcher=technical_fetcher)
        chip_preparation = None
        if _should_refresh_daily_run_chip_context(market):
            chip_preparation = prepare_background_context_refresh(db, run_date=run_date, market=market,
                provider=background_context_provider, symbols=selected_symbols,
                context_types=DAILY_RUN_REFRESH_CONTEXT_TYPES)
        avwap_collection = _collect_phase1_avwap_for_daily_radar(db,
            symbols=selected_symbols, run_date=run_date, provider=phase1_avwap_provider)
        db.rollback()
        fetched_payloads = raw_collection.fetch()
        failure_stage = "daily_chip_context_update"
        chip_collection = collect_background_context_refresh(chip_preparation) if chip_preparation is not None else None
        failure_stage = "market_context"
        market_context = dict(market_context_provider.build(run_date=run_date, market=market))

        # Optional AVWAP is the first domain write. Its bounded rollback cannot
        # discard raw/context/scoring writes, which start only after this step.
        _persist_phase1_avwap_for_daily_radar(db, avwap_collection, run_date=run_date)
        margin_contexts_by_symbol = None
        if chip_collection is not None:
            failure_stage = "daily_chip_context_update"
            chip_context_result = persist_background_context_refresh(db, chip_collection)
            if chip_context_result["status"] != "completed":
                logger.warning(
                    "[DailyRadar] daily chip context refresh degraded status=%s run_date=%s market=%s symbol_count=%s context_types=%s errors=%s",
                    chip_context_result["status"],
                    run_date.isoformat(),
                    market,
                    chip_context_result["symbol_count"],
                    list(chip_context_result["context_types"]),
                    chip_context_result["errors"],
                )
            margin_contexts_by_symbol = _full_margin_contexts_by_symbol(
                db,
                symbols=selected_symbols,
                run_date=run_date,
            )
        background_contexts_by_symbol = get_shared_background_context_trace_by_symbol(
            db,
            symbols=selected_symbols,
            context_types=BACKGROUND_CONTEXT_TYPES,
            reference_date=run_date,
            point_in_time=True,
        )
        institutional_payloads_by_symbol = _institutional_payloads_by_symbol(universe, run_date=run_date)
        failure_stage = "raw_data_backfill"
        cache_rows = ensure_daily_radar_raw_rows(
            db,
            run_date,
            selected_symbols,
            technical_fetcher=technical_fetcher,
            institutional_payloads_by_symbol=institutional_payloads_by_symbol,
            margin_contexts_by_symbol=margin_contexts_by_symbol,
            fetched_payloads=fetched_payloads,
        )
        cache_rows = _require_complete_daily_radar_raw_rows(
            get_final_raw_data_rows_for_symbols(db, run_date=run_date, symbols=selected_symbols),
            selected_symbols=selected_symbols,
            run_date=run_date,
        )
        signal_anchors = _require_official_signal_prices(db, cache_rows, market=market, run_date=run_date)
        if market == "TW":
            attach_official_turnover(db, cache_rows, run_date=run_date)
        market_context = with_taiwan_market_breadth(db, market_context, run_date=run_date, market=market)
        failure_stage = "daily_radar_service"
        run = run_daily_radar(
            run_date,
            market,
            session=db,
            cache_rows=cache_rows,
            signal_anchors=signal_anchors,
            market_context=market_context,
            background_contexts_by_symbol=background_contexts_by_symbol,
            allow_fixture_fallback=False,
        )
        freeze_discovery_summary(run, discovery_audit)
        db.commit()
        return run_trigger_response(run)
    except HTTPException:
        raise
    except Exception as exc:
        with suppress(Exception):
            db.rollback()
        logger.exception("Daily Radar run failed before completion")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "daily_radar_run_failed",
                "message": "Daily Radar run failed before completion. Check backend logs for the root cause.",
                "stage": failure_stage,
                "error_type": exc.__class__.__name__,
            },
        ) from exc
