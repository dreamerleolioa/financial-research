"""generate_strategy 單元測試：純 rule-based 策略生成器。"""
from __future__ import annotations

import pytest

from ai_stock_sentinel.analysis.strategy_generator import calculate_action_plan_tag, generate_strategy


# ─── Strategy Type Tests ─────────────────────────────────────────────────────

def test_legacy_sentiment_does_not_shortcut_oversold_rsi():
    tech = {"sentiment_label": "positive", "rsi": 25.0, "bias": 2.0}
    inst = {"flow_label": "neutral"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"
    assert result["holding_period"] == "觀望"
    assert result == generate_strategy({**tech, "sentiment_label": "negative"}, inst)


def test_mid_term_institutional_accumulation_bullish_ma():
    """法人吸籌 + 均線多頭排列 → mid_term"""
    tech = {"sentiment_label": "neutral", "rsi": 55.0, "bias": 3.0,
            "close": 105.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "mid_term"
    assert result["holding_period"] == "1-3 個月"


def test_defensive_wait_high_bias():
    """BIAS > 10 → defensive_wait（優先規則）"""
    tech = {"sentiment_label": "positive", "rsi": 55.0, "bias": 12.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"
    assert result["holding_period"] == "觀望"


def test_distribution_outweighs_oversold_rsi():
    tech = {"sentiment_label": "positive", "rsi": 25.0, "bias": 3.0}
    inst = {"flow_label": "distribution"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"


def test_default_defensive_wait():
    """無任何訊號時，預設 defensive_wait"""
    result = generate_strategy({}, None)
    assert result["strategy_type"] == "defensive_wait"


# ─── Entry Zone Tests ─────────────────────────────────────────────────────────

def test_entry_zone_high_bias_with_ma20():
    """bias > 5 且有 ma20 → 拉回 MA20（數值）附近分批佈局"""
    tech = {"sentiment_label": "neutral", "rsi": 50.0, "bias": 7.0, "ma20": 100.0}
    result = generate_strategy(tech, None)
    assert "MA20" in result["entry_zone"]
    assert "100.0" in result["entry_zone"]


def test_entry_zone_with_support_20d_and_ma20():
    """support_20d 與 ma20 均可用且 bias <= 5 → 顯示數值區間"""
    tech = {"bias": 3.0, "support_20d": 95.0, "ma20": 100.0}
    result = generate_strategy(tech, None)
    assert "95.0" in result["entry_zone"]
    assert "100.0" in result["entry_zone"]


def test_entry_zone_fallback_when_no_price_data():
    """無 support_20d 也無 ma20 → fallback 提示"""
    tech = {"sentiment_label": "neutral", "rsi": 50.0, "bias": 3.0}
    result = generate_strategy(tech, None)
    assert "資料不足" in result["entry_zone"] or "現價" in result["entry_zone"]


def test_entry_zone_no_bias_no_price_data():
    """bias 為 None 且無 support_20d/ma20 → fallback"""
    tech = {"sentiment_label": "neutral", "rsi": 50.0}
    result = generate_strategy(tech, None)
    assert isinstance(result["entry_zone"], str)
    assert len(result["entry_zone"]) > 0


def test_entry_zone_bias_just_above_5_with_ma20():
    """bias 剛好超過 5 且有 ma20 → 顯示 MA20 數值"""
    tech = {"bias": 5.01, "ma20": 100.0}
    result = generate_strategy(tech, None)
    assert "MA20" in result["entry_zone"]


# ─── Stop Loss Tests ──────────────────────────────────────────────────────────

def test_completed_low_takes_precedence_over_current_low_and_ma60():
    tech = {"close": 105, "prior_low_20d": 100, "low_20d": 89, "support_20d": 87, "ma60": 70}
    result = generate_strategy(tech, None)
    assert result["stop_loss_price"] == 99
    assert result["stop_distance_pct"] == 5.71
    assert result["stop_loss_basis"] == "prior_low_20d"
    assert "99.00" in result["stop_loss"] and "MA60" not in result["stop_loss"]


def test_stop_loss_with_only_low20d():
    tech = {"close": 105, "low_20d": 100.0}
    result = generate_strategy(tech, None)
    assert "99.00" in result["stop_loss"]
    assert "MA60" not in result["stop_loss"]


def test_stop_loss_fallback_when_no_price_data():
    """無 low_20d → fallback 描述性字串"""
    tech = {}
    result = generate_strategy(tech, None)
    assert result["stop_loss_price"] is result["chase_limit_price"] is None
    assert "資料不足" in result["stop_loss"]


def test_stop_loss_always_present():
    """stop_loss 永遠回傳非空字串"""
    tech = {}
    result = generate_strategy(tech, None)
    assert isinstance(result["stop_loss"], str)
    assert len(result["stop_loss"]) > 0


# ─── Return Structure Tests ───────────────────────────────────────────────────

def test_result_has_all_required_keys():
    """回傳 dict 必須包含所有必要 keys"""
    result = generate_strategy({}, None)
    assert "strategy_type" in result
    assert "entry_zone" in result
    assert "stop_loss" in result
    assert "holding_period" in result


def test_strategy_type_valid_values():
    """strategy_type 只能是三個合法值之一"""
    valid = {"short_term", "mid_term", "defensive_wait"}
    assert generate_strategy({}, None)["strategy_type"] in valid
    assert generate_strategy({"sentiment_label": "positive", "rsi": 20.0}, None)["strategy_type"] in valid
    assert generate_strategy({"sentiment_label": "neutral", "close": 105.0, "ma5": 103.0, "ma20": 100.0},
                             {"flow_label": "institutional_accumulation"})["strategy_type"] in valid


# ─── Priority Order Tests ─────────────────────────────────────────────────────

def test_defensive_wait_takes_priority_over_short_term():
    """bias > 10 優先於 short_term（即使 RSI 超賣 + 正面情緒）"""
    tech = {"sentiment_label": "positive", "rsi": 20.0, "bias": 15.0}
    inst = {"flow_label": "neutral"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"


def test_defensive_wait_takes_priority_over_mid_term():
    """法人出貨時，均線多頭加上健康 RSI 仍未達試單門檻。"""
    tech = {"sentiment_label": "positive", "rsi": 55.0, "bias": 3.0,
            "close": 105.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "distribution"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"


def test_mid_term_requires_all_ma_conditions():
    """mid_term 需要 close > ma5 > ma20 + 足夠分數；只有法人積極但均線不排列時為 short_term"""
    # close < ma5 → 均線空頭，不符合 mid_term；但法人積累(+2) + 健康 RSI(+1) → 分數夠 short_term
    tech = {"sentiment_label": "neutral", "rsi": 55.0, "bias": 3.0,
            "close": 98.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    # 不符合 mid_term 條件，但 evidence score 充足 → short_term
    assert result["strategy_type"] != "mid_term"
    assert result["strategy_type"] in {"short_term", "defensive_wait"}


def test_mid_term_with_none_ma_values():
    """mid_term 需要均線多頭排列；MA 為 None 時不得為 mid_term"""
    tech = {"sentiment_label": "neutral", "rsi": 55.0, "bias": 3.0,
            "close": None, "ma5": None, "ma20": None}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    # MA 都為 None → mid_term 條件不成立，但 flow(+2)+rsi(+1) 分數足夠 short_term
    assert result["strategy_type"] != "mid_term"


def test_short_term_evidence_based():
    """單靠健康或超賣 RSI 都不足以試單。"""
    tech = {"sentiment_label": "positive", "rsi": 50.0, "bias": 2.0}
    inst = {"flow_label": "neutral"}
    result = generate_strategy(tech, inst)
    assert result["strategy_type"] == "defensive_wait"

    # 情緒中性 + RSI 超賣(+1) = 1 < 2 → defensive_wait
    tech2 = {"sentiment_label": "neutral", "rsi": 20.0, "bias": 2.0}
    result2 = generate_strategy(tech2, inst)
    assert result2["strategy_type"] == "defensive_wait"


def test_inst_none_does_not_crash_mid_term_check():
    """inst_data 為 None 時不 crash；均線多頭 + 無法人積極 → flow=0，mid_term 需 flow>0 所以非 mid_term"""
    tech = {"sentiment_label": "neutral", "close": 105.0, "ma5": 103.0, "ma20": 100.0}
    result = generate_strategy(tech, None)
    # flow=0（inst_data=None）→ mid_term 條件不符，但 technical(+2) → short_term
    assert result["strategy_type"] != "mid_term"
    assert isinstance(result["strategy_type"], str)


# ─── Holding Period Mapping ───────────────────────────────────────────────────

def test_holding_period_short_term():
    tech = {"close": 105, "ma5": 102, "ma20": 100}
    result = generate_strategy(tech, None)
    assert result["holding_period"] == "1-2 週"


def test_holding_period_mid_term():
    tech = {"close": 105.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    assert result["holding_period"] == "1-3 個月"


def test_holding_period_defensive_wait():
    result = generate_strategy({}, None)
    assert result["holding_period"] == "觀望"


# ─── calculate_action_plan_tag 測試 ───────────────────────────────────────────

def test_calculate_action_plan_tag_returns_opportunity_when_all_conditions_met():
    """rsi14 < 30 + institutional_accumulation + confidence > 70 → opportunity"""
    tag = calculate_action_plan_tag(rsi14=25.0, flow_label="institutional_accumulation", confidence_score=80)
    assert tag == "opportunity"


def test_calculate_action_plan_tag_returns_overheated_when_rsi_high_and_distribution():
    """rsi14 > 70 + distribution → overheated"""
    tag = calculate_action_plan_tag(rsi14=75.0, flow_label="distribution", confidence_score=50)
    assert tag == "overheated"


def test_calculate_action_plan_tag_returns_neutral_for_partial_match():
    """rsi14 < 30 但 flow_label 不是 institutional_accumulation → neutral"""
    tag = calculate_action_plan_tag(rsi14=25.0, flow_label="neutral", confidence_score=80)
    assert tag == "neutral"


def test_calculate_action_plan_tag_falls_back_to_neutral_when_rsi14_none():
    tag = calculate_action_plan_tag(rsi14=None, flow_label="institutional_accumulation", confidence_score=80)
    assert tag == "neutral"


def test_calculate_action_plan_tag_falls_back_to_neutral_when_flow_label_none():
    tag = calculate_action_plan_tag(rsi14=25.0, flow_label=None, confidence_score=80)
    assert tag == "neutral"


def test_calculate_action_plan_tag_falls_back_to_neutral_when_confidence_none():
    tag = calculate_action_plan_tag(rsi14=25.0, flow_label="institutional_accumulation", confidence_score=None)
    assert tag == "neutral"


def test_calculate_action_plan_tag_opportunity_requires_confidence_above_70():
    """confidence_score == 70（非 > 70）→ neutral"""
    tag = calculate_action_plan_tag(rsi14=25.0, flow_label="institutional_accumulation", confidence_score=70)
    assert tag == "neutral"


# ---------------------------------------------------------------------------
# generate_action_plan
# ---------------------------------------------------------------------------

from ai_stock_sentinel.analysis.strategy_generator import generate_action_plan


def test_generate_action_plan_returns_defensive_wait_action():
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="neutral",
        confidence_score=50,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["action"] == "觀望（待訊號明確再試單）"


def test_generate_action_plan_mid_term_action():
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900-910",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=60,
        resistance_20d=None,
        support_20d=None,
    )
    assert "分批佈局" in result["action"]


def test_generate_action_plan_short_term_action():
    result = generate_action_plan(
        strategy_type="short_term",
        entry_zone="895-905",
        stop_loss="875",
        flow_label="neutral",
        confidence_score=70,
        resistance_20d=None,
        support_20d=None,
    )
    assert "短線試單" in result["action"]


def test_generate_action_plan_returns_momentum_based_on_flow_label_accumulation():
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=75,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["momentum_expectation"] == "強（法人集結中）"


def test_generate_action_plan_returns_momentum_based_on_flow_label_distribution():
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="distribution",
        confidence_score=40,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["momentum_expectation"] == "弱（法人出貨中）"


def test_generate_action_plan_neutral_momentum_for_unknown_flow():
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label=None,
        confidence_score=50,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["momentum_expectation"] == "中性"


def test_generate_action_plan_contains_required_keys():
    result = generate_action_plan(
        strategy_type="short_term",
        entry_zone="895-905",
        stop_loss="875",
        flow_label="neutral",
        confidence_score=70,
        resistance_20d=None,
        support_20d=None,
    )
    required_keys = {
        "action", "target_zone", "defense_line", "momentum_expectation", "breakeven_note",
        "conviction_level", "thesis_points", "upgrade_triggers",
        "downgrade_triggers", "invalidation_conditions", "suggested_position_size",
    }
    assert required_keys.issubset(set(result.keys()))


# ─── breakeven_note 測試 ──────────────────────────────────────────────────────

def test_generate_action_plan_breakeven_note_mid_term():
    """mid_term → breakeven_note 包含保本提示"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=60,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["breakeven_note"] is not None
    assert "5%" in result["breakeven_note"]
    assert "入場成本" in result["breakeven_note"]


def test_generate_action_plan_breakeven_note_short_term_is_none():
    """short_term → breakeven_note 為 None"""
    result = generate_action_plan(
        strategy_type="short_term",
        entry_zone="895",
        stop_loss="875",
        flow_label="neutral",
        confidence_score=70,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["breakeven_note"] is None


def test_generate_action_plan_breakeven_note_defensive_wait_is_none():
    """defensive_wait → breakeven_note 為 None"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="neutral",
        confidence_score=50,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["breakeven_note"] is None


# ─── If-Then momentum_expectation 測試 ─────────────────────────────────────────

def test_momentum_expectation_accumulation_with_resistance():
    """institutional_accumulation + resistance_20d → 附帶突破提示"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=75,
        resistance_20d=950.0,
        support_20d=880.0,
    )
    assert "強（法人集結中）" in result["momentum_expectation"]
    assert "950.0" in result["momentum_expectation"]
    assert "突破" in result["momentum_expectation"]


def test_momentum_expectation_distribution_with_support():
    """distribution + support_20d → 附帶跌破提示"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="distribution",
        confidence_score=40,
        resistance_20d=950.0,
        support_20d=880.0,
    )
    assert "弱（法人出貨中）" in result["momentum_expectation"]
    assert "880.0" in result["momentum_expectation"]
    assert "跌破" in result["momentum_expectation"]
    assert "Bearish" in result["momentum_expectation"]


def test_momentum_expectation_neutral_with_both_levels():
    """neutral + 兩個價位 → 同時包含突破與跌破提示"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label=None,
        confidence_score=50,
        resistance_20d=950.0,
        support_20d=880.0,
    )
    assert "中性" in result["momentum_expectation"]
    assert "950.0" in result["momentum_expectation"]
    assert "880.0" in result["momentum_expectation"]


def test_momentum_expectation_accumulation_without_resistance():
    """institutional_accumulation 但 resistance_20d=None → 不含數字，只有基本標籤"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=75,
        resistance_20d=None,
        support_20d=None,
    )
    # 現有舊測試仍應通過（向後相容）
    assert result["momentum_expectation"] == "強（法人集結中）"


def test_momentum_expectation_distribution_without_support():
    """distribution 但 support_20d=None → 只有基本標籤"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="distribution",
        confidence_score=40,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["momentum_expectation"] == "弱（法人出貨中）"


def test_momentum_expectation_neutral_without_levels():
    """neutral + 兩個 None → 只有基本標籤"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label=None,
        confidence_score=50,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["momentum_expectation"] == "中性"


# ─── Evidence Score Tests ─────────────────────────────────────────────────────

from ai_stock_sentinel.analysis.strategy_generator import _compute_evidence_scores, EvidenceScores


def _profile_with_scores(
    *,
    primary: int = 0,
    risk: int = 0,
    secondary: int = 0,
    bollinger_impact: int = 0,
) -> dict:
    return {
        "score_summary": {
            "primary_score": primary,
            "risk_filter_score": risk,
            "secondary_score": secondary,
            "capped_total": max(-5, min(5, primary + risk + secondary)),
            "technical_score": round(50 + max(-5, min(5, primary + risk + secondary)) * (17 / 5)),
        },
        "risk_overheat_filters": {
            "bollinger_state": {
                "state": "upper_overheated" if bollinger_impact <= -2 else "neutral",
                "impact": bollinger_impact,
            }
        },
        "display_only": {
            "kd_k": 5.0,
            "kd_d": 3.0,
            "mfi": 85.0,
        },
    }


def test_evidence_scores_use_technical_profile_buckets_when_present():
    """technical_profile 存在時，technical/risk 只取 bucket cap 後分數，不疊加 raw RSI/KD/MFI。"""
    scores = _compute_evidence_scores(
        bias=2.0,
        rsi=55.0,
        close=105.0,
        ma5=103.0,
        ma20=100.0,
        sentiment_label="neutral",
        flow_label="neutral",
        kd_data={"kd_signal": "bullish_cross", "kd_zone": "oversold"},
        mfi_data={"mfi_signal": "bullish_flow"},
        donchian_data={"donchian_position": "breakout_up"},
        technical_profile=_profile_with_scores(primary=1, risk=-2, secondary=1),
    )
    assert scores.technical == 2
    assert scores.risk_penalty == -2


def test_evidence_scores_profile_ignores_legacy_raw_overheat_penalty():
    """profile 存在時，raw RSI/BIAS/BB 過熱不再額外改 risk 或 hard-alert。"""
    scores = _compute_evidence_scores(
        bias=16.0,
        rsi=78.0,
        close=105.0,
        ma5=103.0,
        ma20=100.0,
        sentiment_label="neutral",
        flow_label="neutral",
        bb={
            "bollinger_mid": 100.0,
            "bollinger_upper": 106.0,
            "bollinger_lower": 94.0,
            "bollinger_bandwidth": 0.12,
        },
        technical_profile=_profile_with_scores(primary=3, risk=0, secondary=1),
    )
    assert scores.technical == 4
    assert scores.risk_penalty == 0
    assert scores.bollinger_upper_alert is False


def test_evidence_scores_profile_display_only_does_not_score():
    """display_only raw values remain visible data, not evidence score inputs."""
    scores = _compute_evidence_scores(
        bias=None,
        rsi=None,
        close=None,
        ma5=None,
        ma20=None,
        sentiment_label="neutral",
        flow_label="neutral",
        technical_profile=_profile_with_scores(primary=0, risk=0, secondary=0),
    )
    assert scores.technical == 0
    assert scores.risk_penalty == 0


def test_evidence_scores_bullish_ma_alignment():
    """close > ma5 > ma20 → technical +2"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=50.0,
        close=105.0, ma5=103.0, ma20=100.0,
        sentiment_label="neutral", flow_label="neutral",
    )
    assert scores.technical >= 2


def test_evidence_scores_rsi_healthy_range():
    """RSI 45-65 → technical +1"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=55.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="neutral", flow_label="neutral",
    )
    assert scores.technical >= 1


def test_evidence_scores_rsi_oversold():
    """RSI < 30 → technical +1（反彈候選）"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=25.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="neutral", flow_label="neutral",
    )
    assert scores.technical >= 1


def test_evidence_scores_high_bias_penalty():
    """bias > 10 → technical -2（使用 rsi=None 避免 rsi 健康區間加分干擾）"""
    scores = _compute_evidence_scores(
        bias=12.0, rsi=None,
        close=None, ma5=None, ma20=None,
        sentiment_label="neutral", flow_label="neutral",
    )
    assert scores.technical == -2


def test_evidence_scores_institutional_accumulation():
    """institutional_accumulation → flow +2"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=50.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="neutral", flow_label="institutional_accumulation",
    )
    assert scores.flow == 2


def test_evidence_scores_distribution():
    """distribution → flow -2"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=50.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="neutral", flow_label="distribution",
    )
    assert scores.flow == -2


def test_evidence_scores_positive_sentiment():
    """舊情緒參數保留相容，不再計分。"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=50.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="positive", flow_label="neutral",
    )
    assert scores.sentiment == 0


def test_legacy_sentiment_cannot_trigger_distribution_conflict():
    scores = _compute_evidence_scores(
        bias=3.0, rsi=50.0,
        close=None, ma5=None, ma20=None,
        sentiment_label="positive", flow_label="distribution",
    )
    assert scores.risk_penalty == 0
    assert scores.signal_conflict is False


def test_evidence_scores_total_computed():
    """total = technical + flow + risk_penalty"""
    scores = _compute_evidence_scores(
        bias=3.0, rsi=55.0,        # technical +1 (rsi)
        close=105.0, ma5=103.0, ma20=100.0,  # technical +2 (ma alignment)
        sentiment_label="positive",  # compatibility only
        flow_label="institutional_accumulation",  # flow +2
    )
    assert scores.total == scores.technical + scores.flow + scores.sentiment + scores.risk_penalty
    assert scores.total == 5


# ─── generate_strategy returns evidence_scores ────────────────────────────────

def test_generate_strategy_returns_evidence_scores():
    """generate_strategy 回傳結果包含 evidence_scores 欄位"""
    tech = {"sentiment_label": "positive", "rsi": 55.0, "bias": 3.0,
            "close": 105.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    assert "evidence_scores" in result
    ev = result["evidence_scores"]
    assert "technical" in ev
    assert "flow" in ev
    assert "sentiment" in ev
    assert "risk_penalty" in ev
    assert "total" in ev
    assert "signal_conflict" in ev


def test_generate_strategy_uses_technical_profile_for_strategy_weighting():
    """profile bucket score can drive strategy, while raw overheat hard rules are ignored when profile exists."""
    tech = {
        "sentiment_label": "neutral",
        "rsi": 80.0,
        "bias": 16.0,
        "close": 105.0,
        "ma5": 103.0,
        "ma20": 100.0,
        "bb": {
            "bollinger_mid": 100.0,
            "bollinger_upper": 106.0,
            "bollinger_lower": 94.0,
            "bollinger_bandwidth": 0.12,
        },
        "technical_profile": _profile_with_scores(primary=3, risk=0, secondary=1),
    }
    result = generate_strategy(tech, {"flow_label": "institutional_accumulation"})
    assert result["strategy_type"] == "mid_term"
    assert result["evidence_scores"]["technical"] == 4
    assert result["evidence_scores"]["risk_penalty"] == 0
    assert result["evidence_scores"]["bollinger_upper_alert"] is False


def test_generate_strategy_profile_ignores_legacy_macd_below_mid_gate():
    """profile 存在時，raw MACD/BB 中軌 gate 不再覆寫 profile-driven strategy。"""
    tech = {
        "sentiment_label": "neutral",
        "rsi": 55.0,
        "bias": 2.0,
        "close": 103.0,
        "ma5": 101.0,
        "ma20": 99.0,
        "macd_data": {"macd_line": -1.5, "macd_signal": -1.0, "macd_hist": -0.5, "macd_bias": "bearish"},
        "bb": {
            "bollinger_mid": 105.0,
            "bollinger_upper": 115.0,
            "bollinger_lower": 95.0,
            "bollinger_bandwidth": 0.19,
        },
        "technical_profile": _profile_with_scores(primary=3, risk=0, secondary=1),
    }
    result = generate_strategy(tech, {"flow_label": "institutional_accumulation"})
    assert result["strategy_type"] == "mid_term"


def test_generate_strategy_evidence_scores_reflect_inputs():
    """evidence_scores.flow == 2 when institutional_accumulation"""
    tech = {"bias": 3.0, "rsi": 55.0, "close": 105.0, "ma5": 103.0, "ma20": 100.0}
    inst = {"flow_label": "institutional_accumulation"}
    result = generate_strategy(tech, inst)
    assert result["evidence_scores"]["flow"] == 2


# ─── Conviction Level Guardrails ──────────────────────────────────────────────

def test_conviction_level_low_when_confidence_below_60():
    """confidence_score < 60 → conviction_level = low"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=55,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["conviction_level"] == "low"


def test_conviction_level_low_when_data_confidence_below_60():
    """data_confidence < 60 → conviction_level = low"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=80,
        resistance_20d=None,
        support_20d=None,
        data_confidence=50,
    )
    assert result["conviction_level"] == "low"


def test_conviction_level_capped_at_medium_when_intraday():
    """is_final=False（盤中）→ mid_term 的 conviction_level 最高為 medium"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=80,
        resistance_20d=None,
        support_20d=None,
        data_confidence=80,
        is_final=False,
    )
    assert result["conviction_level"] in {"low", "medium"}
    assert result["conviction_level"] != "high"


def test_conviction_level_defensive_wait_always_low():
    """defensive_wait → conviction_level 固定 low"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="neutral",
        confidence_score=90,
        resistance_20d=None,
        support_20d=None,
        data_confidence=90,
        is_final=True,
    )
    assert result["conviction_level"] == "low"


def test_suggested_position_size_zero_for_defensive_wait():
    """defensive_wait → suggested_position_size = 0%"""
    result = generate_action_plan(
        strategy_type="defensive_wait",
        entry_zone="現價附近",
        stop_loss="890",
        flow_label="neutral",
        confidence_score=50,
        resistance_20d=None,
        support_20d=None,
    )
    assert result["suggested_position_size"] == "0%"


def test_suggested_position_size_capped_when_low_confidence():
    """低信心時上限為 8%。"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=50,  # < 60 → conviction low
        resistance_20d=None,
        support_20d=None,
        close=100, ma20=98,
    )
    assert result["max_position_pct"] == result["conviction_cap_pct"] == 8
    assert result["suggested_position_size"].startswith("上限 8.0%")


# ─── thesis_points & invalidation_conditions ─────────────────────────────────

def test_thesis_points_not_empty_for_strong_case():
    """強訊號情況下 thesis_points 不為空"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=80,
        resistance_20d=None,
        support_20d=None,
        sentiment_label="positive",
        rsi=55.0,
        close=105.0,
        ma5=103.0,
        ma20=100.0,
    )
    assert isinstance(result["thesis_points"], list)
    assert len(result["thesis_points"]) >= 2


def test_thesis_points_contain_flow_label():
    """institutional_accumulation → thesis_points 包含法人相關說明"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=80,
        resistance_20d=None,
        support_20d=None,
    )
    assert any("法人" in p for p in result["thesis_points"])


def test_invalidation_conditions_not_empty():
    """invalidation_conditions 不為空 list"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="institutional_accumulation",
        confidence_score=80,
        resistance_20d=None,
        support_20d=900.0,
        ma20=100.0,
    )
    assert isinstance(result["invalidation_conditions"], list)
    assert len(result["invalidation_conditions"]) >= 1


def test_invalidation_conditions_with_support_20d():
    """有 support_20d → invalidation_conditions 包含支撐數值"""
    result = generate_action_plan(
        strategy_type="mid_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=75,
        resistance_20d=None,
        support_20d=880.0,
    )
    assert any("880.0" in c for c in result["invalidation_conditions"])


def test_upgrade_triggers_not_empty():
    """upgrade_triggers 不為空 list"""
    result = generate_action_plan(
        strategy_type="short_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=65,
        resistance_20d=950.0,
        support_20d=None,
    )
    assert isinstance(result["upgrade_triggers"], list)
    assert len(result["upgrade_triggers"]) >= 1


def test_downgrade_triggers_contain_ma20():
    """有 ma20 → downgrade_triggers 包含 MA20 數值"""
    result = generate_action_plan(
        strategy_type="short_term",
        entry_zone="900",
        stop_loss="880",
        flow_label="neutral",
        confidence_score=65,
        resistance_20d=None,
        support_20d=None,
        ma20=100.0,
    )
    assert any("100.0" in t for t in result["downgrade_triggers"])


def test_suggested_position_size_intraday_is_conservative():
    """盤中時 suggested_position_size 應為保守文字，不出現積極建議"""
    from ai_stock_sentinel.analysis.strategy_generator import generate_action_plan

    result = generate_action_plan(
        strategy_type="short_term",
        flow_label="institutional_accumulation",
        confidence_score=75,
        is_final=False,
        entry_zone="150-155",
        stop_loss="145",
        data_confidence=70,
        close=155, ma20=150,
    )
    assert result["max_position_pct"] == 0
    assert result["intraday_estimated_max_position_pct"] == 15
    pos_size = result.get("suggested_position_size", "")
    assert "盤中" in pos_size or "收盤確認" in pos_size, (
        f"盤中時應輸出保守提示，但得到：{pos_size}"
    )


def test_suggested_position_size_final_is_normal():
    """收盤後 is_final=True 時，suggested_position_size 不應出現『盤中』字樣"""
    from ai_stock_sentinel.analysis.strategy_generator import generate_action_plan

    result = generate_action_plan(
        strategy_type="short_term",
        flow_label="institutional_accumulation",
        confidence_score=75,
        is_final=True,
        entry_zone="150-155",
        stop_loss="145",
        data_confidence=70,
    )
    pos_size = result.get("suggested_position_size", "")
    assert "盤中" not in pos_size


# ─── calculate_action_plan_tag 行為不回歸 ────────────────────────────────────

def test_calculate_action_plan_tag_behavior_unchanged():
    """舊有 calculate_action_plan_tag 行為不回歸（向後相容）"""
    from ai_stock_sentinel.analysis.strategy_generator import calculate_action_plan_tag
    assert calculate_action_plan_tag(rsi14=25.0, flow_label="institutional_accumulation", confidence_score=80) == "opportunity"
    assert calculate_action_plan_tag(rsi14=75.0, flow_label="distribution", confidence_score=50) == "overheated"
    assert calculate_action_plan_tag(rsi14=25.0, flow_label="neutral", confidence_score=80) == "neutral"
    assert calculate_action_plan_tag(rsi14=None, flow_label="institutional_accumulation", confidence_score=80) == "neutral"


# ─── Phase 2: MACD 與布林通道對策略的影響 ────────────────────────────────────

def _base_tech_data(**overrides):
    """建立基礎技術資料 dict，可被覆寫。"""
    base = {
        "bias": 2.0,
        "rsi": 55.0,
        "close": 100.0,
        "ma5": 99.0,
        "ma20": 97.0,
        "ma60": 95.0,
        "support_20d": 94.0,
        "low_20d": 94.5,
        "sentiment_label": "neutral",
        "macd_data": None,
        "bb": None,
    }
    base.update(overrides)
    return base


def _fresh_anchors(**anchors):
    return {"freshness": "fresh", "anchors": {
        key: {"available": True, "avwap": value} for key, value in anchors.items()
    }}


def _assert_valid_entry(plan):
    assert plan["stop_loss_price"] < plan["entry_low"] <= plan["entry_high"] <= plan["chase_limit_price"]


@pytest.mark.parametrize("is_final", [True, False])
@pytest.mark.parametrize(("atr", "distance"), [(3.05, 6.1), (1.5, 3), (6, 12)])
def test_high_bias_uses_tight_stop_and_floors_budget(atr, distance, is_final):
    from ai_stock_sentinel.analysis.application.response_builder import build_response
    from ai_stock_sentinel.graph.nodes import strategy_node

    closes = [60.0] * 40 + [80.0] * 15 + [95.0] * 5
    result = strategy_node({
        "snapshot": {"recent_closes": closes, "current_price": 100,
                     "recent_highs": [v + atr / 2 for v in closes],
                     "recent_lows": [v - atr / 2 for v in closes]},
        "technical_profile": _profile_with_scores(primary=3, risk=0, secondary=1),
        "institutional_flow": {"flow_label": "institutional_accumulation"},
        "confidence_score": 75, "data_confidence": 100, "is_final": is_final,
        "prior_low_20d": 72, "atr_data": {"atr": atr, "atr_pct": atr},
    })
    risk = result["position_risk_plan"]
    assert result["strategy_type"] == "defensive_wait" and result["holding_period"] == "觀望"
    assert result["action_plan"]["conviction_level"] == "low"
    assert risk["chase_limit_price"] == 103.5
    assert risk["entry_low"] is None and risk["entry_high"] is None
    zone = f"拉回目標區低於硬性停損（{100 - distance:.2f}），暫無有效進場區間，先行觀望"
    assert result["entry_zone"] == result["action_plan"]["target_zone"] == zone
    legacy = build_response({"snapshot": {}, **result}).command_language_deprecated
    assert legacy["entry_zone"] == legacy["target_zone"] == zone
    assert legacy["suggested_position_size"] == risk["suggested_position_size"] == "0%"
    assert risk["stop_loss_basis"] == "atr_2x" and risk["stop_loss_price"] == 100 - distance
    assert risk["stop_distance_pct"] == distance
    assert risk["risk_budget_pct"] == 1
    assert risk["max_position_pct"] == 0
    assert risk["intraday_estimated_max_position_pct"] == 0
    assert all(result["action_plan"][key] == value for key, value in risk.items())
    assert "MA60" not in result["stop_loss"]
    assert "20-30%" not in result["action_plan"]["action"]


def test_position_budget_uses_actual_price_gap_before_display_rounding():
    plan = generate_action_plan("mid_term", "", "", None, 80, close=49.95, atr=1)
    assert plan["stop_loss_price"] == 47.95 and plan["stop_distance_pct"] == 4.0
    assert plan["max_position_pct"] == 24.5
    assert plan["max_position_pct"] * (49.95 - plan["stop_loss_price"]) / 49.95 <= 1
    _assert_valid_entry(plan)


@pytest.mark.parametrize("is_final", [True, False])
@pytest.mark.parametrize(("prices", "expected"), [
    ({"close": 96.14, "ma20": 93.13, "support_20d": 89.59, "bias": 3.23,
      "phase1_observation": _fresh_anchors(swing_low_60d=93.4)}, (93.87, 96.14)),
    ({"close": 100, "ma20": 94, "bias": 6.38, "atr": 3.05}, (94.37, 94.94)),
    ({"close": 100, "ma20": 99, "support_20d": 94, "bias": 1}, (98.01, 99)),
    ({"close": 100, "ma20": 110, "support_20d": 95}, (95, 103.5)),
])
def test_entry_clips_to_valid_structural_range(prices, expected, is_final):
    plan = generate_action_plan("mid_term", "舊買區", "", None, 80, is_final=is_final, **prices)
    assert plan["max_position_pct" if is_final else "intraday_estimated_max_position_pct"] > 0
    _assert_valid_entry(plan)
    assert (plan["entry_low"], plan["entry_high"]) == expected
    assert plan["target_zone"].endswith(f"{expected[0]:.2f}–{expected[1]:.2f}")
    if prices.get("bias", 0) > 5:
        assert plan["max_position_pct"] == (16 if is_final else 0)
        assert "MA20" in plan["target_zone"]


def test_invalid_entry_never_falls_back_to_supplied_target_zone():
    for prices in ({"close": 100, "bias": 19.4, "ma20": 83.75, "atr": 3.05},
                   {"close": 0.104, "atr": 0.002}):
        plan = generate_action_plan("mid_term", "舊買區", "", None, 80, is_final=False, **prices)
        assert plan["max_position_pct"] == plan["intraday_estimated_max_position_pct"] == 0
        assert plan["suggested_position_size"] == "0%" and plan["conviction_level"] == "low"
        assert plan["entry_low"] is None and plan["entry_high"] is None
        assert "暫無有效進場區間" in plan["target_zone"] and "舊買區" not in plan["target_zone"]


@pytest.mark.parametrize(("strategy", "confidence", "cap"), [
    ("mid_term", 80, 25), ("short_term", 80, 15), ("mid_term", 55, 8),
])
def test_every_hundredth_of_stop_distance_stays_within_budget(strategy, confidence, cap):
    # Check the loss using integer basis points rather than duplicating the sizing formula.
    for distance_bps in range(150, 1201):
        plan = generate_action_plan(strategy, "", "", None, confidence, close=100, atr=distance_bps / 200)
        assert plan["stop_distance_pct"] == distance_bps / 100
        assert plan["conviction_cap_pct"] == cap
        _assert_valid_entry(plan)
        half_steps = plan["max_position_pct"] * 2
        assert half_steps.is_integer() and 0 < half_steps <= cap * 2
        assert half_steps * distance_bps <= 20_000
        assert half_steps == cap * 2 or (half_steps + 1) * distance_bps > 20_000


def test_stop_filters_stale_unavailable_and_too_close_anchors():
    tech = {"close": 100, "atr_data": {"atr": 4, "atr_pct": 4}, "ma20": 95}
    local = _fresh_anchors(swing_low_60d=99, high_volume_60d=96, breakout_20d=94)
    phase = _fresh_anchors(breakout_20d=96.5)
    phase["anchors"]["breakout_20d"]["available"] = False
    result = generate_strategy(tech, None, local_signals={"avwap": local}, phase1_observation=phase)
    assert (result["stop_loss_basis"], result["stop_loss_price"]) == ("avwap", 96)
    local["freshness"] = "stale"
    fallback = generate_strategy(tech, None, local_signals={"avwap": local}, phase1_observation=phase)
    assert (fallback["stop_loss_basis"], fallback["stop_loss_price"]) == ("ma20_buffer", 93.58)
    phase["anchors"]["breakout_20d"]["available"] = True
    assert generate_strategy(tech, None, phase1_observation=phase)["stop_loss_price"] == 96.5


def test_stop_bounds_missing_prices_and_intraday_veto():
    near = generate_strategy({"close": float("nan"), "recent_closes": [100], "prior_low_20d": 100}, None)
    assert (near["entry_low"], near["entry_high"]) == (98.99, 100)
    assert (near["stop_loss_basis"], near["stop_loss_price"]) == ("noise_floor", 98.5)
    far = generate_strategy({"close": 100, "prior_low_20d": 72, "atr": 8}, None)
    assert (far["stop_loss_basis"], far["stop_loss_price"]) == ("max_stop_cap", 90)
    assert [flag["code"] for flag in far["red_flags"]] == ["wide_structure_stop"]
    assert far["red_flag_penalty"] == -3
    for context in ({"close": 0}, {"close": 100}, {"close": 100, "ma20": 97, "is_final": False,
                    "local_signals": {"fundamental": {"is_loss_making": True}}}):
        plan = generate_action_plan("mid_term", "區間", "防守", "neutral", 80, **context)
        assert plan["suggested_position_size"] == "0%" and plan["max_position_pct"] == 0


@pytest.mark.parametrize(("fundamental", "code", "points"), [
    ({"is_loss_making": True}, "loss_making", -15),
    ({"non_operating_earnings_reliance": True}, "non_operating_earnings_reliance", -15),
    ({"revenue_status": "available", "revenue_yoy_pct": -20}, "revenue_severe_contraction", -12),
    ({"revenue_status": "available", "revenue_contracting": True}, "revenue_severe_contraction", -12),
])
def test_fundamental_veto_overrides_bullish_setup(fundamental, code, points):
    from ai_stock_sentinel.graph.nodes import score_node, strategy_node
    from ai_stock_sentinel.analysis.application.response_builder import build_response

    state = {
        "snapshot": {"recent_closes": list(range(81, 101))},
        "institutional_flow": {"flow_label": "institutional_accumulation"},
        "technical_profile": _profile_with_scores(primary=4, risk=0, secondary=0),
        "is_final": True,
    }
    assert strategy_node(state)["strategy_type"] == "mid_term"
    baseline = score_node(state)
    state["local_signals"] = {"fundamental": fundamental}
    state.update(score_node(state))
    assert state["red_flag_penalty"] == points
    assert state["signal_confidence"] == state["confidence_score"] == baseline["signal_confidence"] + points
    result = build_response({**state, **strategy_node(state)})
    assert result.strategy_type == "defensive_wait" and result.holding_period == "觀望"
    assert result.risk_state == "risk_elevated" and result.action_plan["conviction_level"] == "low"
    assert result.action_plan["max_position_pct"] == 0 and result.action_plan["suggested_position_size"] == "0%"
    assert [(item["code"], item["severity"]) for item in result.red_flags] == [(code, "veto")]


def test_event_warnings_and_disposal_veto_do_not_double_count_attention():
    from ai_stock_sentinel.graph.nodes import score_node, strategy_node

    events = dict(is_attention=True, attention_date="2026-12-15", attention_reason="成交量異常",
                  upcoming_ex_dividend=True, ex_dividend_date="2026-12-25", days_to_ex_dividend=10,
                  rights_type="權息", cash_dividend_per_share=2.5, stock_dividend_ratio=0.1)
    state = {"local_signals": {"event_risk": events}, "is_final": True,
             "snapshot": {"recent_closes": list(range(81, 101))}}
    warnings = score_node(state)
    assert warnings["red_flag_penalty"] == -9
    attention, rights = warnings["red_flags"]
    assert attention["code"] == "attention_stock" and attention["severity"] == "warning"
    assert "2026-12-15" in attention["detail"] and "成交量異常" in attention["detail"]
    assert rights["code"] == "upcoming_ex_dividend_10d" and rights["severity"] == "warning"
    assert all(text in rights["detail"] for text in ("2026-12-25", "10", "2.5", "0.1"))
    events.update(is_disposal=True, disposal_status="upcoming", disposal_start_date="2026-12-16",
                  disposal_end_date="2026-12-21", disposal_measures="分盤撮合")
    state.update(score_node(state))
    assert state["red_flag_penalty"] == -19
    disposal, other = state["red_flags"]
    assert other == rights and disposal["code"] == "disposal_stock" and disposal["severity"] == "veto"
    assert all(text in disposal["detail"] for text in ("即將", "2026-12-16", "2026-12-21", "分盤撮合"))
    result = strategy_node(state)
    assert result["strategy_type"] == "defensive_wait" and result["action_plan"]["max_position_pct"] == 0


def test_warnings_stack_without_double_counting_or_using_missing_evidence():
    from ai_stock_sentinel.graph.nodes import score_node

    signals = {
        "active_etf": {"freshness": "fresh", "active_sell_fund_count": 2, "active_buy_fund_count": 0},
        "chip": {"major_holders_freshness": "fresh", "thousand_lot_delta_pct_pts": -1,
                 "lending_pressure": "elevated"},
        "fundamental": {"revenue_status": "unavailable", "revenue_yoy_pct": -30},
    }
    market = {"index_breadth_divergence": True, "market_risk_flags": ["index_breadth_divergence"],
              "regime": "risk_off"}
    state = {"local_signals": signals, "market_context": market}
    result = score_node(state)
    assert result["signal_confidence"] == 50 - 17 and result["red_flag_penalty"] == -17
    assert {flag["code"] for flag in result["red_flags"]} == {
        "active_etf_sync_sell", "major_holder_drop_lending_high", "market_breadth_or_risk_off",
    }
    for local, conviction, cap in ((None, "medium", 15), (signals, "low", 8)):
        plan = generate_action_plan("mid_term", "區間", "防守", "neutral", 80, close=100, ma20=98,
                                    market_context=market, local_signals=local, sentiment_label="positive")
        assert plan["conviction_level"] == conviction and plan["max_position_pct"] == cap
        _assert_valid_entry(plan)
        assert all("新聞" not in item for item in plan["thesis_points"])
    signals["fundamental"].update(is_loss_making=True, non_operating_earnings_reliance=True)
    assert score_node(state)["red_flag_penalty"] == -35
    signals["fundamental"].clear()
    signals["chip"]["major_holders_freshness"] = "stale"
    signals["active_etf"]["active_buy_fund_count"] = None
    assert score_node({"local_signals": signals})["red_flags"] == []
    expensive = generate_strategy(_base_tech_data(bias=8.01, fundamental_data={"pe_band": "expensive"}), None)
    assert expensive["red_flag_penalty"] == -5
    assert expensive["red_flags"][0]["code"] == "expensive_valuation_overheated"


def _bull_macd(line=1.5):
    return {"macd_line": line, "macd_signal": 1.0, "macd_hist": 0.5, "macd_bias": "bullish"}


def _bear_macd(line=-1.5):
    return {"macd_line": line, "macd_signal": -1.0, "macd_hist": -0.5, "macd_bias": "bearish"}


def _bb_near_upper(close=100.0):
    """布林通道：price 接近上軌"""
    return {"bollinger_mid": 95.0, "bollinger_upper": 101.0, "bollinger_lower": 89.0, "bollinger_bandwidth": 0.13}


def _bb_near_lower(close=100.0):
    """布林通道：price 接近下軌"""
    return {"bollinger_mid": 107.0, "bollinger_upper": 115.0, "bollinger_lower": 99.0, "bollinger_bandwidth": 0.15}


def test_macd_bearish_below_mid_forces_defensive():
    """MACD 翻空且價格失守布林中軌 → defensive_wait"""
    bb = {"bollinger_mid": 105.0, "bollinger_upper": 115.0, "bollinger_lower": 95.0, "bollinger_bandwidth": 0.19}
    tech = _base_tech_data(
        close=103.0,  # below mid=105
        bias=1.0,
        rsi=48.0,
        macd_data=_bear_macd(),
        bb=bb,
        sentiment_label="neutral",
    )
    strategy = generate_strategy(tech, {"flow_label": "neutral"})
    assert strategy["strategy_type"] == "defensive_wait"


def test_macd_bullish_near_upper_band_large_bias_forces_defensive():
    """MACD 翻多但價格接近上軌且 bias > 5 → 不追價，defensive_wait"""
    bb = {"bollinger_mid": 95.0, "bollinger_upper": 101.0, "bollinger_lower": 89.0, "bollinger_bandwidth": 0.13}
    tech = _base_tech_data(
        close=99.5,  # >= upper(101)*0.97=97.97, bias > 5
        bias=6.5,
        rsi=65.0,
        macd_data=_bull_macd(),
        bb=bb,
    )
    strategy = generate_strategy(tech, {"flow_label": "neutral"})
    assert strategy["strategy_type"] == "defensive_wait"


def test_bollinger_upper_alert_forces_defensive():
    """布林上軌 + RSI > 70 + BIAS > 10 → 強制防守"""
    bb = {"bollinger_mid": 95.0, "bollinger_upper": 101.0, "bollinger_lower": 89.0, "bollinger_bandwidth": 0.13}
    tech = _base_tech_data(
        close=100.5,  # >= upper(101)*0.99=99.99
        bias=11.0,
        rsi=75.0,
        macd_data=_bull_macd(),
        bb=bb,
    )
    strategy = generate_strategy(tech, {"flow_label": "neutral"})
    assert strategy["strategy_type"] == "defensive_wait"
    assert strategy["evidence_scores"]["bollinger_upper_alert"] is True


def test_near_lower_band_macd_shrinking_adds_score():
    """價格接近下軌且 MACD 柱狀體收縮（反彈觀察區）→ technical score 有加分"""
    from ai_stock_sentinel.analysis.strategy_generator import _compute_evidence_scores
    bb = {"bollinger_mid": 107.0, "bollinger_upper": 115.0, "bollinger_lower": 99.5, "bollinger_bandwidth": 0.15}
    # close 接近下軌
    macd_shrink = {"macd_line": -0.5, "macd_signal": -1.0, "macd_hist": -0.2, "macd_bias": "bearish"}
    scores_with = _compute_evidence_scores(
        bias=-5.0, rsi=35.0, close=100.0, ma5=103.0, ma20=107.0,
        sentiment_label="neutral", flow_label="neutral",
        macd_data=macd_shrink, bb=bb,
    )
    scores_without = _compute_evidence_scores(
        bias=-5.0, rsi=35.0, close=100.0, ma5=103.0, ma20=107.0,
        sentiment_label="neutral", flow_label="neutral",
    )
    assert scores_with.technical >= scores_without.technical


def test_existing_defensive_wait_rules_unchanged():
    """法人出貨扣分後未達試單門檻。"""
    tech = _base_tech_data(sentiment_label="positive")
    strategy = generate_strategy(tech, {"flow_label": "distribution"})
    assert strategy["strategy_type"] == "defensive_wait"


def test_existing_bias_over_10_defensive_unchanged():
    """bias > 10 → 仍強制 defensive_wait（既有規則不回歸）"""
    tech = _base_tech_data(bias=12.0)
    strategy = generate_strategy(tech, {"flow_label": "neutral"})
    assert strategy["strategy_type"] == "defensive_wait"


def test_macd_bullish_above_zero_contributes_to_mid_term():
    """MACD 多頭且零軸上方，配合法人積極與均線多頭 → 有機會升至 mid_term"""
    tech = _base_tech_data(
        bias=2.0,
        rsi=55.0,
        close=100.0,
        ma5=99.0,
        ma20=97.0,
        sentiment_label="positive",
        macd_data=_bull_macd(line=2.0),
        bb={"bollinger_mid": 95.0, "bollinger_upper": 105.0, "bollinger_lower": 85.0, "bollinger_bandwidth": 0.19},
    )
    strategy = generate_strategy(tech, {"flow_label": "institutional_accumulation"})
    assert strategy["strategy_type"] in ("mid_term", "short_term")
    assert strategy["strategy_type"] != "defensive_wait"


def test_evidence_scores_includes_bollinger_upper_alert_key():
    """evidence_scores 回傳 dict 應包含 bollinger_upper_alert 欄位"""
    tech = _base_tech_data()
    strategy = generate_strategy(tech, {"flow_label": "neutral"})
    assert "bollinger_upper_alert" in strategy["evidence_scores"]
