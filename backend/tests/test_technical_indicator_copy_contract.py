from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TECHNICAL_INDICATORS_SOURCE = ROOT / "frontend/src/lib/technicalIndicators.ts"
PORTFOLIO_TECHNICAL_EXPORT_SOURCE = ROOT / "frontend/src/features/portfolio/technicalExport.ts"

FORBIDDEN_INTERNAL_LAYER_TOKENS = [
    "technical_profile",
    "primary_score_inputs",
    "risk_overheat_filters",
    "secondary_evidence",
    "display_only",
    "score_summary",
    "capped_total",
    "technical_score",
    "confidence_score",
    "observation_score",
    "ranking_score",
    "action_plan",
    "recommended_action",
    "discipline_triggers",
    "Primary",
    "Risk",
    "Secondary",
    "Display-only",
    "bucket impact",
]

PORTFOLIO_FORBIDDEN_INTERNAL_TOKENS = [
    "technical_profile",
    "primary_score_inputs",
    "risk_overheat_filters",
    "secondary_evidence",
    "display_only",
    "score_summary",
    "capped_total",
    "technical_score",
    "bucket impact",
    "analysis_detail",
    "action_plan",
    "recommended_action",
    "discipline_triggers",
]

REQUIRED_NEUTRAL_COPY_TOKENS = [
    "客觀市場資料包", "資料狀態", "大盤環境", "個股近 20 日相對大盤",
    "價位結構與波段位階", "區間漲跌", "BIAS20", "RSI14", "AVWAP",
    "動能與波動", "量能與籌碼", "基本面估值", "TTM EPS", "三大法人",
    "千張大戶", "近 10 交易日價量序列", "資料邊界", "技術指標：資料不足",
]

FORBIDDEN_COMPOSITE_COPY_TOKENS = ["波動狀態", "訊號衝突", "綜合訊號強度", "技術分", "排序分"]

ALLOWED_COPY_FUNCTION_CALLS = {
    "getAnalyzeSymbolName", "buildDataStatus", "formatMarketContext",
    "buildMarketFacts", "formatFactLines", "formatRecentBars",
    "companionFacts", "formatAvwap", "getMarketCurrentPrice", "getAvailableSnapshotVolume",
}

IGNORED_JAVASCRIPT_CALLS = {
    "if",
    "join",
    "map",
}


def test_technical_indicator_copy_does_not_export_internal_layering_contract() -> None:
    source = TECHNICAL_INDICATORS_SOURCE.read_text(encoding="utf-8")

    hits = [token for token in FORBIDDEN_INTERNAL_LAYER_TOKENS if token in source]

    assert hits == []


def test_technical_indicator_copy_only_calls_approved_payload_helpers() -> None:
    function_body = _extract_function_body(
        TECHNICAL_INDICATORS_SOURCE.read_text(encoding="utf-8"),
        "buildTechnicalIndicatorsCopyText",
    )
    called_functions = {
        match.group(1)
        for match in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", function_body)
    }
    unexpected_calls = sorted(called_functions - ALLOWED_COPY_FUNCTION_CALLS - IGNORED_JAVASCRIPT_CALLS)

    assert unexpected_calls == []


def test_technical_indicator_copy_keeps_neutral_raw_context_payload() -> None:
    source = TECHNICAL_INDICATORS_SOURCE.read_text(encoding="utf-8")

    missing = [token for token in REQUIRED_NEUTRAL_COPY_TOKENS if token not in source]

    assert missing == []


def test_technical_indicator_copy_excludes_composite_judgments() -> None:
    source = TECHNICAL_INDICATORS_SOURCE.read_text(encoding="utf-8")

    hits = [token for token in FORBIDDEN_COMPOSITE_COPY_TOKENS if token in source]

    assert hits == []


def _extract_function_body(source: str, function_name: str) -> str:
    signature = f"function {function_name}"
    signature_index = source.index(signature)
    body_start = source.index("{", signature_index)
    depth = 0

    for index in range(body_start, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[body_start + 1:index]

    raise AssertionError(f"Could not find complete body for {function_name}")


def test_neutral_prompt_adds_balanced_questions_to_the_same_packet() -> None:
    source = TECHNICAL_INDICATORS_SOURCE.read_text(encoding="utf-8")
    prompt = _extract_function_body(source, "buildTechnicalIndicatorsNeutralPromptCopyText")
    for token in (
        "短波段（5–10 日）", "中波段（20–60 日）", "正面結構證據", "主要風險與反面理由",
        "關鍵攻防價位與觀察條件", "需自行確認的外部事件風險", "不可捏造",
    ):
        assert token in prompt
    assert "buildTechnicalIndicatorsCopyText(result, snapshot)" in prompt
    assert not re.search(r"(?:BIAS|RSI|R:R)[\d\s]*(?:[<>≤≥＝=]|大於|小於)|否決|買進|賣出|推薦|必買", prompt, re.I)
    calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", prompt))
    assert calls == {"buildTechnicalIndicatorsCopyText", "join"}
