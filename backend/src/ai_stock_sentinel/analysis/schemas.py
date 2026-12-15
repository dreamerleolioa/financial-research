from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

from ai_stock_sentinel.taiwan_symbols import validate_taiwan_symbol


class AnalyzeRequest(BaseModel):
    symbol: str = Field(default="2330.TW", min_length=1)
    news_text: str | None = Field(default=None, deprecated=True)
    persist_result: bool | None = None
    skip_ai: bool | None = Field(default=None, deprecated=True)

    _validate_symbol = field_validator("symbol", mode="before")(validate_taiwan_symbol)

    @property
    def should_persist_result(self) -> bool:
        """Resolve the new persistence option with legacy ``skip_ai`` support."""
        if self.persist_result is not None:
            return self.persist_result
        return not bool(self.__dict__.get("skip_ai"))


class TechnicalIndicators(BaseModel):
    input_context: dict[str, Any] | None = None
    kd_previous_k: float | None = None
    kd_previous_d: float | None = None
    dmi_plus: float | None = None
    dmi_minus: float | None = None
    indicator_data_date: str | None = None
    indicator_previous_date: str | None = None
    macd_trend_data_date: str | None = None
    macd_trend_hist: float | None = None
    macd_hist_3d_previous: float | None = None
    macd_hist_change_3d: float | None = None
    macd_trend_price: float | None = None
    obv_window_previous: float | None = None
    obv_window_change: float | None = None
    obv_window_previous_close: float | None = None
    obv_window_close: float | None = None
    obv_window_price_change_pct: float | None = None
    macd_trend_previous_date: str | None = None
    obv_window_previous_date: str | None = None
    macd_hist_previous: float | None = None
    macd_hist_change_1d: float | None = None
    obv_previous: float | None = None
    obv_change_1d: float | None = None
    obv_start_date: str | None = None

    rsi14: float | None = None
    bias20: float | None = None
    return_5d_pct: float | None = None
    return_10d_pct: float | None = None
    return_20d_pct: float | None = None
    return_60d_pct: float | None = None
    distance_to_prior_low_20d_pct: float | None = None
    distance_to_prior_low_20d_atr: float | None = None
    distance_to_prior_high_20d_pct: float | None = None
    range_position_60d_pct: float | None = None
    distance_to_high_60d_pct: float | None = None
    recent_ohlcv: list[dict[str, Any]] | None = None
    chart_bars: list[dict[str, Any]] | None = None

    ma5: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    avg_volume_20: float | None = None
    avg_volume_60: float | None = None
    high_20d: float | None = None
    low_20d: float | None = None
    high_60d: float | None = None
    low_60d: float | None = None
    prior_high_20d: float | None = None
    prior_low_20d: float | None = None
    bollinger_upper: float | None = None
    bollinger_mid: float | None = None
    bollinger_lower: float | None = None
    bollinger_bandwidth: float | None = None
    bollinger_position: str | None = None
    macd_line: float | None = None
    macd_signal: float | None = None
    macd_hist: float | None = None
    macd_hist_pct: float | None = None
    macd_bias: str | None = None
    kd_k: float | None = None
    kd_d: float | None = None
    kd_signal: str | None = None
    kd_zone: str | None = None
    adx: float | None = None
    adx_trend_strength: str | None = None
    adx_trend_direction: str | None = None
    obv: float | None = None
    obv_signal: str | None = None
    obv_trend_20d: str | None = None
    obv_trend_mid_long: str | None = None
    obv_trend_mid_long_window: str | None = None
    atr: float | None = None
    atr_pct: float | None = None
    volatility_level: str | None = None
    mfi: float | None = None
    mfi_signal: str | None = None
    donchian_upper: float | None = None
    donchian_lower: float | None = None
    donchian_mid: float | None = None
    donchian_width_pct: float | None = None
    donchian_position: str | None = None
    ma20_slope_pct_5d: float | None = None
    ma60_slope_pct_10d: float | None = None
    macd_hist_slope_pct_3d: float | None = None
    macd_hist_trend: str | None = None
    atr_pct_percentile_60d: float | None = None
    bollinger_bandwidth_percentile_60d: float | None = None


class AnalyzeResponse(BaseModel):
    snapshot: dict[str, Any] = Field(default_factory=dict)
    symbol_name: str | None = None
    analysis: str = ""
    analysis_detail: dict[str, Any] | None = None
    cleaned_news: dict[str, Any] | None = None
    confidence_score: int | None = None
    cross_validation_note: str | None = None
    strategy_type: str | None = None
    entry_zone: str | None = None
    stop_loss: str | None = None
    holding_period: str | None = None
    cleaned_news_quality: dict[str, Any] | None = None
    news_display: dict[str, Any] | None = None
    news_display_items: list[dict[str, Any]] = Field(default_factory=list)
    data_confidence: int | None = None
    signal_confidence: int | None = None
    action_plan_tag: str | None = None
    institutional_flow: dict[str, Any] | None = None
    market_context: dict[str, Any] | None = None
    institutional_flow_label: str | None = None
    sentiment_label: str | None = None
    action_plan: dict[str, Any] | None = None
    position_risk_plan: dict[str, Any] | None = None
    red_flags: list[dict[str, Any]] = Field(default_factory=list)
    risk_state: str | None = None
    risk_state_label: str | None = None
    discipline_triggers: list[str] = Field(default_factory=list)
    observation_conditions: list[str] = Field(default_factory=list)
    risk_control_reference: dict[str, Any] | None = None
    command_language_deprecated: dict[str, Any] = Field(default_factory=dict)
    data_sources: list[str] = Field(default_factory=list)
    fundamental_data: dict[str, Any] | None = None
    shared_context: dict[str, Any] | None = None
    chip_stability_context: dict[str, Any] | None = None
    phase1_observation: dict[str, Any] | None = None
    local_signals: dict[str, Any] | None = None
    technical_indicators: TechnicalIndicators | None = None
    technical_profile: dict[str, Any] | None = None
    is_final: bool = True
    intraday_disclaimer: str | None = None
    strategy_version: str | None = None

    class ErrorDetail(BaseModel):
        code: str
        message: str

    errors: list[ErrorDetail] = Field(default_factory=list)


class CachedAnalyzeResponse(BaseModel):
    symbol: str
    signal_confidence: float | None
    action_tag: str | None
    recommended_action: str | None
    final_verdict: str | None
    is_final: bool
    intraday_disclaimer: Optional[str] = None
    strategy_version: str | None = None
