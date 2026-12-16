"""generate_strategy：純 rule-based 策略建議生成器。

不呼叫 LLM，依據技術指標數值與籌碼標籤，以 evidence-based scoring 輸出策略建議，
供 strategy_node 使用。
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ai_stock_sentinel.calibration.forward_validation import number

# 策略類型常數
STRATEGY_SHORT_TERM = "short_term"
STRATEGY_MID_TERM = "mid_term"
STRATEGY_DEFENSIVE_WAIT = "defensive_wait"

# 持倉期間對應
_HOLDING_PERIOD_MAP: dict[str, str] = {
    STRATEGY_SHORT_TERM: "1-2 週",
    STRATEGY_MID_TERM: "1-3 個月",
    STRATEGY_DEFENSIVE_WAIT: "觀望",
}


@dataclass
class EvidenceScores:
    """保留舊欄位，現行策略只用技術、籌碼與風險。"""
    technical: int = 0
    flow: int = 0
    sentiment: int = 0
    risk_penalty: int = 0
    signal_conflict: bool = False
    bollinger_upper_alert: bool = False  # 貼上軌且 RSI/BIAS 過熱

    @property
    def total(self) -> int:
        return self.technical + self.flow + self.risk_penalty


def _compute_evidence_scores(
    *,
    bias: float | None,
    rsi: float | None,
    close: float | None,
    ma5: float | None,
    ma20: float | None,
    sentiment_label: str | None = None,  # compatibility only
    flow_label: str | None,
    macd_data: dict | None = None,
    bb: dict | None = None,
    kd_data: dict | None = None,
    adx_data: dict | None = None,
    obv_data: dict | None = None,
    atr_data: dict | None = None,
    mfi_data: dict | None = None,
    donchian_data: dict | None = None,
    flow_strength: str | None = None,
    dominant_buyer: str | None = None,
    dominant_seller: str | None = None,
    technical_profile: dict[str, Any] | None = None,
) -> EvidenceScores:
    """計算策略分類用的證據分數。"""
    scores = EvidenceScores()

    # ── 1. technical_evidence ──────────────────────────────────
    if technical_profile is not None:
        _apply_technical_profile_scores(scores, technical_profile)
    else:
        if _is_bullish_ma_alignment(close=close, ma5=ma5, ma20=ma20):
            scores.technical += 2
        if rsi is not None:
            if 45 <= rsi <= 65:
                scores.technical += 1
            elif rsi < 30:
                # 超賣且非明顯強弱趨勢 → 反彈候選
                scores.technical += 1
        if bias is not None and bias > 10:
            scores.technical -= 2

        # MACD 動能貢獻
        if macd_data is not None:
            macd_line = macd_data.get("macd_line")
            macd_bias_val = macd_data.get("macd_bias")
            macd_hist = macd_data.get("macd_hist")
            # MACD 翻多且零軸上方：偏多加分
            if macd_bias_val == "bullish" and macd_line is not None and macd_line > 0:
                scores.technical += 1
            # MACD 翻空且零軸下方：偏空扣分
            elif macd_bias_val == "bearish" and macd_line is not None and macd_line < 0:
                scores.technical -= 1
            # 柱狀體縮短但仍正值 → 動能減弱，小幅扣分
            elif (
                macd_hist is not None
                and macd_bias_val == "bullish"
                and macd_data.get("macd_signal") is not None
                and abs(macd_hist) < abs(macd_data.get("macd_signal", 1.0)) * 0.3
            ):
                scores.technical -= 1

        # 布林通道貢獻
        if bb is not None and close is not None:
            upper = bb.get("bollinger_upper")
            lower = bb.get("bollinger_lower")
            mid = bb.get("bollinger_mid")
            if upper is not None and lower is not None and mid is not None:
                band_range = upper - lower
                if band_range > 0:
                    # 接近下軌 + MACD 柱狀體縮短 → 反彈觀察區（小幅加分）
                    if close <= lower * 1.02:
                        if (
                            macd_data is not None
                            and macd_data.get("macd_hist") is not None
                            and abs(macd_data["macd_hist"]) < abs(macd_data.get("macd_signal", 1.0) or 1.0) * 0.5
                        ):
                            scores.technical += 1
                    # MACD 翻空且價格失守布林中軌：加重空頭扣分
                    if (
                        close < mid
                        and macd_data is not None
                        and macd_data.get("macd_bias") == "bearish"
                    ):
                        scores.risk_penalty -= 1

        # KD 低檔反轉 / 高檔轉弱
        if kd_data is not None:
            kd_signal = kd_data.get("kd_signal")
            kd_zone = kd_data.get("kd_zone")
            if kd_signal == "bullish_cross" and kd_zone == "oversold":
                scores.technical += 1
            elif kd_signal == "bearish_cross" and kd_zone == "overbought":
                scores.technical -= 1

        # ADX 趨勢濾網：強趨勢加權，弱趨勢降低追價信心
        if adx_data is not None:
            trend_strength = adx_data.get("trend_strength")
            trend_direction = adx_data.get("trend_direction")
            if trend_strength == "strong" and trend_direction == "bullish":
                scores.technical += 1
            elif trend_strength == "strong" and trend_direction == "bearish":
                scores.technical -= 1
            elif trend_strength == "weak" and scores.technical > 1:
                scores.technical -= 1

        # OBV 量價確認 / 背離
        if obv_data is not None:
            obv_signal = obv_data.get("obv_signal")
            if obv_signal == "price_volume_confirm":
                scores.technical += 1
            elif obv_signal in {"bearish_divergence", "price_volume_weak"}:
                scores.risk_penalty -= 1
            elif obv_signal == "bullish_divergence":
                scores.technical += 1

        if mfi_data is not None:
            mfi_signal = mfi_data.get("mfi_signal")
            if mfi_signal == "bullish_flow":
                scores.technical += 1
            elif mfi_signal == "overbought":
                scores.risk_penalty -= 1
            elif mfi_signal == "bearish_flow":
                scores.technical -= 1

        if donchian_data is not None:
            position = donchian_data.get("donchian_position")
            if position == "breakout_up":
                scores.technical += 1
            elif position == "breakdown_down":
                scores.risk_penalty -= 2

        if atr_data is not None and atr_data.get("volatility_level") == "high":
            scores.risk_penalty -= 1

    # ── 2. flow_evidence ──────────────────────────────────────
    if flow_label == "institutional_accumulation":
        scores.flow += 2
    elif flow_label == "distribution":
        scores.flow -= 2
    elif flow_label == "retail_chasing":
        scores.flow -= 2
    # neutral → 0

    if flow_strength == "strong" and flow_label == "institutional_accumulation":
        scores.flow += 1
    elif flow_strength == "strong" and flow_label in {"distribution", "retail_chasing"}:
        scores.flow -= 1

    if dominant_buyer == "trust":
        scores.flow += 1
    if dominant_seller in {"foreign", "trust"}:
        scores.flow -= 1

    # ── 3. risk_penalty ───────────────────────────────────────
    if technical_profile is None:
        # 價格過熱：bias 超高且 rsi 偏熱
        if bias is not None and bias > 15:
            scores.risk_penalty -= 1
        if rsi is not None and rsi > 70 and bias is not None and bias > 10:
            scores.risk_penalty -= 1

        # 布林上軌 + RSI 及 BIAS 同時過熱：強制防守旗標
        if bb is not None and close is not None:
            upper = bb.get("bollinger_upper")
            if (
                upper is not None
                and close >= upper * 0.99
                and rsi is not None and rsi > 70
                and bias is not None and bias > 10
            ):
                scores.bollinger_upper_alert = True
                scores.risk_penalty -= 2

    return scores


def _apply_technical_profile_scores(scores: EvidenceScores, technical_profile: dict[str, Any]) -> None:
    score_summary = technical_profile.get("score_summary")
    if not isinstance(score_summary, dict):
        return
    scores.technical += _int_value(score_summary.get("primary_score"))
    scores.technical += _int_value(score_summary.get("secondary_score"))
    scores.risk_penalty += _int_value(score_summary.get("risk_filter_score"))

    risk = technical_profile.get("risk_overheat_filters")
    if isinstance(risk, dict):
        bollinger = risk.get("bollinger_state")
        if isinstance(bollinger, dict) and _int_value(bollinger.get("impact")) <= -2:
            scores.bollinger_upper_alert = True


def _int_value(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def generate_strategy(
    technical_context_data: dict[str, Any],
    inst_data: dict[str, Any] | None,
    *,
    local_signals: dict | None = None,
    market_context: dict | None = None,
    phase1_observation: dict | None = None,
) -> dict[str, Any]:
    """純 rule-based 策略建議生成。

    Args:
        technical_context_data: 含技術指標的 dict，key 包含：
            - bias: float | None — BIAS %（乖離率）from MA20
            - rsi: float | None — RSI 值
            - close: float | None — 最新收盤價
            - ma5: float | None
            - ma20: float | None
            - support_20d: float | None — 近20日支撐位
            - prior_low_20d: float | None — 訊號日前已完成的 20 日低點
            - low_20d: float | None — 近20日最低收盤價
            - macd_data: dict | None — MACD 指標 dict（macd_line/signal/hist/bias）
            - bb: dict | None — 布林通道 dict（bollinger_mid/upper/lower/bandwidth）
            - kd_data: dict | None — KD 指標 dict（k/d/signal/zone）
            - adx_data: dict | None — ADX 指標 dict（adx/DI/trend_strength）
            - obv_data: dict | None — OBV 指標 dict（obv_signal）
        inst_data: 籌碼 dict，key 包含 flow_label 等，或 None。

    Returns:
        含以下 key 的 dict：
            - strategy_type: "short_term" | "mid_term" | "defensive_wait"
            - entry_zone: str
            - stop_loss: str
            - holding_period: "1-2 週" | "1-3 個月" | "觀望"
            - evidence_scores: dict — 各組分數（供除錯 / 前端顯示）
    """
    bias = number(technical_context_data.get("bias"))
    rsi: float | None = technical_context_data.get("rsi")
    close = resolve_close(technical_context_data)
    ma5: float | None = technical_context_data.get("ma5")
    ma20 = _positive(technical_context_data.get("ma20"))
    macd_data: dict | None = technical_context_data.get("macd_data")
    bb: dict | None = technical_context_data.get("bb")
    kd_data: dict | None = technical_context_data.get("kd_data")
    adx_data: dict | None = technical_context_data.get("adx_data")
    obv_data: dict | None = technical_context_data.get("obv_data")
    atr_data: dict | None = technical_context_data.get("atr_data")
    mfi_data: dict | None = technical_context_data.get("mfi_data")
    donchian_data: dict | None = technical_context_data.get("donchian_data")
    technical_profile = _canonical_technical_profile(technical_context_data.get("technical_profile"))

    flow_label: str | None = inst_data.get("flow_label") if inst_data else None
    flow_strength: str | None = inst_data.get("flow_strength") if inst_data else None
    dominant_buyer: str | None = inst_data.get("dominant_buyer") if inst_data else None
    dominant_seller: str | None = inst_data.get("dominant_seller") if inst_data else None

    scores = _compute_evidence_scores(
        bias=bias,
        rsi=rsi,
        close=close,
        ma5=ma5,
        ma20=ma20,
        flow_label=flow_label,
        macd_data=macd_data,
        bb=bb,
        kd_data=kd_data,
        adx_data=adx_data,
        obv_data=obv_data,
        atr_data=atr_data,
        mfi_data=mfi_data,
        donchian_data=donchian_data,
        flow_strength=flow_strength,
        dominant_buyer=dominant_buyer,
        dominant_seller=dominant_seller,
        technical_profile=technical_profile,
    )

    strategy_type = _determine_strategy_from_scores(
        scores=scores,
        bias=bias,
        close=close,
        ma5=ma5,
        ma20=ma20,
        macd_data=macd_data,
        bb=bb,
        technical_profile=technical_profile,
    )

    risk = assess_risk(
        technical_context_data, local_signals=local_signals,
        market_context=market_context, phase1_observation=phase1_observation,
    )
    if risk["entry_invalidated_by_stop"] or _has_veto(risk["red_flags"]):
        strategy_type = STRATEGY_DEFENSIVE_WAIT
    holding_period = _HOLDING_PERIOD_MAP[strategy_type]

    return {
        **risk,
        "strategy_type": strategy_type,
        "holding_period": holding_period,
        "evidence_scores": {
            "technical": scores.technical,
            "flow": scores.flow,
            "sentiment": scores.sentiment,
            "risk_penalty": scores.risk_penalty,
            "total": scores.total,
            "signal_conflict": scores.signal_conflict,
            "bollinger_upper_alert": scores.bollinger_upper_alert,
        },
    }


def _determine_strategy_from_scores(
    *,
    scores: EvidenceScores,
    bias: float | None,
    close: float | None,
    ma5: float | None,
    ma20: float | None,
    macd_data: dict | None = None,
    bb: dict | None = None,
    technical_profile: dict[str, Any] | None = None,
) -> str:
    """依 evidence scores 與 hard rules 決定策略類型。

    強制防守（hard rules）優先，再依分數分層。
    """
    # ── Hard rules：強制 defensive_wait ──────────────────────
    # 嚴重過熱（bias > 10）直接觀望
    if technical_profile is None and bias is not None and bias > 10:
        return STRATEGY_DEFENSIVE_WAIT

    # 布林上軌 + RSI + BIAS 三重過熱：強制防守（已在 risk_penalty 計算，這裡再加 hard rule）
    if scores.bollinger_upper_alert:
        return STRATEGY_DEFENSIVE_WAIT

    # MACD 翻空且價格失守布林中軌：偏防守（降為最多 short_term，若分數不足則 defensive_wait）
    macd_bearish_below_mid = False
    if (
        technical_profile is None
        and macd_data is not None
        and macd_data.get("macd_bias") == "bearish"
        and bb is not None
        and close is not None
        and bb.get("bollinger_mid") is not None
        and close < bb["bollinger_mid"]
    ):
        macd_bearish_below_mid = True

    # ── Score-based classification ────────────────────────────
    total = scores.total

    # mid_term：分數高 + 無嚴重風險
    # 要求 flow 分數為正（法人積極）且均線多頭排列
    # MACD 翻空且失守中軌時不允許進入 mid_term
    if (
        total >= 4
        and scores.flow > 0
        and _is_bullish_ma_alignment(close=close, ma5=ma5, ma20=ma20)
        and not macd_bearish_below_mid
    ):
        return STRATEGY_MID_TERM

    # MACD 翻多但價格偏離上軌過大（近上軌 + bias > 5）→ 不直接追價，改為觀望等回測
    if (
        technical_profile is None
        and macd_data is not None
        and macd_data.get("macd_bias") == "bullish"
        and bb is not None
        and close is not None
        and bb.get("bollinger_upper") is not None
        and close >= bb["bollinger_upper"] * 0.97
        and bias is not None and bias > 5
    ):
        return STRATEGY_DEFENSIVE_WAIT

    if total >= 2 and not macd_bearish_below_mid:
        return STRATEGY_SHORT_TERM

    # 預設觀望
    return STRATEGY_DEFENSIVE_WAIT


def _is_bullish_ma_alignment(
    *,
    close: float | None,
    ma5: float | None,
    ma20: float | None,
) -> bool:
    """判斷是否滿足多頭均線排列：close > ma5 > ma20。

    只有三者均不為 None 時才進行比較；任一為 None 則回傳 False。
    """
    if close is None or ma5 is None or ma20 is None:
        return False
    return close > ma5 > ma20


def _canonical_technical_profile(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return value if isinstance(value.get("score_summary"), dict) else None


def _positive(value: Any) -> float | None:
    parsed = number(value)
    return parsed if parsed is not None and parsed > 0 else None


def resolve_close(data: Mapping[str, Any]) -> float | None:
    closes = data.get("recent_closes") or []
    return (_positive(data.get("close")) or _positive(data.get("current_price"))
            or (_positive(closes[-1]) if isinstance(closes, (list, tuple)) and closes else None))


def _entry_zone(
    close: float | None, bias: float | None, ma20: float | None, support: float | None,
    stop: float | None, chase_limit: float | None,
) -> tuple[float | None, float | None, str]:
    label = "觀察區"
    overheated = bias is not None and bias > 5
    if overheated and ma20:
        low, high = ma20 * 0.99, ma20 * 1.01
        label = f"拉回 MA20（{ma20:.2f}）觀察"
    elif support and ma20:
        low, high = sorted((support, ma20))
    elif close:
        low, high = close * 0.98, close
    else:
        return None, None, "價格資料不足，等待確認觀察區"
    low, high = round(low, 2), round(high, 2)
    if stop is not None and close is not None and chase_limit is not None:
        min_entry_above_stop = round(stop + max(0.01, stop * 0.005), 2)
        if min_entry_above_stop > round(close, 2):
            return None, None, f"現價與硬性停損（{stop:.2f}）過近，暫無有效進場區間，先行觀望"
        if high < min_entry_above_stop:
            if overheated:
                return None, None, f"拉回目標區低於硬性停損（{stop:.2f}），暫無有效進場區間，先行觀望"
            low, high = min_entry_above_stop, round(close, 2)
        else:
            high = min(high, chase_limit)
            low = round(min(high, max(low, min_entry_above_stop)), 2)
    return low, high, f"{label} {low:.2f}–{high:.2f}"


_STOP_LABELS = {
    "prior_low_20d": "近 20 日低點下方 1%",
    "avwap": "AVWAP 支撐",
    "atr_2x": "兩倍平均真實波幅",
    "ma20_buffer": "MA20 下方 1.5%",
    "max_stop_cap": "結構支撐偏遠，限制停損距離",
    "noise_floor": "保留波動緩衝",
}


def _structural_stop(
    close: float, low: float | None, ma20: float | None,
    atr: float | None, atr_pct: float | None, avwap_sources: tuple[dict, dict],
) -> tuple[float | None, str | None]:
    minimum = min(8.0, max(1.5, 0.8 * (atr_pct or 0)))
    candidates: list[tuple[float, str]] = []
    if low:
        candidates.append((low * 0.99, "prior_low_20d"))
    for source in avwap_sources:
        if source.get("freshness") != "fresh":
            continue
        anchors = source.get("anchors") or {}
        for key in ("high_volume_60d", "swing_low_60d", "breakout_20d"):
            anchor = anchors.get(key) or {}
            price = _positive(anchor.get("avwap"))
            if anchor.get("available") is True and price and close * .88 <= price <= close * .985:
                candidates.append((price, "avwap"))
    atr_stop = close - 2 * atr if atr else 0.0
    if atr:
        candidates.append((atr_stop, "atr_2x"))
    if ma20 and close >= ma20:
        candidates.append((ma20 * .985, "ma20_buffer"))

    below = [(price, basis) for price, basis in candidates if 0 < price < close]
    if not below:
        return None, None
    # Compare unrounded prices. Round only the chosen stop, then size against that price.
    floor_price = close * (1 - minimum / 100)
    eligible = [(price, basis) for price, basis in below if close * .88 <= price <= floor_price]
    if eligible:
        price, basis = max(eligible, key=lambda item: item[0])
    elif any(price > floor_price for price, _ in below):
        price, basis = floor_price, "noise_floor"
    else:
        price, basis = max(atr_stop, close * .90), "max_stop_cap"
    rounded = round(price, 2)
    return (rounded, basis) if 0 < rounded < close else (None, None)


def _has_veto(flags: list[dict]) -> bool:
    return any(flag["severity"] == "veto" for flag in flags)


EVENT_FLAG_PENALTIES = {"disposal_stock": -15, "attention_stock": -5, "upcoming_ex_dividend_10d": -4}


def _distribution_detail(event: dict) -> str:
    day = event.get("ex_dividend_date") or "日期待確認"
    remaining = event.get("days_to_ex_dividend")
    detail = f"預定 {day} 除{event.get('rights_type') or '權息'}"
    if remaining is not None:
        detail += f"（剩餘 {remaining} 天）"
    cash = number(event.get("cash_dividend_per_share"))
    ratio = number(event.get("stock_dividend_ratio"))
    if cash is not None:
        detail += f"，每股現金股利 {cash:g} 元"
    if ratio is not None:
        detail += f"，配股率 {ratio:g}"
    return detail + "，留意價格調整與稅費影響"


def evaluate_red_flags(
    *, local_signals: dict, market_context: dict, fundamental_data: dict,
    bias: float | None, stop_loss_basis: str | None,
) -> tuple[list[dict[str, str]], int]:
    """Only verified evidence can trigger a flag. Each rule scores at most once."""
    flags: list[dict[str, str]] = []
    penalty = 0

    def add(code: str, severity: str, points: int, title: str, detail: str) -> None:
        nonlocal penalty
        flags.append({"code": code, "severity": severity, "title": title, "detail": detail})
        penalty += points

    fundamental = local_signals.get("fundamental") or {}
    if fundamental.get("is_loss_making") is True:
        add("loss_making", "veto", -15, "近期財報虧損", "近期財報虧損，尚無單季轉盈證據")
    if fundamental.get("non_operating_earnings_reliance") is True:
        add("non_operating_earnings_reliance", "veto", -15, "獲利依賴業外", "稅後有盈餘，但本業營業利益未轉正")
    yoy = number(fundamental.get("revenue_yoy_pct"))
    if fundamental.get("revenue_status") == "available" and (
        fundamental.get("revenue_contracting") is True or (yoy is not None and yoy <= -20)
    ):
        add("revenue_severe_contraction", "veto", -12, "月營收重摔", "月營收較去年同期下滑至少 20%")

    event = local_signals.get("event_risk") or {}
    if event.get("is_disposal") is True:
        status = "已公告即將進入" if event.get("disposal_status") == "upcoming" else "目前處於"
        start = event.get("disposal_start_date") or "起日待確認"
        end = event.get("disposal_end_date") or "迄日待確認"
        measures = str(event.get("disposal_measures") or "請依公告確認交易限制")[:160]
        add("disposal_stock", "veto", EVENT_FLAG_PENALTIES["disposal_stock"], "處置股交易管制",
            f"{status}處置期間（{start} 至 {end}），{measures}")
    elif event.get("is_attention") is True:
        day = event.get("attention_date") or "近期"
        reason = str(event.get("attention_reason") or "交易異常")[:120]
        add("attention_stock", "warning", EVENT_FLAG_PENALTIES["attention_stock"], "注意股異常波動警示",
            f"{day} 公告列為注意股，{reason}")
    if event.get("upcoming_ex_dividend") is True:
        add("upcoming_ex_dividend_10d", "warning", EVENT_FLAG_PENALTIES["upcoming_ex_dividend_10d"],
            "近 10 日除權息預告", _distribution_detail(event))

    etf = local_signals.get("active_etf") or {}
    sells = number(etf.get("active_sell_fund_count"))
    if (etf.get("freshness") == "fresh" and sells is not None and sells >= 2
            and number(etf.get("active_buy_fund_count")) == 0):
        add("active_etf_sync_sell", "warning", -6, "主動式 ETF 同步減持", "多檔主動式 ETF 減持且沒有增持")
    chip = local_signals.get("chip") or {}
    delta = number(chip.get("thousand_lot_delta_pct_pts"))
    if (chip.get("major_holders_freshness") == "fresh" and delta is not None and delta < 0
            and chip.get("lending_pressure") == "elevated"):
        add("major_holder_drop_lending_high", "warning", -6, "大戶減持", "千張大戶比重下降且借券壓力偏高")
    if (market_context.get("index_breadth_divergence") is True
            or "index_breadth_divergence" in (market_context.get("market_risk_flags") or [])
            or market_context.get("regime") == "risk_off"):
        add("market_breadth_or_risk_off", "warning", -5, "大盤風險升高", "大盤與櫃買廣度背離或市場轉向避險")
    if bias is not None and bias > 8 and "expensive" in (fundamental.get("pe_band"), fundamental_data.get("pe_band")):
        add("expensive_valuation_overheated", "warning", -5, "估值與股價偏熱", "估值昂貴且高於 MA20 超過 8%")
    if stop_loss_basis == "max_stop_cap":
        add("wide_structure_stop", "warning", -3, "結構支撐偏遠", "結構支撐距現價超過 12%，已限制停損距離")
    return flags, max(-35, penalty)


def assess_risk(
    tech: dict, *, local_signals: dict | None = None, market_context: dict | None = None,
    phase1_observation: dict | None = None,
) -> dict[str, Any]:
    """Combine price levels and Radar evidence identically for scoring and strategy."""
    signals = local_signals if local_signals is not None else tech.get("local_signals") or {}
    market = market_context if market_context is not None else tech.get("market_context") or {}
    phase = phase1_observation if phase1_observation is not None else tech.get("phase1_observation") or {}
    close = resolve_close(tech)
    bias = number(tech.get("bias"))
    ma20 = _positive(tech.get("ma20"))
    prior = _positive(tech.get("prior_low_20d"))
    support = _positive(tech.get("support_20d"))
    chase_limit = round(close * 1.035, 2) if close else None
    stop = basis = raw_distance_pct = None
    description = "價格或結構資料不足，暫無有效停損價"
    if close:
        atr_data = tech.get("atr_data") or {}
        stop, basis = _structural_stop(
            close, prior or support or _positive(tech.get("low_20d")), ma20,
            _positive(atr_data.get("atr")) or _positive(tech.get("atr")),
            _positive(atr_data.get("atr_pct")) or _positive(tech.get("atr_pct")),
            (signals.get("avwap") or {}, phase),
        )
        if stop and basis:
            raw_distance_pct = (close - stop) / close * 100.0
            description = f"{stop:.2f}（{_STOP_LABELS[basis]}，距現價 -{raw_distance_pct:.1f}%）"
    entry_low, entry_high, zone = _entry_zone(close, bias, ma20, support or prior, stop, chase_limit)
    flags, penalty = evaluate_red_flags(
        local_signals=signals, market_context=market, fundamental_data=tech.get("fundamental_data") or {},
        bias=bias, stop_loss_basis=basis,
    )
    return {
        "entry_zone": zone, "entry_low": entry_low, "entry_high": entry_high,
        "entry_invalidated_by_stop": stop is not None and entry_low is None,
        "chase_limit_price": chase_limit,
        "stop_loss": description, "stop_loss_price": stop, "stop_loss_basis": basis,
        "raw_distance_pct": raw_distance_pct,
        "stop_distance_pct": round(raw_distance_pct, 2) if raw_distance_pct is not None else None,
        "red_flags": flags, "red_flag_penalty": penalty,
    }


def generate_action_plan(
    strategy_type: str,
    entry_zone: str,
    stop_loss: str,
    flow_label: str | None,
    confidence_score: int | None,
    resistance_20d: float | None = None,
    support_20d: float | None = None,
    data_confidence: int | None = None,
    is_final: bool = True,
    rsi: float | None = None,
    sentiment_label: str | None = None,
    bias: float | None = None,
    close: float | None = None,
    ma5: float | None = None,
    ma20: float | None = None,
    *,
    local_signals: dict | None = None,
    market_context: dict | None = None,
    phase1_observation: dict | None = None,
    fundamental_data: dict | None = None,
    prior_low_20d: float | None = None,
    low_20d: float | None = None,
    atr_data: dict | None = None,
    atr: float | None = None,
    atr_pct: float | None = None,
    risk_assessment: dict | None = None,
) -> dict:
    """由 strategy_type / flow_label / confidence_score 推導 action_plan 各欄位。

    純 rule-based Python，不呼叫 LLM。
    包含 evidence-based 說明欄位：thesis_points、upgrade_triggers、
    downgrade_triggers、invalidation_conditions、conviction_level、suggested_position_size。
    """
    risk = risk_assessment or assess_risk(
        {"bias": bias, "close": close, "ma20": ma20, "support_20d": support_20d,
         "prior_low_20d": prior_low_20d, "low_20d": low_20d, "atr_data": atr_data,
         "atr": atr, "atr_pct": atr_pct, "fundamental_data": fundamental_data},
        local_signals=local_signals, market_context=market_context, phase1_observation=phase1_observation,
    )
    flags = risk["red_flags"]
    if risk["entry_invalidated_by_stop"] or _has_veto(flags):
        strategy_type = STRATEGY_DEFENSIVE_WAIT
    conviction_level = _determine_conviction_level(
        strategy_type=strategy_type,
        confidence_score=confidence_score,
        data_confidence=data_confidence,
        is_final=is_final,
    )

    warnings = sum(flag["severity"] == "warning" for flag in flags)
    if warnings >= 2:
        conviction_level = "low"
    elif warnings and conviction_level == "high":
        conviction_level = "medium"
    position = _position_risk_plan(risk, strategy_type, conviction_level, is_final)
    suggested_position_size = position["suggested_position_size"]

    # ── action text ───────────────────────────────────────────
    if strategy_type == "defensive_wait":
        action = "觀望（待訊號明確再試單）"
    elif not is_final:
        action = "盤中觀察，收盤確認前不建新倉"
    else:
        label = "分批佈局" if strategy_type == "mid_term" else "短線試單"
        action = (f"{label}（{suggested_position_size}）" if position["max_position_pct"]
                  else f"缺少有效停損價，暫不{label}")

    # ── breakeven_note ────────────────────────────────────────
    breakeven_note = (
        "當帳面獲利達 5% 時，建議停損位上移至入場成本價" if strategy_type == "mid_term" else None
    )

    # ── momentum_expectation ──────────────────────────────────
    if flow_label == "institutional_accumulation":
        base = "強（法人集結中）"
        if resistance_20d is not None:
            momentum = f"{base}；若突破 {resistance_20d:.1f} 壓力則動能轉強"
        else:
            momentum = base
    elif flow_label == "distribution":
        base = "弱（法人出貨中）"
        if support_20d is not None:
            momentum = f"{base}；若跌破 {support_20d:.1f} 支撐則轉向 Bearish"
        else:
            momentum = base
    else:
        base = "中性"
        if resistance_20d is not None and support_20d is not None:
            momentum = f"{base}；若突破 {resistance_20d:.1f} 則動能轉強，若跌破 {support_20d:.1f} 則轉弱"
        else:
            momentum = base

    # ── thesis_points ─────────────────────────────────────────
    thesis_points = _build_thesis_points(
        flow_label=flow_label,
        rsi=rsi,
        bias=bias,
        close=close,
        ma5=ma5,
        ma20=ma20,
    )

    # ── upgrade / downgrade / invalidation triggers ───────────
    upgrade_triggers = _build_upgrade_triggers(
        strategy_type=strategy_type,
        flow_label=flow_label,
        resistance_20d=resistance_20d,
    )
    downgrade_triggers = _build_downgrade_triggers(
        strategy_type=strategy_type,
        flow_label=flow_label,
        support_20d=support_20d,
        ma20=ma20,
    )
    invalidation_conditions = _build_invalidation_conditions(
        support_20d=support_20d,
        ma20=ma20,
        flow_label=flow_label,
    )

    return {
        **position,
        "position_risk_plan": position,
        "action": action,
        "target_zone": (
            risk["entry_zone"] if risk["entry_low"] is not None or risk["entry_invalidated_by_stop"] else entry_zone
        ),
        "defense_line": risk["stop_loss"] if risk["stop_loss_price"] is not None else stop_loss,
        "momentum_expectation": momentum,
        "breakeven_note": breakeven_note,
        "conviction_level": conviction_level,
        "thesis_points": thesis_points,
        "upgrade_triggers": upgrade_triggers,
        "downgrade_triggers": downgrade_triggers,
        "invalidation_conditions": invalidation_conditions,
    }


def _determine_conviction_level(
    *,
    strategy_type: str,
    confidence_score: int | None,
    data_confidence: int | None,
    is_final: bool,
) -> str:
    """依策略類型 + 信心分數 + 資料品質 + 盤中/收盤 決定 conviction_level。

    Guardrails：
    - confidence_score < 60 → 不得高於 low
    - data_confidence < 60 → 不得高於 low
    - is_final = False（盤中）→ 最積極只能到 medium
    - defensive_wait → 固定 low
    """
    if strategy_type == "defensive_wait":
        return "low"

    # 基礎 conviction
    if strategy_type == "mid_term":
        base = "high"
    else:  # short_term
        base = "medium"

    # Guardrail：信心不足 → 降到 low
    if confidence_score is not None and confidence_score < 60:
        base = "low"
    if data_confidence is not None and data_confidence < 60:
        base = "low"

    # Guardrail：盤中 → 最高 medium
    if not is_final and base == "high":
        base = "medium"

    return base


def _position_risk_plan(risk: dict, strategy_type: str, conviction: str, is_final: bool) -> dict:
    cap = {"high": 25.0, "medium": 15.0, "low": 8.0}[conviction]
    budget = 1.0
    distance = _positive(risk["raw_distance_pct"])
    size = 0.0
    suggestion = "0%"
    if (distance and not risk["entry_invalidated_by_stop"]
            and strategy_type != STRATEGY_DEFENSIVE_WAIT and not _has_veto(risk["red_flags"])):
        capped = min(cap, budget / distance * 100.0)
        size = math.floor(capped * 2 + 1e-9) / 2
        if is_final:
            suggestion = f"上限 {size:.1f}%（單筆風險 {budget:g}% ÷ 停損 {distance:.1f}%）"
        else:
            suggestion = f"盤中暫估（收盤確認前不建新倉，收盤預估上限 {size:.1f}%）"
    plan = {key: risk[key] for key in (
        "entry_low", "entry_high", "chase_limit_price", "stop_loss_price", "stop_loss_basis",
        "stop_distance_pct", "red_flags", "red_flag_penalty",
    )}
    plan.update(
        risk_budget_pct=budget, conviction_cap_pct=cap, max_position_pct=size if is_final else 0.0,
        suggested_position_size=suggestion,
    )
    if not is_final or risk["entry_invalidated_by_stop"]:
        plan["intraday_estimated_max_position_pct"] = size
    return plan


def _build_thesis_points(
    *,
    flow_label: str | None,
    rsi: float | None,
    bias: float | None,
    close: float | None,
    ma5: float | None,
    ma20: float | None,
) -> list[str]:
    """從已知訊號建立 2-4 條支持理由。"""
    points: list[str] = []

    if flow_label == "institutional_accumulation":
        points.append("法人籌碼偏多（持續吸籌）")
    elif flow_label == "distribution":
        points.append("法人籌碼偏空（出貨中）")

    if _is_bullish_ma_alignment(close=close, ma5=ma5, ma20=ma20):
        points.append("均線維持多頭排列（close > MA5 > MA20）")
    elif close is not None and ma20 is not None and close < ma20:
        points.append("價格跌破 MA20，短線趨勢偏弱")

    if rsi is not None:
        if rsi < 30:
            points.append(f"RSI 處於超賣區間（{rsi:.1f}），具反彈潛力")
        elif 45 <= rsi <= 65:
            points.append(f"RSI 處於健康動能區（{rsi:.1f}）")
        elif rsi > 70:
            points.append(f"RSI 偏高（{rsi:.1f}），追價風險較大")

    if bias is not None and bias > 10:
        points.append(f"乖離率偏高（{bias:.1f}%），建議等待拉回")

    if not points:
        return ["資料不足，無法列出具體支持理由"]

    return points[:4]  # 最多 4 條


def _build_upgrade_triggers(
    *,
    strategy_type: str,
    flow_label: str | None,
    resistance_20d: float | None,
) -> list[str]:
    """建立升級觸發條件。"""
    triggers: list[str] = []

    if resistance_20d is not None:
        triggers.append(f"突破近 20 日壓力（{resistance_20d:.1f}）且量能同步放大")
    else:
        triggers.append("突破近期壓力且量能同步放大")

    if flow_label != "institutional_accumulation":
        triggers.append("法人轉為持續買超（連續 3 日以上）")

    if strategy_type == "defensive_wait":
        triggers.append("訊號衝突解除，技術指標回歸健康區間")

    return triggers


def _build_downgrade_triggers(
    *,
    strategy_type: str,
    flow_label: str | None,
    support_20d: float | None,
    ma20: float | None,
) -> list[str]:
    """建立降級觸發條件。"""
    triggers: list[str] = []

    if ma20 is not None:
        triggers.append(f"跌破 MA20（{ma20:.1f}）")
    else:
        triggers.append("跌破 MA20")

    if flow_label != "distribution":
        triggers.append("法人轉賣超（出貨訊號出現）")

    if support_20d is not None:
        triggers.append(f"跌破近 20 日支撐（{support_20d:.1f}）")

    return triggers


def _build_invalidation_conditions(
    *,
    support_20d: float | None,
    ma20: float | None,
    flow_label: str | None,
) -> list[str]:
    """建立失效條件：出現任一條件代表原判斷失效，需重新評估。"""
    conditions: list[str] = []

    if support_20d is not None:
        conditions.append(f"跌破近 20 日支撐（{support_20d:.1f}）")
    else:
        conditions.append("跌破近期重要支撐")

    if ma20 is not None:
        conditions.append(f"RSI 快速轉弱且價格失守 MA20（{ma20:.1f}）")
    else:
        conditions.append("RSI 快速轉弱且價格失守 MA20")

    if flow_label == "institutional_accumulation":
        conditions.append("法人由買超轉為持續賣超")

    return conditions


def calculate_action_plan_tag(
    rsi14: float | None,
    flow_label: str | None,
    confidence_score: int | None,
) -> str:
    """純 rule-based，依固定優先序判斷行動建議燈號。

    任一輸入為 None → 降級為 "neutral"。

    opportunity：rsi14 < 30 AND flow_label = "institutional_accumulation" AND confidence_score > 70
    overheated ：rsi14 > 70 AND flow_label = "distribution"
    neutral    ：其餘（含部分命中）
    """
    if rsi14 is None or flow_label is None or confidence_score is None:
        return "neutral"
    if rsi14 < 30 and flow_label == "institutional_accumulation" and confidence_score > 70:
        return "opportunity"
    if rsi14 > 70 and flow_label == "distribution":
        return "overheated"
    return "neutral"
