from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import date, datetime, time as _time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from ai_stock_sentinel.analysis.adapters.graph_runner import build_graph_singleton, invoke_graph
from ai_stock_sentinel.analysis.calibration import (
    GENERAL_REPLAY_CACHE_KEY,
    build_general_analysis_replay_input,
    capture_general_analysis_calibration_sample,
)
from ai_stock_sentinel.analysis.application.analysis_cache import (
    INTRADAY_DISCLAIMER,
    MARKET_CLOSE,
    build_analysis_response as _cache_build_analysis_response,
    fetch_and_store_raw_data as _fetch_and_store_raw_data,
    get_analysis_cache as _get_analysis_cache,
    get_raw_data as _get_raw_data,
    get_recent_raw_data as _get_recent_raw_data,
    handle_cache_hit as _analysis_handle_cache_hit,
    latest_number as _analysis_latest_number,
    normalize_raw_technical_for_storage as _analysis_normalize_raw_technical_for_storage,
    number_or_none as _analysis_number_or_none,
    upsert_analysis_cache as _upsert_analysis_cache,
)
from ai_stock_sentinel.analysis.application.analyze_stock import (
    build_analyze_initial_state, finalize_analysis, needs_risk_refresh, raw_cache_inputs,
)
from ai_stock_sentinel.analysis.application.local_signals import attach_local_signals
from ai_stock_sentinel.analysis.application.official_snapshot import (
    build_official_taiwan_snapshot, has_local_taiwan_symbol,
)
from ai_stock_sentinel.analysis.application.response_builder import (
    build_analyze_risk_language as _response_build_analyze_risk_language,
    build_response as _response_build_response,
    build_response_from_cache as _response_build_response_from_cache,
    compute_bollinger_position as _response_compute_bollinger_position,
    compute_technical_indicators as _response_compute_technical_indicators,
    dedupe_strings,
    display_symbol_name as _response_display_symbol_name,
    extract_indicators as _response_extract_indicators,
)
from ai_stock_sentinel.analysis.schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    CachedAnalyzeResponse,
    TechnicalIndicators,
)
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.analysis.strategy_generator import resolve_close
from ai_stock_sentinel.daily_radar.repository import public_run_predicate
from ai_stock_sentinel.chip_stability_context import (
    chip_stability_context_from_weekly_major_holders,
    weekly_major_holders_projection_by_symbol,
)
from ai_stock_sentinel.clock import TAIPEI_TZ, today_taipei
from ai_stock_sentinel.config import STRATEGY_VERSION
from ai_stock_sentinel.data_sources.symbol_metadata import resolve_symbol_name
from ai_stock_sentinel.data_sources.taiwan_price_limits import fetch_taiwan_price_limits_with_deadline
from ai_stock_sentinel.data_sources.yfinance_client import check_symbol_exists
from ai_stock_sentinel.db.models import (
    DailyRadarPreparedRun, DailyRadarRun, RadarInputManifest, RadarRunInput, StockAnalysisCache, StockRawData,
)
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.phase1_avwap.projection import read_phase1_observation_for_analyze as _read_phase1_observation_for_analyze
from ai_stock_sentinel.services.history_loader import (
    backfill_yesterday_indicators,
    load_yesterday_context,
)
from ai_stock_sentinel.shared_context import (
    SHARED_CONTEXT_CONSUMER_ANALYZE,
    read_shared_context_for_symbol as _read_shared_context_for_symbol,
)
from ai_stock_sentinel.user_models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analysis"])

_TZ_TAIPEI = TAIPEI_TZ


def get_analysis_cache(db: Session, symbol: str, analysis_type: str = "general") -> StockAnalysisCache | None:
    return _get_analysis_cache(db, symbol, analysis_type=analysis_type)


def get_raw_data(db: Session, symbol: str) -> StockRawData | None:
    return _get_raw_data(db, symbol)


def get_recent_raw_data(db: Session, symbol: str, max_age_seconds: int = 600) -> StockRawData | None:
    return _get_recent_raw_data(db, symbol, max_age_seconds=max_age_seconds)


def _handle_cache_hit(
    cache: StockAnalysisCache,
    now_time: _time,
) -> CachedAnalyzeResponse | None:
    return _analysis_handle_cache_hit(cache, now_time)


def _retry_general_analysis_calibration_capture_from_cache(
    db: Session,
    cache: StockAnalysisCache,
) -> None:
    full_result = cache.full_result
    if not isinstance(full_result, Mapping):
        return
    replay_input = full_result.get(GENERAL_REPLAY_CACHE_KEY)
    if not isinstance(replay_input, Mapping):
        return
    try:
        capture_general_analysis_calibration_sample(
            db,
            symbol=cache.symbol,
            record_date=cache.record_date,
            result=full_result,
            is_final=True,
            strategy_version=cache.strategy_version or STRATEGY_VERSION,
            replay_input=replay_input,
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Failed to retry general-analysis calibration capture from final cache for %s",
            cache.symbol,
        )


def _build_analysis_response(
    *,
    symbol: str,
    action_tag: str | None,
    signal_confidence: float | None,
    recommended_action: str | None,
    final_verdict: str | None,
    is_final: bool,
    strategy_version: str | None = None,
) -> CachedAnalyzeResponse:
    return _cache_build_analysis_response(
        symbol=symbol,
        action_tag=action_tag,
        signal_confidence=signal_confidence,
        recommended_action=recommended_action,
        final_verdict=final_verdict,
        is_final=is_final,
        strategy_version=strategy_version,
    )


def upsert_analysis_cache(db: Session, data: dict) -> None:
    _upsert_analysis_cache(db, data)


def fetch_and_store_raw_data(
    db: Session,
    symbol: str,
    *,
    technical: dict | None,
    institutional: dict | None,
    fundamental: dict | None,
    raw_data_is_final: bool = False,
) -> None:
    _fetch_and_store_raw_data(
        db,
        symbol,
        technical=technical,
        institutional=institutional,
        fundamental=fundamental,
        raw_data_is_final=raw_data_is_final,
    )


def _normalize_raw_technical_for_storage(technical: dict | None) -> dict:
    return _analysis_normalize_raw_technical_for_storage(technical)


def _latest_number(values: Any) -> float | None:
    return _analysis_latest_number(values)


def _number_or_none(value: Any) -> float | None:
    return _analysis_number_or_none(value)


def _compute_bollinger_position(bb: dict, close_price: float | None) -> str | None:
    return _response_compute_bollinger_position(bb, close_price)


def _compute_technical_indicators(snapshot: dict) -> TechnicalIndicators | None:
    return _response_compute_technical_indicators(snapshot)


def _extract_indicators(result: dict, *, is_final: bool) -> dict:
    return _response_extract_indicators(result, is_final=is_final)


def _build_response_from_cache(
    hit: CachedAnalyzeResponse,
    symbol: str,
    full_result: dict | None = None,
) -> AnalyzeResponse:
    return _response_build_response_from_cache(
        hit,
        symbol,
        full_result=full_result,
        symbol_name_resolver=resolve_symbol_name,
    )


def _display_symbol_name(symbol: str, name: Any | None = None) -> str | None:
    return _response_display_symbol_name(symbol, name, symbol_name_resolver=resolve_symbol_name)


def _build_analyze_risk_language(result: dict[str, Any]) -> dict[str, Any]:
    return _response_build_analyze_risk_language(result)


def _build_response(result: dict[str, Any]) -> AnalyzeResponse:
    return _response_build_response(result, symbol_name_resolver=resolve_symbol_name)


def _set_response_finality(response: AnalyzeResponse, *, is_final: bool) -> None:
    response.is_final = is_final
    response.intraday_disclaimer = INTRADAY_DISCLAIMER if not is_final else None
    profile = response.technical_profile
    if isinstance(profile, dict):
        data_quality = profile.get("data_quality")
        if isinstance(data_quality, dict):
            data_quality["is_final"] = is_final


class _CacheContexts(AnalyzeResponse):
    # Request-local read status, never part of the response or shared cache.
    failed_reads: set[str] = Field(default_factory=set, exclude=True)


def _context_read_failed(payload: dict | None) -> bool:
    if not payload:
        return False
    return any(
        item.get("source_status") == "read_failed"
        or item.get("missing_reason") in {"context_cache_read_failed", "phase1_snapshot_read_failed"}
        for item in (payload, *(payload.get("contexts") or [])) if isinstance(item, dict)
    )


def _read_optional_context(db: Session, reader: Callable[..., dict | None], **kwargs: Any) -> dict | None:
    if not isinstance(db, Session):
        return reader(db, **kwargs)
    # Session.begin_nested() flushes pending writes. Keep the savepoint on the connection.
    with db.no_autoflush:
        nested = db.connection().begin_nested()
        try:
            payload = reader(db, **kwargs)
            # Shared and phase1 readers may catch SQL errors and return a caveat.
            if _context_read_failed(payload):
                nested.rollback()
            else:
                nested.commit()
            return payload
        except Exception:
            nested.rollback()
            raise


def _with_shared_context(
    response: AnalyzeResponse,
    db: Session,
    *,
    symbol: str,
    consumer: str,
) -> AnalyzeResponse:
    try:
        response.shared_context = _read_optional_context(
            db, _read_shared_context_for_symbol, symbol=symbol, consumer=consumer,
        )
    except Exception as exc:
        logger.warning("shared_context_read_failed", extra={"symbol": symbol, "error_type": type(exc).__name__})
        response.shared_context = None
    return response


def _with_chip_stability_context(
    response: AnalyzeResponse,
    db: Session,
    *,
    symbol: str,
    consumer: str,
) -> AnalyzeResponse:
    try:
        weekly_major_holders_by_symbol = _read_optional_context(
            db, weekly_major_holders_projection_by_symbol,
            symbols=[symbol],
            consumer=consumer,
            reference_date=_today_taipei(),
        )
        response.chip_stability_context = chip_stability_context_from_weekly_major_holders(
            (weekly_major_holders_by_symbol or {}).get(symbol)
        )
    except Exception as exc:
        logger.warning(
            "chip_stability_context_read_failed",
            extra={
                "symbol": symbol,
                "consumer": consumer,
                "error_type": exc.__class__.__name__,
            },
        )
        response.chip_stability_context = None
    return response


def _with_shared_and_chip_context(
    response: AnalyzeResponse,
    db: Session,
    *,
    symbol: str,
    consumer: str,
) -> AnalyzeResponse:
    response = _with_shared_context(response, db, symbol=symbol, consumer=consumer)
    return _with_chip_stability_context(response, db, symbol=symbol, consumer=consumer)


def _with_phase1_observation(
    response: AnalyzeResponse,
    db: Session,
    *,
    user_id: int,
    symbol: str,
) -> AnalyzeResponse:
    try:
        response.phase1_observation = _read_optional_context(
            db, _read_phase1_observation_for_analyze, user_id=user_id, symbol=symbol,
            data_date=_today_taipei(), current_price=resolve_close(response.snapshot),
        )
        failed = _context_read_failed(response.phase1_observation)
    except Exception as exc:
        logger.warning("phase1_observation_read_failed", extra={"symbol": symbol, "error_type": type(exc).__name__})
        response.phase1_observation = None
        failed = True
    if failed and isinstance(response, _CacheContexts):
        response.failed_reads.add("phase1_observation")
    return response


def _read_market_context(db: Session) -> dict | None:
    # A published run stores its frozen inputs in the linked manifest.
    context = RadarInputManifest.payload["inputs"]["market_context"]
    published = (
        select(context)
        .select_from(DailyRadarRun)
        .join(RadarRunInput, RadarRunInput.run_id == DailyRadarRun.id)
        .join(RadarInputManifest, RadarInputManifest.id == RadarRunInput.manifest_id)
        .where(DailyRadarRun.market == "TW", public_run_predicate(), context["market"].as_string().is_not(None))
        .order_by(DailyRadarRun.run_date.desc(), DailyRadarRun.id.desc())
        .limit(1)
    )
    with db.no_autoflush:
        stored = db.scalar(published)
        if isinstance(stored, dict):
            return stored
        prepared = DailyRadarPreparedRun
        return db.scalar(
            select(prepared.market_context)
            .where(
                prepared.market == "TW",
                ~exists().where(
                    DailyRadarRun.market == prepared.market,
                    DailyRadarRun.run_date == prepared.run_date,
                    DailyRadarRun.status == "invalidated",
                ),
                prepared.market_context.is_not(None),
                prepared.market_context["market"].as_string().is_not(None),
            )
            .order_by(prepared.run_date.desc(), prepared.id.desc()).limit(1)
        )


def _dated_prices(dates: list, closes: list) -> dict[str, float | None]:
    if len(dates) != len(closes):
        return {}
    prices = {}
    for day, value in zip(dates, closes):
        try:
            day = date.fromisoformat(day).isoformat()
        except (TypeError, ValueError):
            continue
        if day in prices:
            return {}
        price = _number_or_none(value)
        # Keep the date even when its price is missing. Dropping it would move
        # the endpoints backwards and silently report a different 20-day window.
        prices[day] = price if price is not None and math.isfinite(price) else None
    return prices


def _return_pct(end: Any, start: Any) -> float | None:
    start, end = _number_or_none(start), _number_or_none(end)
    if any(p is None or not math.isfinite(p) or p <= 0 for p in (start, end)):
        return None
    change = (end / start - 1) * 100
    return change if math.isfinite(change) else None


def _market_relative_strength(snapshot: dict, benchmark: dict) -> dict[str, Any]:
    result = dict.fromkeys((
        "stock_return_20d_pct", "benchmark_return_20d_pct", "relative_strength_20d_pct",
        "aligned_window_start", "aligned_window_end", "relative_strength_missing_reason",
    ))
    history = benchmark.get("price_history")
    if not isinstance(history, list) or not history:
        result["relative_strength_missing_reason"] = "benchmark_history_missing"
        return result
    rows = [row for row in history if isinstance(row, dict)]
    bench = _dated_prices([r.get("date") for r in rows], [r.get("close") for r in rows])
    stock = _dated_prices(snapshot.get("recent_close_dates") or [], snapshot.get("recent_closes") or [])
    dates = sorted(stock.keys() & bench.keys())
    if len(dates) < 21:
        result["relative_strength_missing_reason"] = "insufficient_aligned_dates"
        return result
    start, end = dates[-21], dates[-1]
    stock_return = _return_pct(stock[end], stock[start])
    bench_return = _return_pct(bench[end], bench[start])
    if stock_return is None or bench_return is None or not math.isfinite(stock_return - bench_return):
        result["relative_strength_missing_reason"] = "invalid_window_prices"
        return result
    result.update(
        stock_return_20d_pct=round(stock_return, 2),
        benchmark_return_20d_pct=round(bench_return, 2),
        relative_strength_20d_pct=round(stock_return - bench_return, 2),
        aligned_window_start=start, aligned_window_end=end,
    )
    return result


def _with_market_context(response: AnalyzeResponse, db: Session, *, symbol: str) -> AnalyzeResponse:
    response.market_context = None
    try:
        context = _read_optional_context(db, _read_market_context)
        market = context.get("market") if isinstance(context, dict) else None
        if not isinstance(market, dict) or not market:
            logger.warning("market_context_missing", extra={"symbol": symbol})
            return response
        projected = {key: market.get(key) for key in (
            "index_symbol", "data_date", "freshness", "regime", "close", "previous_close", "ma20",
            "ma60", "above_ma20", "above_ma60", "volatility_state", "market_risk_flags",
            "index_breadth_divergence",
        )}
        change = _return_pct(market.get("close"), market.get("previous_close"))
        projected["daily_change_pct"] = round(change, 2) if change is not None else None
        benchmark = context.get("benchmark")
        projected.update(_market_relative_strength(response.snapshot, benchmark if isinstance(benchmark, dict) else {}))
        response.market_context = projected
    except Exception as exc:
        logger.warning("market_context_read_failed", extra={"symbol": symbol, "error_type": type(exc).__name__})
        if isinstance(response, _CacheContexts):
            response.failed_reads.add("market_context")
    return response


def _with_analyze_response_contexts(
    response: AnalyzeResponse,
    db: Session,
    *,
    user_id: int,
    symbol: str,
) -> AnalyzeResponse:
    response = _with_price_limit_context(response, symbol=symbol)
    response = _with_shared_and_chip_context(
        response,
        db,
        symbol=symbol,
        consumer=SHARED_CONTEXT_CONSUMER_ANALYZE,
    )
    response = _with_phase1_observation(
        response,
        db,
        user_id=user_id,
        symbol=symbol,
    )
    response = _with_market_context(response, db, symbol=symbol)
    status = attach_local_signals(response, db, symbol=symbol, today=_today_taipei())
    if isinstance(response, _CacheContexts) and status == "read_failed":
        response.failed_reads.add("local_signals")
    return response


def _merge_analyze_contexts(response: AnalyzeResponse, contexts: AnalyzeResponse) -> AnalyzeResponse:
    response.snapshot = {**contexts.snapshot, **response.snapshot}
    response.shared_context = contexts.shared_context
    response.chip_stability_context = contexts.chip_stability_context
    response.phase1_observation = contexts.phase1_observation
    response.market_context = contexts.market_context
    response.local_signals = contexts.local_signals
    response.observation_conditions = dedupe_strings(
        [*response.observation_conditions, *contexts.observation_conditions]
    )
    response.discipline_triggers = dedupe_strings([*response.discipline_triggers, *contexts.discipline_triggers])
    return response


def _with_price_limit_context(response: AnalyzeResponse, *, symbol: str) -> AnalyzeResponse:
    snapshot = response.snapshot
    current_price = snapshot.get("current_price") if isinstance(snapshot, dict) else None
    if not isinstance(current_price, int | float) or isinstance(current_price, bool):
        return response
    price_limits = fetch_taiwan_price_limits_with_deadline(symbol)
    response.snapshot = {
        **snapshot,
        "market_current_price": price_limits.current_price,
        "market_quote_time": price_limits.quote_time,
        "market_trade_date": price_limits.trade_date,
        "market_day_open": price_limits.day_open,
        "market_day_high": price_limits.day_high,
        "market_day_low": price_limits.day_low,
        "market_current_price_source": (
            "twse_mis"
            if price_limits.current_price is not None
            else None
        ),
        "price_limit_status": price_limits.status,
        "price_limit_quote_price": price_limits.current_price,
        "limit_up_price": price_limits.limit_up_price,
        "limit_down_price": price_limits.limit_down_price,
    }
    return response


def _today_taipei() -> date:
    return today_taipei()


def _build_graph_singleton():
    return build_graph_singleton()


_graph = _build_graph_singleton()


def get_graph():
    return _graph


def _check_symbol_exists(symbol: str) -> None:
    """yfinance 輕量驗證：代號無效時拋 HTTP 404，避免執行完整資料流程。"""
    if not check_symbol_exists(symbol):
        raise HTTPException(status_code=404, detail=f"查詢目標不存在：{symbol}")




@router.post("/analyze", response_model=AnalyzeResponse)
def analyze(
    payload: AnalyzeRequest,
    graph=Depends(get_graph),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AnalyzeResponse:
    now_time = datetime.now(_TZ_TAIPEI).time()

    if payload.should_persist_result:
        cache = get_analysis_cache(db, payload.symbol, analysis_type="general")
        if cache:
            hit = _handle_cache_hit(cache, now_time)
            if hit:
                if hit.is_final:
                    _retry_general_analysis_calibration_capture_from_cache(db, cache)
                full = cache.full_result
                base = _build_response_from_cache(hit, payload.symbol, full_result=full)
                contexts = _CacheContexts(snapshot=dict(base.snapshot), is_final=hit.is_final)
                _with_analyze_response_contexts(contexts, db, user_id=current_user.id, symbol=payload.symbol)
                # The version gate already ran in _handle_cache_hit. Keep the original
                # shared cache and calibration replay intact across per-user observations.
                if isinstance(full, Mapping) and needs_risk_refresh(contexts, base, failed_reads=contexts.failed_reads):
                    refreshed = finalize_analysis(
                        {**base.model_dump(), "_strategy_flow": full.get("_strategy_flow") or full.get("institutional_flow")},
                        contexts, is_final=hit.is_final, from_cache=True, failed_reads=contexts.failed_reads,
                    )
                    base = AnalyzeResponse.model_validate({**refreshed, **_build_analyze_risk_language(refreshed)})
                return _merge_analyze_contexts(base, contexts)

    raw_cache = None
    if not payload.should_persist_result:
        raw_cache = get_recent_raw_data(db, payload.symbol, max_age_seconds=600)

    cached_snapshot = None
    cached_institutional = None
    cached_fundamental = None
    if raw_cache:
        logger.info(json.dumps({
            "event": "raw_data_cache_hit_10m",
            "symbol": payload.symbol,
            "fetched_at": str(raw_cache.fetched_at),
        }))
        cached_snapshot, cached_institutional, cached_fundamental = raw_cache_inputs(raw_cache)
    else:
        today = _today_taipei()
        if not has_local_taiwan_symbol(db, payload.symbol, today=today):
            _check_symbol_exists(payload.symbol)
        if now_time >= MARKET_CLOSE and cached_snapshot is None:
            local = build_official_taiwan_snapshot(db, payload.symbol, today=today)
            if local is not None:
                cached_snapshot = asdict(local)

    backfill_yesterday_indicators(db, payload.symbol)
    prev_context = load_yesterday_context(payload.symbol, db)

    initial_state = build_analyze_initial_state(
        payload,
        now_time=now_time,
        market_close=MARKET_CLOSE,
        prev_context=prev_context,
        cached_snapshot=cached_snapshot,
        cached_institutional=cached_institutional,
        cached_fundamental=cached_fundamental,
    )

    try:
        result: dict[str, Any] = invoke_graph(graph, initial_state)
    except Exception:
        logger.exception("analyze_graph_failed", extra={"symbol": payload.symbol})
        return AnalyzeResponse(
            errors=[
                AnalyzeResponse.ErrorDetail(
                    code="ANALYZE_RUNTIME_ERROR",
                    message="分析暫時無法完成，請稍後再試。",
                )
            ]
        )

    is_final = now_time >= MARKET_CLOSE
    snapshot = result.get("snapshot")
    contexts = _with_analyze_response_contexts(
        AnalyzeResponse(snapshot=snapshot if isinstance(snapshot, dict) else {}, is_final=is_final),
        db, user_id=current_user.id, symbol=payload.symbol,
    )
    result = finalize_analysis(result, contexts, is_final=is_final)
    _response = _build_response(result)
    _set_response_finality(_response, is_final=is_final)

    if payload.should_persist_result:
        cache_full_result = _response.model_dump()
        flow = result.get("institutional_flow")
        if isinstance(flow, Mapping) and not flow.get("error"):
            cache_full_result["_strategy_flow"] = {
                key: flow[key] for key in ("flow_label", "flow_strength", "dominant_buyer", "dominant_seller")
                if key in flow
            }
        calibration_replay_input: dict[str, Any] | None = None
        if is_final:
            calibration_replay_input = build_general_analysis_replay_input(result)
            cache_full_result[GENERAL_REPLAY_CACHE_KEY] = calibration_replay_input
        upsert_analysis_cache(
            db,
            {
                "symbol": payload.symbol,
                "analysis_type": "general",
                "signal_confidence": result.get("signal_confidence"),
                "action_tag": result.get("action_plan_tag"),
                "recommended_action": result.get("recommended_action"),
                "indicators": _extract_indicators(result, is_final=is_final),
                "final_verdict": result.get("analysis"),
                "is_final": is_final,
                "full_result": cache_full_result,
            },
        )
        if is_final:
            try:
                capture_general_analysis_calibration_sample(
                    db,
                    symbol=payload.symbol,
                    record_date=_today_taipei(),
                    result=result,
                    is_final=True,
                    replay_input=calibration_replay_input,
                )
                db.commit()
            except Exception:
                db.rollback()
                logger.exception(
                    "Failed to capture general-analysis calibration sample for %s",
                    payload.symbol,
                )

    if not raw_cache:
        fetch_and_store_raw_data(
            db,
            payload.symbol,
            technical=result.get("snapshot"),
            institutional=result.get("institutional_flow"),
            fundamental=result.get("fundamental_data"),
            raw_data_is_final=is_final,
        )

    # The cache is shared by symbol. Keep per-request observations and quotes out of it.
    return _merge_analyze_contexts(_response, contexts)
