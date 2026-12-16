from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date
from dataclasses import asdict as _asdict, is_dataclass
from typing import Any

from ai_stock_sentinel.analysis.metrics import (
    bollinger_bands as _bollinger_bands,
    ma as _ma,
    macd as _macd,
)
from ai_stock_sentinel.config import STRATEGY_VERSION
from ai_stock_sentinel.analysis.schemas import (
    AnalyzeResponse,
    CachedAnalyzeResponse,
    TechnicalIndicators,
)
from ai_stock_sentinel.technical.profile import (
    INDICATOR_COMPARISON_FIELDS,
    TECHNICAL_LAYER_VERSION,
    build_technical_profile_from_snapshot,
    project_technical_profile_without_composite_judgments,
)


def _chart_bars(snapshot: dict) -> list[dict[str, Any]] | None:
    """Keep the original row indices intact, even when one candle is incomplete."""
    dates = snapshot.get("recent_close_dates") or []
    closes = snapshot.get("recent_closes") or []
    if not dates or len(dates) != len(closes):
        return None

    def aligned(field: str, *, require_dates: bool = False) -> list:
        values = snapshot.get(f"recent_{field}s") or []
        field_dates = snapshot.get(f"recent_{field}_dates")
        if len(values) != len(dates) or ((require_dates or field_dates) and field_dates != dates):
            return []
        return values

    highs, lows = aligned("high"), aligned("low")
    if not highs or not lows:
        return None
    opens = aligned("open", require_dates=True)
    volumes = aligned("volume")
    bars = {}
    for i, day in enumerate(dates):
        if not isinstance(day, str):
            continue
        try:
            if day != date.fromisoformat(day).isoformat():
                continue
        except ValueError:
            continue
        high, low, close = map(_flow_number, (highs[i], lows[i], closes[i]))
        if high is None or low is None or close is None or not 0 < low <= close <= high:
            continue
        open_price = _flow_number(opens[i]) if opens else None
        volume = _flow_number(volumes[i]) if volumes else None
        bars[day] = {
            "date": day, "close": float(close), "high": float(high), "low": float(low),
            "open": float(open_price) if open_price is not None and low <= open_price <= high else None,
            "volume": float(volume) if volume is not None and volume >= 0 else None,
        }
    return [bars[day] for day in sorted(bars)[-120:]] or None


def _technical_indicators(snapshot: dict, payload: dict) -> TechnicalIndicators:
    return TechnicalIndicators.model_validate({**payload["technical_indicators"], "chart_bars": _chart_bars(snapshot)})


def compute_technical_indicators(snapshot: dict) -> TechnicalIndicators | None:
    payload = build_technical_profile_from_snapshot(snapshot)
    if not payload:
        return None
    return _technical_indicators(snapshot, payload)


def compute_technical_profile(snapshot: dict, *, is_final: bool = True) -> dict[str, Any] | None:
    payload = build_technical_profile_from_snapshot(snapshot, is_final=is_final)
    if not payload:
        return None
    profile = payload.get("technical_profile")
    return profile if isinstance(profile, dict) else None


def extract_indicators(result: dict, *, is_final: bool) -> dict:
    snapshot = result.get("snapshot") or {}
    inst = result.get("institutional_flow") or {}
    action_plan = result.get("action_plan") or {}
    cleaned_news = result.get("cleaned_news") or {}

    recent_closes = snapshot.get("recent_closes") or []
    closes = [float(v) for v in recent_closes if v is not None]
    highs = [float(v) for v in (snapshot.get("recent_highs") or []) if v is not None]
    lows = [float(v) for v in (snapshot.get("recent_lows") or []) if v is not None]
    technical_payload = build_technical_profile_from_snapshot(
        snapshot,
        is_final=is_final,
    )
    canonical_indicators = technical_payload.get("technical_indicators", {}) if technical_payload else {}
    bb = _bollinger_bands(closes) if closes else None
    macd_data = _macd(closes) if closes else None
    aligned_hilo = len(highs) == len(closes) and len(lows) == len(closes)
    bollinger_position = compute_bollinger_position(bb, snapshot.get("current_price")) if bb else None
    high_source = highs if aligned_hilo else closes
    low_source = lows if aligned_hilo else closes

    indicators = {
        **{field: canonical_indicators.get(field) for field in INDICATOR_COMPARISON_FIELDS},
        "ma5": _ma(closes, 5),
        "ma20": _ma(closes, 20),
        "ma60": _ma(closes, 60),
        "high_20d": max(high_source[-20:]) if len(high_source) >= 20 else None,
        "low_20d": min(low_source[-20:]) if len(low_source) >= 20 else None,
        "prior_high_20d": canonical_indicators.get("prior_high_20d"),
        "prior_low_20d": canonical_indicators.get("prior_low_20d"),
        "high_60d": max(high_source[-60:]) if len(high_source) >= 60 else None,
        "low_60d": min(low_source[-60:]) if len(low_source) >= 60 else None,
        "rsi_14": result.get("rsi14"),
        "close_price": snapshot.get("current_price"),
        "volume_ratio": canonical_indicators.get("volume_ratio"),
        "avg_volume_20": canonical_indicators.get("avg_volume_20"),
        "avg_volume_60": canonical_indicators.get("avg_volume_60"),
        "strategy_type": result.get("strategy_type"),
        "conviction_level": action_plan.get("conviction_level"),
        "sentiment_label": cleaned_news.get("sentiment_label"),
        "flow_label": inst.get("flow_label") if not inst.get("error") else None,
        "technical_signal": result.get("technical_signal"),
        "bollinger_mid": bb["bollinger_mid"] if bb else None,
        "bollinger_upper": bb["bollinger_upper"] if bb else None,
        "bollinger_lower": bb["bollinger_lower"] if bb else None,
        "bollinger_position": bollinger_position,
        "macd_line": macd_data["macd_line"] if macd_data else None,
        "macd_signal": macd_data["macd_signal"] if macd_data else None,
        "macd_hist": macd_data["macd_hist"] if macd_data else None,
        "macd_hist_pct": canonical_indicators.get("macd_hist_pct"),
        "macd_bias": macd_data["macd_bias"] if macd_data else None,
        "kd_k": canonical_indicators.get("kd_k"),
        "kd_d": canonical_indicators.get("kd_d"),
        "kd_signal": canonical_indicators.get("kd_signal"),
        "kd_zone": canonical_indicators.get("kd_zone"),
        "adx": canonical_indicators.get("adx"),
        "adx_trend_strength": canonical_indicators.get("adx_trend_strength"),
        "adx_trend_direction": canonical_indicators.get("adx_trend_direction"),
        "obv": canonical_indicators.get("obv"),
        "obv_signal": canonical_indicators.get("obv_signal"),
        "obv_trend_20d": canonical_indicators.get("obv_trend_20d"),
        "obv_trend_mid_long": canonical_indicators.get("obv_trend_mid_long"),
        "obv_trend_mid_long_window": canonical_indicators.get("obv_trend_mid_long_window"),
        "atr": canonical_indicators.get("atr"),
        "atr_pct": canonical_indicators.get("atr_pct"),
        "volatility_level": canonical_indicators.get("volatility_level"),
        "mfi": canonical_indicators.get("mfi"),
        "mfi_signal": canonical_indicators.get("mfi_signal"),
        "donchian_upper": canonical_indicators.get("donchian_upper"),
        "donchian_lower": canonical_indicators.get("donchian_lower"),
        "donchian_mid": canonical_indicators.get("donchian_mid"),
        "donchian_width_pct": canonical_indicators.get("donchian_width_pct"),
        "donchian_position": canonical_indicators.get("donchian_position"),
        "ma20_slope_pct_5d": canonical_indicators.get("ma20_slope_pct_5d"),
        "ma60_slope_pct_10d": canonical_indicators.get("ma60_slope_pct_10d"),
        "macd_hist_slope_pct_3d": canonical_indicators.get("macd_hist_slope_pct_3d"),
        "macd_hist_trend": canonical_indicators.get("macd_hist_trend"),
        "atr_pct_percentile_60d": canonical_indicators.get("atr_pct_percentile_60d"),
        "bollinger_bandwidth_percentile_60d": canonical_indicators.get("bollinger_bandwidth_percentile_60d"),
        "institutional": {
            "foreign_net": inst.get("foreign_net"),
            "trust_net": inst.get("trust_net"),
            "dealer_net": inst.get("dealer_net"),
            "three_party_net": inst.get("three_party_net"),
            "consecutive_buy_days": inst.get("consecutive_buy_days"),
            "consecutive_sell_days": inst.get("consecutive_sell_days"),
            "dominant_buyer": inst.get("dominant_buyer"),
            "dominant_seller": inst.get("dominant_seller"),
            "flow_strength": inst.get("flow_strength"),
            "margin_delta": inst.get("margin_delta"),
            "margin_balance_delta_pct": inst.get("margin_balance_delta_pct"),
            "short_delta": inst.get("short_delta"),
            "short_balance_delta_pct": inst.get("short_balance_delta_pct"),
            "securities_lending_delta": inst.get("securities_lending_delta"),
            "securities_lending_volume": inst.get("securities_lending_volume"),
            "foreign_holding_ratio": inst.get("foreign_holding_ratio"),
            "foreign_holding_ratio_delta_pct": inst.get("foreign_holding_ratio_delta_pct"),
            "major_holder_ratio": inst.get("major_holder_ratio"),
            "major_holder_ratio_delta_pct": inst.get("major_holder_ratio_delta_pct"),
            "retail_holder_ratio_delta_pct": inst.get("retail_holder_ratio_delta_pct"),
        } if not inst.get("error") else None,
    }
    return indicators


def build_response_from_cache(
    hit: CachedAnalyzeResponse,
    symbol: str,
    *,
    full_result: dict | None = None,
    symbol_name_resolver: Callable[[str], str | None] | None = None,
) -> AnalyzeResponse:
    if full_result:
        try:
            resp = AnalyzeResponse.model_validate(full_result)
            resp.institutional_flow = _build_public_institutional_flow(resp.institutional_flow)
            resp.is_final = hit.is_final
            resp.intraday_disclaimer = hit.intraday_disclaimer
            resp.strategy_version = hit.strategy_version
            snapshot = dict(resp.snapshot or {})
            _hydrate_cached_technical_payload(resp, snapshot=snapshot, is_final=hit.is_final)
            resp.symbol_name = display_symbol_name(
                symbol,
                resp.symbol_name or snapshot.get("name"),
                symbol_name_resolver=symbol_name_resolver,
            )
            if resp.symbol_name:
                resp.snapshot = {**snapshot, "name": resp.symbol_name}
            _clear_retired_llm_fields(resp)
            return resp
        except Exception:
            pass
    symbol_name = display_symbol_name(symbol, symbol_name_resolver=symbol_name_resolver)
    return AnalyzeResponse(
        snapshot={"symbol": symbol, "name": symbol_name} if symbol_name else {"symbol": symbol},
        symbol_name=symbol_name,
        analysis="",
        signal_confidence=int(hit.signal_confidence) if hit.signal_confidence is not None else None,
        action_plan_tag=hit.action_tag,
        is_final=hit.is_final,
        intraday_disclaimer=hit.intraday_disclaimer,
        strategy_version=hit.strategy_version,
    )


def _clear_retired_llm_fields(response: AnalyzeResponse) -> None:
    """Prevent historical LLM payloads from re-entering the active API contract."""
    response.analysis = ""
    response.analysis_detail = None
    response.cleaned_news = None
    response.cleaned_news_quality = None
    response.news_display = None
    response.news_display_items = []
    response.sentiment_label = None


def _hydrate_cached_technical_payload(
    response: AnalyzeResponse,
    *,
    snapshot: dict[str, Any],
    is_final: bool,
) -> None:
    response.technical_profile = project_technical_profile_without_composite_judgments(
        response.technical_profile
    )
    payload = build_technical_profile_from_snapshot(snapshot, is_final=is_final)
    if payload:
        computed_indicators = _technical_indicators(snapshot, payload)
        cached_profile_version = (
            response.technical_profile.get("version")
            if isinstance(response.technical_profile, dict)
            else None
        )
        if response.technical_indicators is None or cached_profile_version != TECHNICAL_LAYER_VERSION:
            response.technical_indicators = computed_indicators
        else:
            # 快取的現值也一起更新，避免新前值與舊累積起點混用。
            for field in (
                *INDICATOR_COMPARISON_FIELDS,
                "rsi14", "bias20", "return_5d_pct", "return_10d_pct", "return_20d_pct", "return_60d_pct",
                "distance_to_prior_low_20d_pct", "distance_to_prior_low_20d_atr", "distance_to_prior_high_20d_pct",
                "range_position_60d_pct", "distance_to_high_60d_pct", "recent_ohlcv", "chart_bars",
                "donchian_upper", "donchian_lower", "donchian_mid", "donchian_width_pct", "donchian_position",
                "prior_high_20d", "prior_low_20d",
                "macd_line", "macd_signal", "macd_hist", "macd_hist_pct", "macd_bias",
                "macd_hist_slope_pct_3d", "macd_hist_trend",
                "obv", "obv_signal", "obv_trend_20d", "obv_trend_mid_long", "obv_trend_mid_long_window",
            ):
                setattr(response.technical_indicators, field, getattr(computed_indicators, field))
            response.technical_indicators.avg_volume_20 = computed_indicators.avg_volume_20
            response.technical_indicators.avg_volume_60 = computed_indicators.avg_volume_60
        computed_profile = payload.get("technical_profile")
        if (
            (response.technical_profile is None or cached_profile_version != TECHNICAL_LAYER_VERSION)
            and isinstance(computed_profile, dict)
        ):
            response.technical_profile = computed_profile
        elif isinstance(response.technical_profile, dict) and isinstance(computed_profile, dict):
            display_only = response.technical_profile.setdefault("display_only", {})
            computed_display_only = computed_profile.get("display_only")
            if isinstance(display_only, dict) and isinstance(computed_display_only, dict):
                display_only["avg_volume_20"] = computed_display_only.get("avg_volume_20")
                display_only["avg_volume_60"] = computed_display_only.get("avg_volume_60")
            data_quality = response.technical_profile.get("data_quality")
            computed_data_quality = computed_profile.get("data_quality")
            if isinstance(data_quality, dict) and isinstance(computed_data_quality, dict):
                missing_fields = data_quality.get("missing_fields")
                computed_missing_fields = computed_data_quality.get("missing_fields")
                if isinstance(missing_fields, list) and isinstance(computed_missing_fields, list):
                    updated_missing_fields = [
                        field
                        for field in missing_fields
                        if field not in {"avg_volume_20", "avg_volume_60"}
                    ]
                    updated_missing_fields.extend(
                        field
                        for field in ("avg_volume_20", "avg_volume_60")
                        if field in computed_missing_fields
                    )
                    data_quality["missing_fields"] = sorted(set(updated_missing_fields))
    _set_profile_finality(response.technical_profile, is_final=is_final)


def _set_profile_finality(profile: dict[str, Any] | None, *, is_final: bool) -> None:
    if not isinstance(profile, dict):
        return
    data_quality = profile.get("data_quality")
    if isinstance(data_quality, dict):
        data_quality["is_final"] = is_final


def display_symbol_name(
    symbol: str,
    name: Any | None = None,
    *,
    symbol_name_resolver: Callable[[str], str | None] | None = None,
) -> str | None:
    normalized_symbol = str(symbol or "").strip()
    normalized_name = str(name or "").strip()
    if normalized_name and normalized_name.upper() != normalized_symbol.upper():
        return normalized_name
    resolved_name = symbol_name_resolver(normalized_symbol) if symbol_name_resolver else None
    return resolved_name or normalized_name or None


def _dated_flow_rows(flow: dict[str, Any]) -> list[dict[str, Any]]:
    rows = flow.get("daily_flows")
    if not isinstance(rows, (list, tuple)):
        return []
    by_date = {}
    for row in rows:
        if not isinstance(row, dict):
            return []
        day = row.get("date") or row.get("data_date")
        try:
            day = date.fromisoformat(day).isoformat()
        except (TypeError, ValueError):
            return []
        if day in by_date:
            return []
        by_date[day] = {**row, "date": day}
    ordered = [by_date[day] for day in sorted(by_date, reverse=True)]
    if ordered and flow.get("data_date") and flow["data_date"] != ordered[0]["date"]:
        return []
    return ordered


def _flow_number(value: Any) -> float | int | None:
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _buy_streak(values: list[float | int | None]) -> int | None:
    for days, value in enumerate(values):
        if value is None:
            return None
        if value <= 0:
            return days
    return len(values) if values else None


def _build_public_institutional_flow(flow: dict[str, Any] | None) -> dict[str, Any] | None:
    if not flow or "error" in flow:
        return None
    rows = _dated_flow_rows(flow)
    provider = flow.get("source_provider") or flow.get("provider")
    # FinMind converts shares to lots. The OpenAPI adapters pass through raw
    # fields without unit metadata, so only use an explicitly supplied unit there.
    unit = flow.get("unit") or ("lots" if provider == "FinMind" else None)
    public = {
        "provider": provider, "unit": unit, "period_days": flow.get("period_days"),
        "data_date": flow.get("data_date") or (rows[0]["date"] if rows else None),
        "flow_label": flow.get("flow_label"),
    }
    numbers = {key: _flow_number(flow.get(key)) for key in (
        "consecutive_buy_days", "consecutive_sell_days", "margin_delta", "margin_balance_delta_pct",
        "short_delta", "short_balance_delta_pct", "securities_lending_delta",
    )}
    for actor in ("foreign", "trust", "dealer", "three_party"):
        key = f"{actor}_net"
        total = _flow_number(flow.get(key))
        if total is None:
            total = _flow_number(flow.get(f"{key}_cumulative"))
        numbers[key] = total
        values = [_flow_number(row.get(key)) for row in rows]
        for period in (1, 5):
            field = f"{key}_{period}d"
            net = _flow_number(flow.get(field))
            window = values[:period]
            if net is None and len(window) == period and all(v is not None for v in window):
                net = _flow_number(sum(window))
            if net is None and not rows and period == 1 and flow.get("period_days") == 1:
                net = total
            numbers[field] = net
        if actor in ("foreign", "trust"):
            field = f"{actor}_consecutive_buy_days"
            days = _flow_number(flow.get(field))
            numbers[field] = days if days is not None else _buy_streak(values)
    return {**public, **numbers} if any(v is not None for v in numbers.values()) else None


def build_response(
    result: dict[str, Any],
    *,
    symbol_name_resolver: Callable[[str], str | None] | None = None,
) -> AnalyzeResponse:
    snapshot = result.get("snapshot")
    analysis = result.get("analysis")
    raw_detail = result.get("analysis_detail")
    analysis_detail: dict[str, Any] | None = None
    if raw_detail is not None:
        if is_dataclass(raw_detail) and not isinstance(raw_detail, type):
            analysis_detail = _asdict(raw_detail)
        elif isinstance(raw_detail, dict):
            analysis_detail = raw_detail
    response_errors: list[AnalyzeResponse.ErrorDetail] = [
        AnalyzeResponse.ErrorDetail(code=e["code"], message=e["message"])
        for e in result.get("errors", [])
    ]

    if not isinstance(snapshot, dict):
        response_errors.append(
            AnalyzeResponse.ErrorDetail(
                code="MISSING_SNAPSHOT",
                message="Graph result missing valid snapshot payload.",
            )
        )
        snapshot = {}
    snapshot_symbol = str(snapshot.get("symbol") or "").strip()
    symbol_name = display_symbol_name(
        snapshot_symbol,
        snapshot.get("name"),
        symbol_name_resolver=symbol_name_resolver,
    ) if snapshot_symbol else str(snapshot.get("name") or "").strip() or None
    if symbol_name:
        snapshot = {**snapshot, "name": symbol_name}

    if not isinstance(analysis, str):
        analysis = ""

    inst_flow = result.get("institutional_flow")
    institutional_flow_label: str | None = None
    if inst_flow and not inst_flow.get("error"):
        institutional_flow_label = inst_flow.get("flow_label")

    sentiment_label: str | None = (
        result.get("cleaned_news", {}).get("sentiment_label")
        if result.get("cleaned_news") else None
    )

    action_plan: dict[str, Any] | None = result.get("action_plan")

    data_sources: list[str] = []
    if result.get("raw_news_items"):
        data_sources.append("google-news-rss")
    if result.get("snapshot"):
        data_sources.append("official_taiwan_bars" if snapshot.get("history_source") == "official_adjusted_bars"
                            else "yfinance")
    institutional_flow = result.get("institutional_flow")
    if institutional_flow and not institutional_flow.get("error"):
        data_sources.append(institutional_flow.get("provider", "institutional-api"))
    fundamental_data = result.get("fundamental_data")
    if fundamental_data and not fundamental_data.get("error"):
        data_sources.extend(_fundamental_data_sources(fundamental_data))

    technical_payload = build_technical_profile_from_snapshot(
        snapshot if isinstance(snapshot, dict) else {},
        is_final=bool(result.get("is_final", True)),
    )
    technical_indicators = (
        _technical_indicators(snapshot, technical_payload)
        if technical_payload
        else None
    )
    technical_profile = (
        technical_payload.get("technical_profile")
        if technical_payload and isinstance(technical_payload.get("technical_profile"), dict)
        else None
    )
    analyze_risk_language = build_analyze_risk_language(result)

    return AnalyzeResponse(
        snapshot=snapshot,
        symbol_name=symbol_name,
        analysis=analysis,
        analysis_detail=analysis_detail,
        cleaned_news=result.get("cleaned_news"),
        cleaned_news_quality=result.get("cleaned_news_quality"),
        news_display=result.get("news_display"),
        news_display_items=result.get("news_display_items") or [],
        confidence_score=result.get("confidence_score"),
        cross_validation_note=result.get("cross_validation_note"),
        strategy_type=result.get("strategy_type"),
        entry_zone=result.get("entry_zone"),
        stop_loss=result.get("stop_loss"),
        holding_period=result.get("holding_period"),
        data_confidence=result.get("data_confidence"),
        signal_confidence=result.get("signal_confidence"),
        action_plan_tag=result.get("action_plan_tag"),
        institutional_flow_label=institutional_flow_label,
        institutional_flow=_build_public_institutional_flow(inst_flow),
        sentiment_label=sentiment_label,
        action_plan=action_plan,
        position_risk_plan=result.get("position_risk_plan"),
        red_flags=result.get("red_flags") or [],
        risk_state=analyze_risk_language["risk_state"],
        risk_state_label=analyze_risk_language["risk_state_label"],
        discipline_triggers=analyze_risk_language["discipline_triggers"],
        observation_conditions=analyze_risk_language["observation_conditions"],
        risk_control_reference=analyze_risk_language["risk_control_reference"],
        command_language_deprecated=analyze_risk_language["command_language_deprecated"],
        data_sources=data_sources,
        fundamental_data=result.get("fundamental_data"),
        technical_indicators=technical_indicators,
        technical_profile=technical_profile,
        errors=response_errors,
        strategy_version=STRATEGY_VERSION,
    )


def _fundamental_data_sources(fundamental_data: dict[str, Any]) -> list[str]:
    provider = str(fundamental_data.get("source_provider") or "")
    if provider == "FinMindFundamental":
        return ["finmind-fundamental"]
    if provider == "OfficialCachedFundamental":
        return ["official-cached-fundamental"]
    if provider == "OfficialCachedFundamental+FinMindFundamental":
        return ["official-cached-fundamental", "finmind-fundamental"]
    return ["fundamental"]


def compute_bollinger_position(bb: dict, close_price: float | None) -> str | None:
    upper = bb["bollinger_upper"]
    lower = bb["bollinger_lower"]
    if not (upper and lower and close_price):
        return None
    band_range = upper - lower
    if band_range <= 0:
        return "flat"
    if close_price >= upper * 0.99:
        return "near_upper"
    if close_price <= lower * 1.01:
        return "near_lower"
    if close_price >= (lower + band_range * 0.5):
        return "above_mid"
    return "below_mid"


def build_analyze_risk_language(result: dict[str, Any]) -> dict[str, Any]:
    action_plan = result.get("action_plan") if isinstance(result.get("action_plan"), dict) else {}
    action_plan_tag = str(result.get("action_plan_tag") or "")
    risk_state_map = {
        "opportunity": ("setup_observation", "可觀察 setup"),
        "overheated": ("risk_elevated", "追蹤風險升高"),
        "neutral": ("neutral", "等待條件明確"),
    }
    risk_state, risk_state_label = risk_state_map.get(action_plan_tag, ("unknown", "狀態未明"))
    if any(flag.get("severity") == "veto" for flag in result.get("red_flags") or []):
        risk_state, risk_state_label = "risk_elevated", "排雷紅燈觀望"
    observation_conditions = as_string_list(action_plan.get("thesis_points"))
    observation_conditions.extend(as_string_list(action_plan.get("upgrade_triggers")))
    discipline_triggers = as_string_list(action_plan.get("invalidation_conditions"))
    discipline_triggers.extend(as_string_list(action_plan.get("downgrade_triggers")))
    risk_control_reference = None
    if action_plan.get("defense_line") or result.get("stop_loss"):
        risk_control_reference = {
            "reference": action_plan.get("defense_line") or result.get("stop_loss"),
            "reference_type": "setup_risk_control_reference",
        }
    return {
        "risk_state": risk_state,
        "risk_state_label": risk_state_label,
        "observation_conditions": dedupe_strings(observation_conditions),
        "discipline_triggers": dedupe_strings(discipline_triggers),
        "risk_control_reference": risk_control_reference,
        "command_language_deprecated": {
            "entry_zone": result.get("entry_zone"),
            "stop_loss": result.get("stop_loss"),
            "action_plan_action": action_plan.get("action"),
            "target_zone": action_plan.get("target_zone"),
            "suggested_position_size": action_plan.get("suggested_position_size"),
        },
    }


def as_string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item]
    return []


def dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped
