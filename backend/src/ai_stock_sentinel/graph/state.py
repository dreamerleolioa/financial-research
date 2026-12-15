from __future__ import annotations

from typing import Any, NotRequired, TypedDict

class _MarketDataStateFields(TypedDict, total=False):
    """市場數據與技術分析欄位"""
    snapshot: dict[str, Any] | None
    institutional_flow: dict[str, Any] | None
    fundamental_data: dict[str, Any] | None
    technical_profile: dict[str, Any] | None
    high_20d: float | None
    low_20d: float | None
    support_20d: float | None
    resistance_20d: float | None
    rsi14: float | None
    ma5: float | None
    ma20: float | None
    ma60: float | None


class _AnalysisStateFields(TypedDict, total=False):
    """確定性分析結果與相容欄位"""
    analysis: str | None
    confidence_score: int | None
    cross_validation_note: str | None
    signal_confidence: int | None
    data_confidence: int | None
    technical_signal: str | None
    strategy_type: str | None
    entry_zone: str | None
    stop_loss: str | None
    holding_period: str | None
    action_plan_tag: str | None
    action_plan: dict[str, Any] | None


# ── 實際 LangGraph 使用的狀態（平鋪，維持向後相容） ─────────────────────

class GraphState(TypedDict):
    # 基本控制欄位
    symbol: str
    data_sufficient: bool
    retry_count: int
    errors: list[dict[str, str]]
    requires_news_refresh: bool
    requires_fundamental_update: bool

    # 市場數據（參見 _MarketDataStateFields）
    local_signals: NotRequired[dict[str, Any] | None]
    market_context: NotRequired[dict[str, Any] | None]
    phase1_observation: NotRequired[dict[str, Any] | None]
    prior_low_20d: NotRequired[float | None]
    atr_data: NotRequired[dict[str, Any] | None]
    snapshot: dict[str, Any] | None
    institutional_flow: dict[str, Any] | None
    fundamental_data: dict[str, Any] | None
    technical_profile: dict[str, Any] | None
    high_20d: float | None
    low_20d: float | None
    support_20d: float | None
    resistance_20d: float | None
    rsi14: float | None
    ma5: float | None
    ma20: float | None
    ma60: float | None

    # 分析結果（參見 _AnalysisStateFields）
    red_flag_penalty: NotRequired[int]
    news_dimension_enabled: NotRequired[bool]
    red_flags: NotRequired[list[dict[str, Any]]]
    position_risk_plan: NotRequired[dict[str, Any] | None]
    analysis: str | None
    confidence_score: int | None
    cross_validation_note: str | None
    signal_confidence: int | None
    data_confidence: int | None
    technical_signal: str | None
    strategy_type: str | None
    entry_zone: str | None
    stop_loss: str | None
    holding_period: str | None
    action_plan_tag: str | None
    action_plan: dict[str, Any] | None

    # --- History Context (from stock_analysis_cache) ---
    prev_context: dict[str, Any] | None   # load_yesterday_context() 的回傳值

    # 分析時間戳記 — 由 API 層注入，strategy_node 讀取以套用盤中 guardrail
    is_final: bool
