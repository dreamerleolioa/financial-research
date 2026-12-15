import { z } from "zod";
import type { AnalyzeResponse } from "./analysisTypes";

const nullableString = z.string().nullable();
const nullableNumber = z.number().nullable();
const recordSchema = z.record(z.string(), z.unknown());

const recentBarSchema = z.object({
  date: nullableString.optional(),
  open: nullableNumber.optional(),
  high: nullableNumber.optional(),
  low: nullableNumber.optional(),
  close: nullableNumber.optional(),
  change_pct: nullableNumber.optional(),
  volume: nullableNumber.optional(),
  volume_ratio_20: nullableNumber.optional(),
}).loose();

const technicalIndicatorsSchema = z.object({
  rsi14: nullableNumber.optional(),
  bias20: nullableNumber.optional(),
  return_5d_pct: nullableNumber.optional(),
  return_10d_pct: nullableNumber.optional(),
  return_20d_pct: nullableNumber.optional(),
  return_60d_pct: nullableNumber.optional(),
  distance_to_prior_low_20d_pct: nullableNumber.optional(),
  distance_to_prior_low_20d_atr: nullableNumber.optional(),
  distance_to_prior_high_20d_pct: nullableNumber.optional(),
  range_position_60d_pct: nullableNumber.optional(),
  distance_to_high_60d_pct: nullableNumber.optional(),
  recent_ohlcv: z.array(recentBarSchema).nullable().optional(),
  chart_bars: z.array(recentBarSchema).nullable().optional(),
}).loose();

const institutionalFlowSchema = z.object({
  provider: nullableString.optional(),
  unit: nullableString.optional(),
  data_date: nullableString.optional(),
  flow_label: nullableString.optional(),
  consecutive_buy_days: nullableNumber.optional(),
  consecutive_sell_days: nullableNumber.optional(),
  margin_delta: nullableNumber.optional(),
  margin_balance_delta_pct: nullableNumber.optional(),
  short_delta: nullableNumber.optional(),
  short_balance_delta_pct: nullableNumber.optional(),
  securities_lending_delta: nullableNumber.optional(),
  foreign_consecutive_buy_days: nullableNumber.optional(),
  trust_consecutive_buy_days: nullableNumber.optional(),
  period_days: nullableNumber.optional(),
  foreign_net: nullableNumber.optional(),
  foreign_net_1d: nullableNumber.optional(),
  foreign_net_5d: nullableNumber.optional(),
  trust_net: nullableNumber.optional(),
  trust_net_1d: nullableNumber.optional(),
  trust_net_5d: nullableNumber.optional(),
  dealer_net: nullableNumber.optional(),
  dealer_net_1d: nullableNumber.optional(),
  dealer_net_5d: nullableNumber.optional(),
  three_party_net: nullableNumber.optional(),
  three_party_net_1d: nullableNumber.optional(),
  three_party_net_5d: nullableNumber.optional(),
}).loose();

const marketContextSchema = z.object({
  index_symbol: nullableString.optional(),
  data_date: nullableString.optional(),
  freshness: nullableString.optional(),
  regime: nullableString.optional(),
  volatility_state: nullableString.optional(),
  aligned_window_start: nullableString.optional(),
  aligned_window_end: nullableString.optional(),
  relative_strength_missing_reason: nullableString.optional(),
  close: nullableNumber.optional(),
  previous_close: nullableNumber.optional(),
  ma20: nullableNumber.optional(),
  ma60: nullableNumber.optional(),
  daily_change_pct: nullableNumber.optional(),
  stock_return_20d_pct: nullableNumber.optional(),
  benchmark_return_20d_pct: nullableNumber.optional(),
  relative_strength_20d_pct: nullableNumber.optional(),
  above_ma20: z.boolean().nullable().optional(),
  above_ma60: z.boolean().nullable().optional(),
  market_risk_flags: z.array(z.string()).nullable().optional(),
}).loose();

const localAnchorSchema = z.object({
  available: z.boolean().nullable().optional(),
  avwap: nullableNumber.optional(),
  distance_to_avwap_pct: nullableNumber.optional(),
}).loose();

const localSignalsSchema = z.object({
  as_of_date: nullableString.optional(),
  fundamental: z.object({
    revenue_status: nullableString.optional(),
    revenue_ym: nullableString.optional(),
    revenue_yoy_pct: nullableNumber.optional(),
    revenue_mom_pct: nullableNumber.optional(),
    revenue_accelerating: z.boolean().nullable().optional(),
    operating_profit_applicability: nullableString.optional(),
    operating_margin_pct: nullableNumber.optional(),
    non_operating_earnings_reliance: z.boolean().nullable().optional(),
    ttm_eps: nullableNumber.optional(),
    pe_current: nullableNumber.optional(),
    pe_band: nullableString.optional(),
    pe_percentile: nullableNumber.optional(),
  }).loose().nullable().optional(),
  active_etf: z.object({
    freshness: nullableString.optional(),
    as_of_date: nullableString.optional(),
    active_buy_fund_count: nullableNumber.optional(),
    active_sell_fund_count: nullableNumber.optional(),
    direction: nullableString.optional(),
  }).loose().nullable().optional(),
  chip: z.object({
    major_holders_freshness: nullableString.optional(),
    major_holders_as_of_date: nullableString.optional(),
    thousand_lot_delta_pct_pts: nullableNumber.optional(),
    large_holder_400_delta_pct_pts: nullableNumber.optional(),
    retail_delta_pct_pts: nullableNumber.optional(),
    lending_pressure: nullableString.optional(),
    lending_as_of_date: nullableString.optional(),
  }).loose().nullable().optional(),
  peer_strength: z.object({
    industry_name: nullableString.optional(),
    market_excess_return_20d: nullableNumber.optional(),
    market_return_percentile: nullableNumber.optional(),
    industry_excess_return_20d: nullableNumber.optional(),
    industry_return_percentile: nullableNumber.optional(),
    industry_rank_percentile: nullableNumber.optional(),
  }).loose().nullable().optional(),
  avwap: z.object({
    freshness: nullableString.optional(),
    data_date: nullableString.optional(),
    anchors: z.record(z.string(), localAnchorSchema.nullable()).nullable().optional(),
  }).loose().nullable().optional(),
}).loose();

export type LocalSignals = z.infer<typeof localSignalsSchema>;
export type RecentBar = z.infer<typeof recentBarSchema>;
export type InstitutionalFlow = z.infer<typeof institutionalFlowSchema>;
export type AnalyzeMarketContext = z.infer<typeof marketContextSchema>;

const analysisRedFlagSchema = z.object({
  code: z.string(),
  severity: z.string(),
  title: z.string(),
  detail: z.string(),
});

const positionRiskPlanSchema = z.object({
  entry_low: nullableNumber.optional(),
  entry_high: nullableNumber.optional(),
  chase_limit_price: nullableNumber.optional(),
  stop_loss_price: nullableNumber.optional(),
  stop_loss_basis: nullableString.optional(),
  stop_distance_pct: nullableNumber.optional(),
  risk_budget_pct: nullableNumber.optional(),
  conviction_cap_pct: nullableNumber.optional(),
  max_position_pct: nullableNumber.optional(),
  intraday_estimated_max_position_pct: nullableNumber.optional(),
  suggested_position_size: nullableString.optional(),
  red_flags: z.array(analysisRedFlagSchema).nullable().optional(),
  red_flag_penalty: nullableNumber.optional(),
});

export type AnalysisRedFlag = z.infer<typeof analysisRedFlagSchema>;
export type PositionRiskPlan = z.infer<typeof positionRiskPlanSchema>;

const actionPlanSchema = z
  .object({
    ...positionRiskPlanSchema.shape,
    position_risk_plan: positionRiskPlanSchema.nullable().optional(),
    action: nullableString.optional(),
    target_zone: nullableString.optional(),
    defense_line: nullableString.optional(),
    breakeven_note: nullableString.optional(),
    momentum_expectation: nullableString.optional(),
    conviction_level: z.enum(["low", "medium", "high"]).nullable().optional(),
    thesis_points: z.array(z.string()).optional(),
    invalidation_conditions: z.array(z.string()).optional(),
    upgrade_triggers: z.array(z.string()).optional(),
    downgrade_triggers: z.array(z.string()).optional(),
  })
  .loose();

const analysisErrorDetailSchema = z
  .object({
    code: z.string(),
    message: z.string(),
  })
  .loose();

const fundamentalDataSchema = z
  .object({
    ttm_eps: nullableNumber.optional(),
    pe_current: nullableNumber.optional(),
    pe_band: nullableString.optional(),
    pe_percentile: nullableNumber.optional(),
    dividend_yield: nullableNumber.optional(),
    yield_signal: nullableString.optional(),
  })
  .loose();

const riskControlReferenceSchema = z
  .object({
    reference: nullableString.optional(),
    reference_type: nullableString.optional(),
  })
  .loose();

const phase1AnchorSchema = z
  .object({
    available: z.boolean().optional(),
    anchor_date: nullableString.optional(),
    anchor_reason: nullableString.optional(),
    avwap: nullableNumber.optional(),
    snapshot_close: nullableNumber.optional(),
    distance_to_avwap_pct: nullableNumber.optional(),
    distance_basis: nullableString.optional(),
    current_price: nullableNumber.optional(),
    current_distance_to_avwap_pct: nullableNumber.optional(),
    current_distance_basis: nullableString.optional(),
    source_granularity: z.string().optional(),
    estimated: z.boolean().optional(),
  })
  .loose();

const phase1ObservationSchema = z
  .object({
    symbol: z.string(),
    data_date: z.string(),
    dataset: z.string(),
    adjustment_mode: z.string(),
    freshness: z.string(),
    missing_reason: nullableString,
    source: z
      .object({
        provider: z.string(),
        dataset: z.string(),
        adjustment_mode: z.string(),
      })
      .loose(),
    source_granularity: z.string(),
    anchors: z.record(z.string(), phase1AnchorSchema),
    data_quality: z.record(z.string(), z.unknown()),
  })
  .loose();

const technicalProfileSignalSchema = z
  .object({
    state: z.string(),
    impact: z.number(),
    reason: z.string(),
    value: z.union([z.number(), z.string()]).nullable().optional(),
  })
  .loose();

const technicalProfileSchema = z
  .object({
    version: z.string(),
    primary_score_inputs: z.record(z.string(), technicalProfileSignalSchema),
    risk_overheat_filters: z.record(z.string(), technicalProfileSignalSchema),
    secondary_evidence: z.record(z.string(), technicalProfileSignalSchema),
    temporal_evidence: z.record(z.string(), technicalProfileSignalSchema).optional(),
    display_only: recordSchema,
    score_summary: z
      .object({
        primary_score: z.number(),
        risk_filter_score: z.number(),
        secondary_score: z.number(),
        capped_total: z.number(),
        technical_score: z.number(),
      })
      .loose(),
    data_quality: recordSchema,
    formula_versions: recordSchema,
    companion_context_refs: recordSchema.optional(),
    caveats: z.array(z.string()).optional(),
  })
  .loose();

const chipStabilityContextSchema = z
  .object({
    source: z.string(),
    status: z.string(),
    as_of_date: nullableString.optional(),
    previous_as_of_date: nullableString.optional(),
    thousand_lot_holder_ratio: nullableNumber.optional(),
    thousand_lot_holder_ratio_delta_pp: nullableNumber.optional(),
    weekly_history: z
      .array(
        z
          .object({
            as_of_date: nullableString.optional(),
            thousand_lot_holder_ratio: nullableNumber.optional(),
            thousand_lot_holder_ratio_delta_pp: nullableNumber.optional(),
          })
          .loose(),
      )
      .optional(),
    history: z
      .array(
        z
          .object({
            as_of_date: nullableString.optional(),
            thousand_lot_holder_ratio: nullableNumber.optional(),
            thousand_lot_holder_ratio_delta_pp: nullableNumber.optional(),
          })
          .loose(),
      )
      .optional(),
    state: z.string().optional(),
    trend: z.string().optional(),
    summary: nullableString.optional(),
    caveats: z.array(
      z
        .object({
          code: z.string(),
          message: z.string().optional(),
        })
        .loose(),
    ),
  })
  .loose();

export const analyzeResponseSchema = z
  .object({
    snapshot: recordSchema,
    symbol_name: nullableString.optional(),
    analysis: z.string(),
    confidence_score: nullableNumber,
    cross_validation_note: nullableString,
    strategy_type: z.enum(["short_term", "mid_term", "defensive_wait"]).nullable(),
    entry_zone: nullableString,
    stop_loss: nullableString,
    holding_period: nullableString,
    action_plan_tag: z.enum(["opportunity", "overheated", "neutral"]).nullable(),
    technical_indicators: technicalIndicatorsSchema.nullable().optional(),
    technical_profile: technicalProfileSchema.nullable().optional(),
    action_plan: actionPlanSchema.nullable(),
    position_risk_plan: positionRiskPlanSchema.nullable().optional(),
    red_flags: positionRiskPlanSchema.shape.red_flags,
    risk_state: nullableString.optional(),
    risk_state_label: nullableString.optional(),
    discipline_triggers: z.array(z.string()).optional(),
    observation_conditions: z.array(z.string()).optional(),
    risk_control_reference: riskControlReferenceSchema.nullable().optional(),
    command_language_deprecated: recordSchema.optional(),
    institutional_flow: institutionalFlowSchema.nullable().optional(),
    market_context: marketContextSchema.nullable().optional(),
    local_signals: localSignalsSchema.nullable().optional(),
    institutional_flow_label: nullableString,
    data_confidence: nullableNumber,
    is_final: z.boolean(),
    intraday_disclaimer: nullableString,
    errors: z.array(analysisErrorDetailSchema),
    fundamental_data: fundamentalDataSchema.nullable().optional(),
    shared_context: z.unknown().nullable().optional(),
    chip_stability_context: chipStabilityContextSchema.nullable().optional(),
    phase1_observation: phase1ObservationSchema.nullable().optional(),
  })
  .loose();

export function parseAnalyzeResponse(data: unknown): AnalyzeResponse {
  return analyzeResponseSchema.parse(data) as AnalyzeResponse;
}
