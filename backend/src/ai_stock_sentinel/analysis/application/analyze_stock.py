from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import time
from typing import Any

from ai_stock_sentinel.analysis.schemas import AnalyzeRequest, AnalyzeResponse
from ai_stock_sentinel.analysis.strategy_generator import EVENT_FLAG_PENALTIES, evaluate_red_flags
from ai_stock_sentinel.graph.nodes import preprocess_node, score_node, strategy_node
from ai_stock_sentinel.graph.state import GraphState


def raw_cache_inputs(raw_cache: Any) -> tuple[dict | None, dict | None, dict | None]:
    return raw_cache.technical, raw_cache.institutional, raw_cache.fundamental


def _risk_sources(plan: dict | None, flags: list[dict]) -> set[str]:
    sources = set()
    if (plan or {}).get("stop_loss_basis") == "avwap":
        sources.update(("local_signals", "phase1_observation"))
    for flag in flags:
        if flag.get("code") == "market_breadth_or_risk_off":
            sources.add("market_context")
        elif flag.get("code") in {
            "loss_making", "non_operating_earnings_reliance", "revenue_severe_contraction",
            "active_etf_sync_sell", "major_holder_drop_lending_high", "expensive_valuation_overheated",
            *EVENT_FLAG_PENALTIES,
        }:
            sources.add("local_signals")
    return sources


def needs_risk_refresh(
    contexts: AnalyzeResponse, cached: AnalyzeResponse | None = None, *, failed_reads: Collection[str] = (),
) -> bool:
    if cached is not None:
        sources = _risk_sources(cached.position_risk_plan, cached.red_flags)
        # Even a partial cache can retain its decision and report a read failure.
        if not sources.isdisjoint(failed_reads):
            return True
        if not cached.snapshot.get("recent_closes"):
            return ((contexts.local_signals or {}).get("event_risk") or {}).get("is_disposal") is True
        if sources:  # A vanished veto or expired support must also be re-evaluated.
            return True
    phase = contexts.phase1_observation or {}
    return bool(contexts.local_signals or contexts.market_context
                or (phase.get("freshness") == "fresh" and phase.get("anchors")))


def finalize_analysis(
    result: dict[str, Any], contexts: AnalyzeResponse, *, is_final: bool, from_cache: bool = False,
    failed_reads: Collection[str] = (),
) -> dict[str, Any]:
    """Re-evaluate only deterministic nodes against the current request's evidence."""
    final = {**result, "is_final": is_final}
    if not from_cache and not needs_risk_refresh(contexts, failed_reads=failed_reads):
        return final
    if not from_cache and "position_risk_plan" not in final and "technical_profile" not in final:
        final = {**preprocess_node(final), **final}
    state = {
        **final, "local_signals": contexts.local_signals, "market_context": contexts.market_context,
        "phase1_observation": contexts.phase1_observation,
    }
    if from_cache:
        plan = result.get("position_risk_plan") or {}
        flags = result.get("red_flags") or []
        unavailable = not _risk_sources(plan, flags).isdisjoint(failed_reads)
        if unavailable:
            source = "本地排雷" if "local_signals" in failed_reads else "市場風險或支撐"
            contexts.discipline_triggers.append(f"{source}資料暫時無法更新，維持既有風險防守狀態")
        if unavailable or not (result.get("snapshot") or {}).get("recent_closes"):
            # Without the original inputs, tighten the cached decision only for a new veto.
            if "local_signals" in failed_reads or any(flag.get("severity") == "veto" for flag in flags):
                return final
            local = contexts.local_signals or {}
            vetoes, penalty = evaluate_red_flags(
                local_signals={"fundamental": local.get("fundamental"), "event_risk": local.get("event_risk")},
                market_context={}, fundamental_data={},
                bias=None, stop_loss_basis=None,
            )
            if not any(flag["severity"] == "veto" for flag in vetoes):
                return final
            # Replace event warnings from the earlier observation. A new disposal
            # supersedes attention, and a repeated forecast must only count once.
            penalty -= sum(EVENT_FLAG_PENALTIES.get(flag.get("code"), 0) for flag in flags)
            flags = [flag for flag in flags if flag.get("code") not in EVENT_FLAG_PENALTIES]
            return _apply_new_veto(final, state, plan, flags + vetoes, penalty)

        # The public response omits RSI/ATR graph inputs and projects institutional data.
        # Restore these only in the scoring state, never in the public response.
        state.update(preprocess_node(state))
        flow = result.get("_strategy_flow")
        if isinstance(flow, Mapping):
            state["institutional_flow"] = dict(flow)
        elif not state.get("institutional_flow") and result.get("institutional_flow_label"):
            state["institutional_flow"] = {"flow_label": result["institutional_flow_label"]}
    scores = score_node(state)
    return {**final, **scores, **strategy_node({**state, **scores})}


def _apply_new_veto(final: dict, state: dict, plan: dict, flags: list[dict], penalty: int) -> dict:
    """Tighten the cached decision without reconstructing unavailable inputs from flag codes."""
    previous = plan.get("red_flag_penalty", 0)
    total = max(-35, previous + penalty)
    score = final.get("signal_confidence")
    if score is not None:
        score = max(0, score + total - previous)
    strategy = strategy_node({**state, **preprocess_node(state), "confidence_score": score})
    position = strategy["position_risk_plan"]
    for key in ("entry_low", "entry_high", "chase_limit_price", "stop_loss_price", "stop_loss_basis", "stop_distance_pct"):
        if key in plan:
            position[key] = plan[key]
    position.update(red_flags=flags, red_flag_penalty=total)
    strategy["action_plan"].update(position, target_zone=final.get("entry_zone"), defense_line=final.get("stop_loss"))
    return {
        **final, **strategy, "red_flags": flags, "red_flag_penalty": total,
        "signal_confidence": score, "confidence_score": score,
        "cross_validation_note": f"排雷訊號扣 {abs(total)} 分，請留意風險警示",
        "entry_zone": final.get("entry_zone"), "stop_loss": final.get("stop_loss"),
    }


def build_analyze_initial_state(
    payload: AnalyzeRequest,
    *,
    now_time: time,
    market_close: time,
    prev_context: dict | None,
    cached_snapshot: dict | None = None,
    cached_institutional: dict | None = None,
    cached_fundamental: dict | None = None,
) -> GraphState:
    return {
        "symbol": payload.symbol,
        "snapshot": cached_snapshot,
        "analysis": None,
        "data_sufficient": False,
        "retry_count": 0,
        "errors": [],
        "requires_news_refresh": False,
        "requires_fundamental_update": False,
        "institutional_flow": cached_institutional,
        "strategy_type": None,
        "entry_zone": None,
        "stop_loss": None,
        "holding_period": None,
        "confidence_score": None,
        "cross_validation_note": None,
        "data_confidence": None,
        "signal_confidence": None,
        "high_20d": None,
        "low_20d": None,
        "support_20d": None,
        "resistance_20d": None,
        "rsi14": None,
        "action_plan_tag": None,
        "action_plan": None,
        "fundamental_data": cached_fundamental,
        "prev_context": prev_context,
        "is_final": now_time >= market_close,
    }
