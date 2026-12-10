"""Export paired historical packets offline. JSON lists are caller-curated mature samples.

is_final describes the quote session, not forward maturity. SQLite requires a
validation result or an explicit maturity marker. Only the answer key contains outcomes.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_stock_sentinel.technical.profile import build_technical_profile_from_snapshot

NA = "—"
FORBIDDEN = re.compile(
    r"\bv[12]\b|v1_legacy|v2_6d_pure_data|technical_profile|technical_score|confidence_score|"
    r"observation_score|ranking_score|action_plan|primary_score_inputs|score_summary|"
    r"recommended_action|discipline_triggers|realized_outcomes|買進|推薦|必買",
    re.IGNORECASE,
)
PROMPT = """請僅依據以下客觀資料分析，不可捏造未提供的事件或數據。
請區分「短波段（5–10 日）」與「中波段（20–60 日）」視角，分別整理：
(1) 正面結構證據
(2) 主要風險與反面理由
(3) 關鍵攻防價位與觀察條件
(4) 需自行確認的外部事件風險"""

RUBRIC = """# 離線 A/B 品質盲測檢核表

1. 保管者留存 answer_key.json。評估者只接收 blind_packets.json，每次在獨立對話提供一份封包。固定模型、設定與問題，兩份都用純資料或都用附提問版，關閉連網查詢。每份至少獨立回答兩次。
2. 解盲前逐份記下短波段（5–10 日）與中波段（20–60 日）的方向（偏強／偏弱／盤整／資料不足）、引用數字、失效條件及原文。評估者只依當時提供的資料核對。
3. 評分鎖定後才解盲，按版本並列分子、分母、比率與成對差異。後驗報酬僅供另外回顧，缺少結果的樣本註明未提供。

| 指標 | 計算方式 |
| --- | --- |
| 資料誤讀／幻覺率 | 有任一事實錯誤的回答數 ÷ 回答數。逐項核對盤中與收盤、行情日與指標日、缺值與零，以及是否捏造未提供的事件。 |
| 短／中波段結論一致性 | 各期間分開計算，同一版本同一樣本重複回答方向一致的樣本數 ÷ 重複評估樣本數。另記同一樣本 A/B 方向是否一致。 |
| 風險與失效條件辨識力 | 先從封包標記可核對的支撐距離、過熱乖離、量能／籌碼背離及大盤逆風。正確引用證據並說出可觀察失效條件的項數 ÷ 可核對項數。缺資料時應指出限制，分母為零記「不適用」。 |

| 樣本 | A/B | 回合 | 短／中波段方向 | 誤讀及原句 | 辨識項／可核對項 | 數據、日期與失效條件 |
| --- | --- | --- | --- | --- | --- | --- |
| | | | | | | |
"""

TREND = {"rising": "上升", "falling": "下降", "flat": "盤整"}
MACD = {
    "accelerating_bullish": "多方動能擴張",
    "bullish_fading": "多方動能收斂",
    "accelerating_bearish": "空方動能擴張",
    "bearish_recovering": "空方動能收斂",
    "flat": "動能持平",
}
VOLUME_STATE = {"intraday_cumulative": "盤中累計", "full_day": "全日"}
ANCHORS = {"breakout_20d": "20日突破", "swing_low_60d": "60日低點", "high_volume_60d": "60日大量"}


def obj(value):
    return value if isinstance(value, dict) else {}


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def fmt(value, digits=2, suffix="", signed=False):
    value = number(value)
    if value is None:
        return NA
    sign = "+" if signed and value > 0 else ""
    return f"{sign}{value:.{digits}f}{suffix}"


def pct(value, digits=2):
    return fmt(value, digits, "%", signed=True)


def quantity(value):
    value = number(value)
    return f"{value:,.3f}".rstrip("0").rstrip(".") if value is not None else NA


def price_text(value, symbol):
    value = number(value)
    if value is None:
        return NA
    if value > 0 and symbol.upper().endswith((".TW", ".TWO")):
        for ceiling, tick, digits in (
            (10, 0.01, 2),
            (50, 0.05, 2),
            (100, 0.1, 1),
            (500, 0.5, 1),
            (1000, 1, 0),
            (math.inf, 5, 0),
        ):
            if value < ceiling:
                return fmt(math.floor(value / tick + 0.5) * tick, digits)
    return f"{value:,.6f}".rstrip("0").rstrip(".")


def date_text(value, missing=NA):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return missing


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt.astimezone(ZoneInfo("Asia/Taipei")) if dt.tzinfo else None


def label(mapping, value, default=NA):
    return mapping.get(value, default) if isinstance(value, str) else default


def session(sample):
    return {True: "收盤快照", False: "盤中快照", None: "快照狀態未確認"}[sample.get("is_final")]


def indicators(sample):
    snapshot = sample["snapshot"]
    raw = obj(sample.get("technical_indicators"))
    # Older caches may have precomputed legacy fields but no six-dimension
    # series. Extend them only from the very same dated daily-bar series.
    dates = snapshot.get("recent_close_dates")
    if raw and (
        "recent_ohlcv" in raw or not dates or date_text(dates[-1]) == NA or dates[-1] != raw.get("indicator_data_date")
    ):
        return raw
    profile = build_technical_profile_from_snapshot(snapshot, is_final=sample.get("is_final") is True)
    rebuilt = (profile or {}).get("technical_indicators", {})
    if raw and rebuilt:
        return {**rebuilt, **raw, "input_context": obj(rebuilt.get("input_context")) | obj(raw.get("input_context"))}
    return raw or rebuilt


def quote(snapshot, symbol, *, legacy=False):
    market = number(snapshot.get("market_current_price"))
    current = market if market and market > 0 else number(snapshot.get("current_price"))
    current = current if current and current > 0 else None
    # v1 selects the quote fields by source. v2 also requires a usable MIS price.
    mis = snapshot.get("market_current_price_source") == "twse_mis" and (legacy or bool(market and market > 0))
    prefix = "market_" if mis else ""
    time = timestamp(snapshot.get(prefix + "quote_time"))
    day = date_text(snapshot.get("market_trade_date")) if mis else NA
    if time:
        day = time.date().isoformat()
    ohl = [number(snapshot.get(prefix + "day_" + field)) for field in ("open", "high", "low")]
    prices = [price_text(v if v and v > 0 else None, symbol) for v in ohl]
    return current, mis, day, " / ".join(prices) if any(p != NA for p in prices) else NA


def available_snapshot_volume(snapshot, metrics):
    context = obj(metrics.get("input_context"))
    sources = (snapshot.get("volume_source"), context.get("volume_source"))
    if "unavailable" in sources or context.get("volume_status") == "unavailable":
        return None
    if not any(source in ("realtime", "history_fallback") for source in sources):
        return None
    value = number(snapshot.get("volume"))
    return value if value is not None and value >= 0 else None


def ratio(value, base):
    value, base = number(value), number(base)
    return value / base if value is not None and base and base > 0 else None


def anchors(sample, price):
    obs = obj(sample.get("phase1_observation"))
    quality = obj(obs.get("data_quality"))
    usable = (
        obs.get("symbol") == sample["symbol"]
        and obs.get("freshness") == "fresh"
        and not (obs.get("missing_reason") or quality.get("missing_reason") or quality.get("blocking"))
    )
    rows = []
    for key, name in ANCHORS.items():
        anchor = obj(obj(obs.get("anchors")).get(key))
        value = number(anchor.get("avwap"))
        if not usable or anchor.get("available") is False or not value or value <= 0:
            rows.append((name, NA))
            continue
        distance = (price / value - 1) * 100 if price else None
        estimate = "，日資料估算" if anchor.get("estimated") or quality.get("estimated") else ""
        rows.append((name, f"{fmt(value)}（距離 {pct(distance)}{estimate}）"))
    return rows


def market_text(m):
    position = {True: "上方", False: "未高於均線", None: "位階未提供"}.get(m.get("above_ma20"))
    state = label(
        {"stable": "波動平穩", "normal": "波動正常", "elevated": "波動升高", "high": "高波動"},
        m.get("volatility_state"),
        "波動未提供",
    )
    benchmark = "資料未提供"
    if any(m.get(k) is not None for k in ("close", "above_ma20", "ma20")):
        symbol = m.get("index_symbol")
        if not isinstance(symbol, str) or not re.fullmatch(r"[\w.^-]{1,40}", symbol):
            symbol = "大盤"
        stale = "，資料落後" if m.get("freshness") == "stale" else ""
        benchmark = (
            f"{symbol} {fmt(m.get('close'))}（MA20 {fmt(m.get('ma20'))}，{position}，"
            f"{state}，資料日 {date_text(m.get('data_date'))}{stale}）"
        )
    relative = pct(m.get("relative_strength_20d_pct"))
    if relative == NA:
        relative = label(
            {
                "benchmark_history_missing": "缺大盤歷史",
                "insufficient_aligned_dates": "對齊交易日不足",
                "invalid_window_prices": "區間價格無效",
            },
            m.get("relative_strength_missing_reason"),
            "缺比較資料",
        )
        relative = f"未提供（{relative}）"
    elif m.get("aligned_window_end"):
        relative += f"（截至 {date_text(m['aligned_window_end'])}）"
    return f"{benchmark}｜個股近 20 日相對大盤：{relative}"


def flow_text(flow):
    if not flow:
        return "資料未提供"
    actors = []
    for key, name in (("foreign", "外資"), ("trust", "投信"), ("dealer", "自營")):
        values = " / ".join(quantity(flow.get(f"{key}_net_{n}d")) for n in (1, 5))
        days = number(flow.get(key + "_consecutive_buy_days"))
        streak = f"（連買 {days} 日）" if key != "dealer" and days is not None else ""
        actors.append(f"{name} {values}{streak}")
    unit = label({"lots": "張", "shares": "股"}, flow.get("unit"), "單位未提供")
    return (
        f"近1日 / 近5日（{unit}）：{'｜'.join(actors)}｜合計連買 / 連賣 "
        f"{fmt(flow.get('consecutive_buy_days'), 0)} / {fmt(flow.get('consecutive_sell_days'), 0)} 日"
        f"（{date_text(flow.get('data_date'), '資料日未提供')}）"
    )


def missing_dimensions(sample, metrics, current, ohl, day, anchor_rows, bars):
    gaps = []
    if current is None:
        gaps.append("現價")
    if NA in ohl:
        gaps.append("行情開高低")
    if day == NA:
        gaps.append("行情交易日")
    context = obj(metrics.get("input_context"))
    volume = available_snapshot_volume(sample["snapshot"], metrics)
    if volume is None:
        gaps.append("成交量")

    def check(name, data, keys):
        if any(data.get(k) is None for k in keys.split()):
            gaps.append(name)

    if metrics:
        check("指標日", metrics, "indicator_data_date")
        if context.get("hlc_status") == "unavailable":
            gaps.append("日線高低收")
        if context.get("volume_status") == "unavailable":
            gaps.append("成交量序列")
        check("區間漲跌", metrics, "return_5d_pct return_10d_pct return_20d_pct return_60d_pct")
        check("均線結構", metrics, "ma5 ma20 ma60 ma20_slope_pct_5d ma60_slope_pct_10d bias20")
        check(
            "區間價位",
            metrics,
            "prior_low_20d prior_high_20d distance_to_prior_low_20d_pct distance_to_prior_low_20d_atr "
            "distance_to_prior_high_20d_pct high_60d low_60d range_position_60d_pct distance_to_high_60d_pct",
        )
        check(
            "動能與波動",
            metrics,
            "rsi14 macd_line macd_signal macd_hist macd_hist_trend adx dmi_plus dmi_minus "
            "atr atr_pct atr_pct_percentile_60d bollinger_bandwidth_percentile_60d",
        )
        check(
            "量能與OBV",
            {**metrics, "volume": volume},
            "volume avg_volume_20 avg_volume_60 obv_trend_20d obv_trend_mid_long",
        )
        if not bars:
            gaps.append("近10日價量")
        elif len(bars) < 10 or any(
            bar.get(k) is None
            for bar in bars
            for k in ("date", "open", "high", "low", "close", "change_pct", "volume", "volume_ratio_20")
        ):
            gaps.append("近10日價量不全")
    else:
        gaps.append("技術指標")
    if any(value == NA for _, value in anchor_rows):
        gaps.append("AVWAP")
    flow = obj(sample.get("institutional_flow"))
    check(
        "法人籌碼",
        flow,
        "foreign_net_1d foreign_net_5d trust_net_1d trust_net_5d dealer_net_1d dealer_net_5d "
        "unit consecutive_buy_days consecutive_sell_days",
    )
    check("融資", flow, "margin_delta margin_balance_delta_pct")
    check(
        "千張大戶",
        obj(sample.get("chip_stability_context")),
        "thousand_lot_holder_ratio thousand_lot_holder_ratio_delta_pp",
    )
    market = obj(sample.get("market_context"))
    check("大盤", market, "close above_ma20 volatility_state")
    check("相對大盤", market, "relative_strength_20d_pct")
    check("基本面估值", obj(sample.get("fundamental_data")), "ttm_eps pe_current pe_percentile dividend_yield")
    if context.get("consistency_issues"):
        gaps.append("指標一致性待核對")
    return gaps


def _modern_packet(sample, metrics):
    snapshot = sample["snapshot"]
    context = obj(metrics.get("input_context"))
    current, mis, day, ohl = quote(snapshot, sample["symbol"])
    flow, chip, fund, market = (
        obj(sample.get(k))
        for k in ("institutional_flow", "chip_stability_context", "fundamental_data", "market_context")
    )

    def n(key, digits=2):
        return fmt(metrics.get(key), digits)

    def p(key, digits=2):
        return pct(metrics.get(key), digits)

    change = number(snapshot.get("change_percent"))
    if change is None:
        raw_ratio = ratio(snapshot.get("current_price"), snapshot.get("previous_close"))
        change = (raw_ratio - 1) * 100 if raw_ratio and raw_ratio > 0 else None
    confirmation = {True: "已收盤確認", False: "尚未收盤確認", None: "收盤狀態未確認"}.get(
        context.get("indicator_close_confirmed")
    )
    limit = label({"limit_up": "（漲停）", "limit_down": "（跌停）"}, snapshot.get("price_limit_status"), "")
    quote_price = price_text(current, sample["symbol"])
    price = quote_price + ("（TWSE MIS 即時）" if mis else "") + limit
    indicator_day = date_text(metrics.get("indicator_data_date"), "未提供")
    status = f"{session(sample)}（指標日K截至 {indicator_day}，{confirmation}）"
    if mis:
        status += f"｜即時價來源：TWSE MIS（{quote_price}）{limit}，行情日 {day if day != NA else '未提供'}，未納入日K重算"
    elif day != NA and day != indicator_day:
        status += f"｜行情日 {day}"
    anchor_rows = anchors(sample, current)
    avwap = "資料未提供"
    if any(value != NA for _, value in anchor_rows):
        avwap = "｜".join(f"{name} {value}" for name, value in anchor_rows)
        avwap += f"（資料日 {date_text(obj(sample.get('phase1_observation')).get('data_date'))}）"
    vol = available_snapshot_volume(snapshot, metrics)
    volume_text = f"{quantity(vol)} 股" if vol is not None else "資料不足"
    vol_ratios = " / ".join(fmt(ratio(vol, metrics.get(f"avg_volume_{window}")), suffix="x") for window in (20, 60))
    averages = [metrics.get("avg_volume_20"), metrics.get("avg_volume_60")]
    avg_text = " / ".join(map(quantity, averages)) if any(number(v) is not None for v in averages) else "資料不足"
    margin = quantity(flow.get("margin_delta"))
    if margin != NA and flow.get("unit"):
        margin += " " + label({"lots": "張", "shares": "股"}, flow.get("unit"), "單位未提供")

    def percentile(key):
        return fmt(metrics.get(key), 1, " 百分位") if number(metrics.get(key)) is not None else "資料不足"

    chip_rows = [
        ("三大法人", flow_text(flow)),
        (
            "融資餘額變化",
            f"{margin}（{pct(flow.get('margin_balance_delta_pct'))}，資料日 {date_text(flow.get('data_date'))}）",
        ),
        (
            "千張大戶",
            (f"持股 {fmt(chip.get('thousand_lot_holder_ratio'), suffix='%')}｜週變動 "
            f"{fmt(chip.get('thousand_lot_holder_ratio_delta_pp'), suffix=' pp', signed=True)}（資料日 {date_text(chip.get('as_of_date'))}）"),
        ),
    ]
    valuation_rows = [
        (
            "TTM EPS",
            (f"{fmt(fund.get('ttm_eps'))}｜PE {fmt(fund.get('pe_current'))}（歷史分位 "
            f"{fmt(fund.get('pe_percentile'), suffix='%')}）｜殖利率 {fmt(fund.get('dividend_yield'), suffix='%')}"),
        ),
        ("資料邊界", "本資料包不含新聞、財報／法說日程、除權息與處置股公告。"),
    ]
    sections = [
        (
            "1. 價位結構與波段位階",
            [
                ("現價", f"{price}｜行情開／高／低 {ohl}｜原始快照日漲跌 {pct(change)}"),
                ("區間漲跌", "｜".join(f"{t}日 {p(f'return_{t}d_pct')}" for t in (5, 10, 20, 60))),
                (
                    "均線結構",
                    (f"MA5 {n('ma5')}｜MA20 {n('ma20')}（5日斜率 {p('ma20_slope_pct_5d', 3)}）｜"
                    f"MA60 {n('ma60')}（10日斜率 {p('ma60_slope_pct_10d', 3)}）｜BIAS20 {p('bias20')}"),
                ),
                (
                    "前20日關鍵價位",
                    (f"支撐 {n('prior_low_20d')}（日K距支撐 {p('distance_to_prior_low_20d_pct')}，"
                    f"{n('distance_to_prior_low_20d_atr')} ATR）｜壓力 {n('prior_high_20d')}（日K距壓力 {p('distance_to_prior_high_20d_pct')}）"),
                ),
                (
                    "60日區間",
                    f"高 {n('high_60d')}（日K距高點 {p('distance_to_high_60d_pct')}）｜低 {n('low_60d')}｜區間位置 {fmt(metrics.get('range_position_60d_pct'), suffix='%')}",
                ),
                ("AVWAP", avwap),
            ],
        ),
        (
            "2. 動能與波動",
            [
                ("RSI14", n("rsi14")),
                (
                    "MACD",
                    (f"線 / 訊號 / 柱體 {n('macd_line', 3)} / {n('macd_signal', 3)} / {n('macd_hist', 3)}｜"
                    f"3日變化 {label(MACD, metrics.get('macd_hist_trend'))}（截至 {date_text(metrics.get('macd_trend_data_date'))}）"),
                ),
                ("ADX", f"{n('adx')}（+DI {n('dmi_plus')} / -DI {n('dmi_minus')}）"),
                (
                    "ATR14",
                    (f"{n('atr')}（ATR% {fmt(metrics.get('atr_pct'), suffix='%')}，60日 {percentile('atr_pct_percentile_60d')}）｜"
                    f"布林帶寬 60日 {percentile('bollinger_bandwidth_percentile_60d')}"),
                ),
            ],
        ),
        (
            "3. 量能與籌碼",
            [
                (
                    "成交量",
                    (f"{volume_text}（{date_text(context.get('volume_data_date'), '資料日未提供')}，{label(VOLUME_STATE, context.get('volume_state'), '狀態未確認')}）｜"
                    f"20／60 日均成交量 {avg_text} 股｜量／全日均量 {vol_ratios}"),
                ),
                (
                    "OBV",
                    f"20日 {label(TREND, metrics.get('obv_trend_20d'))}｜中長期 {label(TREND, metrics.get('obv_trend_mid_long'))}",
                ),
                *chip_rows,
            ],
        ),
        ("4. 基本面估值", valuation_rows),
    ]
    market_line = market_text(market)
    bars = (metrics.get("recent_ohlcv") or [])[-10:]
    gaps = missing_dimensions(sample, metrics, current, ohl, day, anchor_rows, bars)
    header = [
        f"# {sample['symbol']} {sample['symbol_name']}｜客觀市場資料包",
        f"- 資料狀態：{status}｜缺口：{'、'.join(gaps) or '無'}",
        f"- 大盤環境：{market_line}",
    ]
    if not metrics:
        rows = [("技術指標", "資料不足"), ("AVWAP", avwap), *chip_rows, *valuation_rows]
        return "\n".join([*header, *(f"- {name}：{value}" for name, value in rows)]), gaps
    lines = []
    for section, rows in sections:
        lines.append("## " + section)
        for name, value in rows:
            lines.append(f"- {name}：{value}")
    lines.append("## 5. 近 10 交易日價量序列")
    if bars:
        lines += ["| 日期 | 開 | 高 | 低 | 收 | 漲跌% | 量/20均 |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for bar in bars:
            cells = [
                date_text(bar.get("date")),
                *(fmt(bar.get(k)) for k in ("open", "high", "low", "close")),
                pct(bar.get("change_pct")),
                fmt(bar.get("volume_ratio_20"), suffix="x"),
            ]
            lines.append("| " + " | ".join(cells) + " |")
    else:
        lines.append("- 近 10 交易日價量序列：資料不足")
    return "\n".join(header + lines), gaps


def render_v2_6d_packet(sample):
    return _modern_packet(sample, indicators(sample))[0]


def legacy_channel_states(metrics, context, price, day):
    upper, lower = number(metrics.get("donchian_upper")), number(metrics.get("donchian_lower"))
    position = "資料不足，無法比較"
    if None not in (price, upper, lower):
        if price > upper:
            position = "高於唐奇安上緣"
        elif price < lower:
            position = "低於唐奇安下緣"
        elif price == upper:
            position = "觸及唐奇安上緣，尚未突破"
        elif price == lower:
            position = "觸及唐奇安下緣，尚未跌破"
        else:
            position = "現價位於唐奇安通道內"
    baseline = date_text(context.get("breakout_baseline_through"))
    if day == NA:
        event = "無法確認（行情交易日未知）；僅可計算價格位置"
    elif baseline == NA or day <= baseline:
        event = "無法確認（行情未晚於突破基準日期）"
    elif None in (price, upper, lower):
        event = "無法確認（價格或通道資料不足）"
    elif lower <= price <= upper:
        event = "快照價未越界，未形成突破"
    elif (
        context.get("breakout_close_confirmed") is True
        and day == metrics.get("indicator_data_date")
        and price == context.get("indicator_close")
    ):
        event = "收盤價已越界；新交叉事件仍需前次價格確認"
    else:
        event = "快照價已越界，尚未收盤確認；新突破事件仍需前次價格確認"
    return position, event


def legacy_bollinger(metrics, price):
    upper, lower = number(metrics.get("bollinger_upper")), number(metrics.get("bollinger_lower"))
    if price is not None:
        if upper is not None and price > upper:
            return "高於上軌"
        if lower is not None and price < lower:
            return "低於下軌"
        if upper is not None and lower is not None:
            if upper <= lower:
                return "區間平坦"
            if price >= upper * 0.99:
                return "接近上軌"
            if price <= lower * 1.01:
                return "接近下軌"
            return "中軌上方" if price >= (upper + lower) / 2 else "中軌下方"
    return label(
        {
            "near_upper": "接近上軌",
            "above_mid": "中軌上方",
            "below_mid": "中軌下方",
            "near_lower": "接近下軌",
            "flat": "通道平坦",
        },
        metrics.get("bollinger_position"),
    )


def _legacy_packet(sample, metrics):
    snapshot = sample["snapshot"]
    context = obj(metrics.get("input_context"))
    current, mis, day, ohl = quote(snapshot, sample["symbol"], legacy=True)
    day_i = date_text(metrics.get("indicator_data_date"))
    compare = "資料不足，無法核對"
    if day != NA and day_i != NA:
        compare = "同一交易日" if day == day_i else "不同交易日；日線指標未以所列現價重算"
    raw_mode = context.get("indicator_mode")
    mode = label({"intraday_estimate": "日線盤中暫估", "completed_daily": "完整日線收盤"}, raw_mode, "未確認")
    macd_note = "單日增減收盤狀態未確認。"
    if raw_mode == "intraday_estimate":
        macd_note = "單日增減為盤中暫估，尚未收盤確認；三日分類另使用完整日K。"
    elif raw_mode == "completed_daily" and context.get("indicator_close_confirmed") is True:
        delta = fmt(metrics.get("macd_hist_change_1d"), 3, signed=True)
        macd_note = f"MACD 僅使用截至 {day_i} 的完整日K，"
        macd_note += f"單日增減 {delta} 已收盤確認。" if delta != NA else "單日增減資料不足。"

    def n(key, digits=2):
        return fmt(metrics.get(key), digits)

    def pair(a, b):
        return f"{n(a)} / {n(b)}"

    def at(key):
        t = timestamp(snapshot.get(key))
        return t.strftime("%Y-%m-%d %H:%M:%S +08:00") if t else "未提供"

    obv_days = fmt(context.get("obv_lookback"), 0)
    volume = available_snapshot_volume(snapshot, metrics)
    change = fmt(ratio(volume, metrics.get("avg_volume_20")), suffix=" 倍")
    comparison = change + "（不是同時段量比）" if change != NA else NA
    k, d = number(metrics.get("kd_k")), number(metrics.get("kd_d"))
    order = NA if k is None or d is None else "K > D" if k > d else "K < D" if k < d else "K = D"
    channel, event = legacy_channel_states(metrics, context, current, day)
    history_source = label(
        {"yfinance": "yfinance", "taiwan_daily_bars": "taiwan_daily_bars"}, context.get("history_source")
    )
    adjustment = label({"auto_adjust": "auto_adjust", "unadjusted": "unadjusted"}, context.get("price_adjustment"))
    kd_event = label(
        {"bullish_cross": "黃金交叉", "bearish_cross": "死亡交叉", "neutral": "無新交叉"},
        metrics.get("kd_signal"),
        "無法更新",
    )
    if context.get("indicator_mode") == "intraday_estimate" and metrics.get("kd_signal") != "neutral":
        kd_event = f"盤中{kd_event}（尚未收盤確認）"
    rows = [("股票名稱", sample["symbol_name"]), ("股票代碼", sample["symbol"]), ("行情狀態", session(sample))]
    if not metrics:
        rows.append(("技術指標", "資料不足"))
    else:
        rows += [
            (
                "現價",
                price_text(current, sample["symbol"])
                + ("（TWSE MIS 即時）" if mis else "")
                + label({"limit_up": "（漲停）", "limit_down": "（跌停）"}, snapshot.get("price_limit_status"), ""),
            ),
            ("行情開／高／低", ohl),
            ("行情交易日", day if day != NA else "未提供"),
            ("行情／指標日期核對", compare),
            ("行情時間", at("market_quote_time" if mis else "quote_time")),
            ("原始快照擷取時間（非成交時間）", at("fetched_at")),
            ("歷史完整日K截至", date_text(context.get("history_completed_through"))),
            ("指標所屬交易日", day_i),
            ("指標狀態", mode),
            ("即時價是否納入指標重算", "否（另外取得的行情價未併入原始日K）"),
            (
                "指標模式",
                label(
                    {"intraday_estimate": "當日日線盤中暫估", "completed_daily": "僅使用已完成日線"}, raw_mode, "未確認"
                ),
            ),
            (
                "指標日K收盤確認",
                {True: "是", False: "否", None: "未確認"}.get(context.get("indicator_close_confirmed")),
            ),
            ("原始快照參考價", fmt(context.get("breakout_reference_price"))),
            ("指標末根日K收盤／盤中價", fmt(context.get("indicator_close"))),
            ("指標輸入", "使用原始日K序列；未把另外取得的即時現價塞入序列重算。"),
            (
                "日線高低收輸入",
                label(
                    {"complete": "齊全（以指標資料日為準）", "unavailable": "不完整，依賴高低價的指標無法更新"},
                    context.get("hlc_status"),
                ),
            ),
            ("突破事件", event),
            ("突破比較說明", "以所列現價比較完整日K基準；即時越界不代表收盤突破。"),
            ("突破基準截至", date_text(context.get("breakout_baseline_through"))),
            ("KD 排列", order),
            ("前一交易日 K／D", pair("kd_previous_k", "kd_previous_d")),
            ("＋DI／−DI", pair("dmi_plus", "dmi_minus")),
            (
                "OBV 訊號判定期間",
                f"比較末根與 {obv_days} 個交易日前的價格與 OBV 淨變化，非獨立資金流入證據。" if obv_days != NA else NA,
            ),
            (
                "成交量單位／來源",
                "股／"
                + label(
                    {"realtime": "原始行情快照", "history_fallback": "沿用歷史日線量"}, context.get("volume_source")
                ),
            ),
            (
                "成交量資料日／狀態",
                date_text(context.get("volume_data_date")) + " / " + label(VOLUME_STATE, context.get("volume_state")),
            ),
            (
                "20日均量口徑",
                label(
                    {"intraday_estimate": "完整日均量，排除當日未完成日K", "completed_daily": "包含最新完整日K"},
                    context.get("indicator_mode"),
                ),
            ),
            ("快照成交量／20日完整日均量", comparison),
            ("日線來源／價格還原", f"{history_source} / {adjustment}"),
            ("MA20 5日斜率公式", "(MA20[t] / MA20[t-5] - 1) × 100%；t 為完整日K末日"),
            ("MA60 10日斜率公式", "(MA60[t] / MA60[t-10] - 1) × 100%；t 為完整日K末日"),
            (
                "一致性檢查",
                "待核對"
                if context.get("consistency_issues")
                else "可檢查項目通過；缺資料項目不視為通過"
                if context.get("consistency_issues") == []
                else "未執行",
            ),
            ("成交量", fmt(volume, 0)),
            ("20／60 日均成交量", pair("avg_volume_20", "avg_volume_60")),
            ("均線 MA5/20/60", " / ".join(n(k) for k in ("ma5", "ma20", "ma60"))),
            ("近20根指標日K最高/最低（含末根）", pair("high_20d", "low_20d")),
            ("前20個完整交易日最高/最低（突破基準）", pair("prior_high_20d", "prior_low_20d")),
            ("60 日最高/最低", pair("high_60d", "low_60d")),
            ("布林通道位階", legacy_bollinger(metrics, current)),
            (
                "MACD 方向",
                label({"bullish": "多方動能", "bearish": "空方動能", "neutral": "中性"}, metrics.get("macd_bias")),
            ),
            ("MA20 5日斜率", pct(metrics.get("ma20_slope_pct_5d"), 3)),
            ("MA60 10日斜率", pct(metrics.get("ma60_slope_pct_10d"), 3)),
            ("MACD 柱體 3日淨變化／股價", pct(metrics.get("macd_hist_slope_pct_3d"), 4)),
            ("MACD 動能變化（3日）", label(MACD, metrics.get("macd_hist_trend"))),
            ("ATR% 60日分位", n("atr_pct_percentile_60d", 1)),
            ("布林帶寬 60日分位", n("bollinger_bandwidth_percentile_60d", 1)),
            ("KD 本次交叉", kd_event),
            (
                "KD 區間",
                label({"oversold": "低檔區", "overbought": "高檔區", "neutral": "中性區"}, metrics.get("kd_zone")),
            ),
            (
                "ADX 趨勢強度",
                label(
                    {"strong": "趨勢明確", "neutral": "趨勢中等", "weak": "趨勢偏弱"}, metrics.get("adx_trend_strength")
                ),
            ),
            (
                "DMI 方向",
                label(
                    {"bullish": "多方趨勢", "bearish": "空方趨勢", "neutral": "中性"},
                    metrics.get("adx_trend_direction"),
                ),
            ),
            (
                "OBV 訊號",
                label(
                    {
                        "price_volume_confirm": "量價確認",
                        "bearish_divergence": "量價背離",
                        "bullish_divergence": "低檔承接",
                        "price_volume_weak": "量價轉弱",
                        "neutral": "中性",
                    },
                    metrics.get("obv_signal"),
                ),
            ),
            ("OBV 20 日趨勢", label(TREND, metrics.get("obv_trend_20d"))),
            ("OBV 中長期趨勢", label(TREND, metrics.get("obv_trend_mid_long"))),
            (
                "ATR 波動",
                label({"high": "高波動", "medium": "中波動", "low": "低波動"}, metrics.get("volatility_level")),
            ),
            (
                "MFI 資金流量訊號",
                label(
                    {
                        "overbought": "資金過熱",
                        "oversold": "資金低檔",
                        "bullish_flow": "資金偏多",
                        "bearish_flow": "資金偏弱",
                        "neutral": "中性",
                    },
                    metrics.get("mfi_signal"),
                ),
            ),
            ("唐奇安通道位階", channel),
            ("布林上軌", n("bollinger_upper")),
            ("布林中軌", n("bollinger_mid")),
            ("布林下軌", n("bollinger_lower")),
            ("MACD 線", n("macd_line", 3)),
            ("MACD 訊號線", n("macd_signal", 3)),
            ("MACD 動能柱狀體", n("macd_hist", 3)),
            ("MACD 柱體／原始快照價", pct(metrics.get("macd_hist_pct"), 4)),
            ("KD K/D", pair("kd_k", "kd_d")),
            ("ADX", n("adx", 1)),
            ("OBV 累積值參考", n("obv", 0)),
            ("指標資料日／前一交易日", f"{day_i} / {date_text(metrics.get('indicator_previous_date'))}"),
            ("MACD 前一交易日柱體（同序列）", n("macd_hist_previous", 3)),
            ("MACD 柱體單日增減", n("macd_hist_change_1d", 3)),
            ("MACD 三日分類資料日", date_text(metrics.get("macd_trend_data_date"))),
            ("MACD 三交易日前資料日", date_text(metrics.get("macd_trend_previous_date"))),
            ("MACD 三日比較末柱（完整日K）", n("macd_trend_hist", 3)),
            ("MACD 三交易日前柱體（同序列）", n("macd_hist_3d_previous", 3)),
            ("MACD 三日淨變化", n("macd_hist_change_3d", 3)),
            ("MACD 三日正規化分母（比較末日收盤價）", n("macd_trend_price")),
            ("MACD 比較說明", f"三日分類不代表每天同向變化；{macd_note} 另外取得的即時行情未納入 MACD 重算。"),
            ("OBV 起算日（首筆歸零）", date_text(metrics.get("obv_start_date"))),
            ("OBV 前一交易日累積值（同序列）", n("obv_previous", 0)),
            ("OBV 單日增減（同序列）", n("obv_change_1d", 0)),
            ("OBV 訊號比較起日", date_text(metrics.get("obv_window_previous_date"))),
            ("OBV 比較起日收盤價", n("obv_window_previous_close")),
            ("OBV 比較末日收盤／盤中價", n("obv_window_close")),
            ("OBV 比較窗價格淨變化", pct(metrics.get("obv_window_price_change_pct"))),
            ("OBV 比較起日累積值（同序列）", n("obv_window_previous", 0)),
            ("OBV 比較窗淨變化", n("obv_window_change", 0)),
            ("OBV 比較說明", "累積值隨歷史起點與重算而變，請使用同序列增減，勿跨摘要相減。"),
            ("ATR / ATR%", n("atr") + " / " + pct(metrics.get("atr_pct"))),
            ("MFI", n("mfi", 1)),
            ("唐奇安通道上/下緣", pair("donchian_upper", "donchian_lower")),
        ]
    obs = obj(sample.get("phase1_observation"))
    if obs and obs.get("symbol", sample["symbol"]) == sample["symbol"]:
        legacy_anchors = {
            "swing_low_60d": "60 日波段低點 AVWAP",
            "breakout_20d": "20 日突破 AVWAP",
            "high_volume_60d": "60 日大量 AVWAP",
            "entry": "持股進場日 AVWAP",
        }
        values = []
        for key, name in legacy_anchors.items():
            anchor = obj(obj(obs.get("anchors")).get(key))
            if not anchor or anchor.get("available") is False:
                continue
            value = number(anchor.get("avwap"))
            relative = ratio(current, value)
            parts = [fmt(value), "距離 " + pct((relative - 1) * 100 if relative is not None else None)]
            if anchor.get("anchor_date"):
                parts.append("錨點日 " + date_text(anchor["anchor_date"]))
            if anchor.get("estimated") is True:
                parts.append("日資料估算")
            values.append((name, " / ".join(parts)))
        if values or obs.get("missing_reason"):
            rows += [("AVWAP 資料日", date_text(obs.get("data_date"))), *(values or [("AVWAP 狀態", "資料不足")])]
    chip = obj(sample.get("chip_stability_context"))
    if chip:
        rows += [
            ("千張大戶持股比例", fmt(chip.get("thousand_lot_holder_ratio"), suffix="%")),
            ("較上週變化", fmt(chip.get("thousand_lot_holder_ratio_delta_pp"), suffix=" pp", signed=True)),
        ]
        for entry in (chip.get("weekly_history") or chip.get("history") or [])[:5]:
            rows.append(
                (
                    f"千張大戶週資料 {date_text(entry.get('as_of_date'))}",
                    (f"{fmt(entry.get('thousand_lot_holder_ratio'), suffix='%')} / 週變化 "
                    f"{fmt(entry.get('thousand_lot_holder_ratio_delta_pp'), suffix=' pp', signed=True)}"),
                )
            )
    return "\n".join(["技術指標摘要", *(f"{k}：{v}" for k, v in rows)])


def render_v1_legacy_packet(sample):
    return _legacy_packet(sample, indicators(sample))


def decoded(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def radar_sample(row):
    payload = obj(decoded(row["input_snapshot"]))
    dates = obj(decoded(row.get("data_dates")))
    ohlcv = obj(payload.get("ohlcv"))
    snapshot = {
        "current_price": ohlcv.get("close"),
        "previous_close": ohlcv.get("previous_close"),
        "day_open": ohlcv.get("open"),
        "day_high": ohlcv.get("high"),
        "day_low": ohlcv.get("low"),
        "volume": ohlcv.get("volume"),
        "volume_source": ohlcv.get("volume_source", "history_fallback"),
        "daily_bar_date": dates.get("ohlcv"),
    }
    # Radar retains dated closes in its replay input. Never synthesize O/H/L/V
    # histories by repeating today'snapshot bar, or present the signal date as a quote timestamp.
    record = obj(obj(payload.get("replay_input")).get("record"))
    history = record.get("price_history") or []
    if history and all(
        isinstance(bar, dict) and date_text(bar.get("date")) != NA and number(bar.get("close")) is not None
        for bar in history
    ):
        snapshot["recent_close_dates"] = [bar["date"] for bar in history]
        snapshot["recent_closes"] = [bar["close"] for bar in history]
    metrics = dict(obj(payload.get("indicators")))
    aliases = {
        "macd_line": "macd",
        "macd_hist": "macd_histogram",
        "atr": "atr14",
        "mfi": "mfi14",
        "obv_trend_20d": "obv_trend",
        "prior_low_20d": "support_level",
        "prior_high_20d": "resistance_level",
    }
    metrics.update({key: metrics[src] for key, src in aliases.items() if src in metrics and key not in metrics})
    metrics["avg_volume_20"] = ohlcv.get("avg_volume_20")
    metrics["indicator_data_date"] = dates.get("technical_indicators")
    metrics["input_context"] = {
        **obj(metrics.get("input_context")),
        "indicator_close_confirmed": True if dates.get("technical_indicators") else None,
        "volume_state": "full_day",
        "volume_data_date": dates.get("ohlcv"),
    }
    return {
        "snapshot": snapshot,
        "technical_indicators": metrics,
        "is_final": True,
        "institutional_flow": payload.get("institutional_flow"),
        "market_context": payload.get("market_context"),
        "phase1_observation": payload.get("phase1_avwap_context"),
    }


JSON_FIELDS = (
    "snapshot",
    "technical_indicators",
    "institutional_flow",
    "market_context",
    "fundamental_data",
    "chip_stability_context",
    "phase1_observation",
    "realized_outcomes",
)
COMPLETED = ("validated", "completed", "matured")
MATURITY_FLAGS = ("is_mature", "is_matured", "is_completed")
STATUS_FIELDS = ("validation_status", "maturity_status", "status")


def from_db_row(row):
    if row.get("input_snapshot") and not row.get("snapshot"):
        sample = radar_sample(row)
    else:
        sample = obj(decoded(row.get("full_result"))).copy()
    sample.update({k: decoded(row[k]) for k in JSON_FIELDS if row.get(k) is not None})
    snapshot = obj(sample.get("snapshot"))
    for field in ("sample_id", "source_id", "id"):
        if row.get(field) is not None:
            sample.setdefault("sample_id", row[field])
            break
    sample.update(
        symbol=row["symbol"],
        symbol_name=row.get("symbol_name")
        or row.get("name")
        or sample.get("symbol_name")
        or snapshot.get("name")
        or NA,
        signal_date=row.get("signal_date") or row.get("record_date"),
    )
    flag = row.get("is_final", row.get("analysis_is_final", sample.get("is_final")))
    sample["is_final"] = bool(flag) if flag in (1, 0) else None
    return sample


def sqlite_samples(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")  # One consistent read snapshot across both sources.
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        supported = False
        for table in ("stock_analysis_cache", "daily_radar_candidates"):
            if table not in tables:
                continue
            cols = {r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')}
            # Flattened local exports can carry an explicit, sample-level maturity flag.
            markers = [f'"{f}" = 1' for f in MATURITY_FLAGS if f in cols]
            markers += [f'''"{f}" IN ('validated', 'completed', 'matured')''' for f in STATUS_FIELDS if f in cols]
            if (
                markers
                and "symbol" in cols
                and cols & {"signal_date", "record_date"}
                and cols & {"snapshot", "full_result", "input_snapshot"}
            ):
                supported = True
                order = "id" if "id" in cols else "rowid"
                query = f'SELECT * FROM "{table}" WHERE ' + " AND ".join(markers) + f" ORDER BY {order}"
                for row in db.execute(query):
                    yield from usable_db_sample(dict(row))
                continue
            if table == "daily_radar_candidates" and "daily_radar_forward_validation_results" in tables:
                query = """
                    SELECT c.id AS source_id, c.symbol, c.name, c.input_snapshot, c.data_dates,
                           v.signal_date, v.window_days, v.validation_version, v.outcome
                    FROM daily_radar_candidates c JOIN daily_radar_forward_validation_results v
                      ON v.candidate_id = c.id
                    WHERE v.status = 'validated' AND c.input_snapshot IS NOT NULL
                    ORDER BY c.id, v.signal_date, v.window_days, v.validation_version
                """
            elif (
                table == "stock_analysis_cache"
                and {"analysis_calibration_samples", "analysis_forward_validation_results"} <= tables
            ):
                # The cache is replaceable. Match its replay input as well as its
                # date/type/strategy before attributing a calibration outcome.
                query = """
                    SELECT c.id AS source_id, c.symbol, c.record_date, c.analysis_is_final, c.full_result,
                           a.replay_input, v.signal_date, v.window_days, v.validation_version, v.outcome
                    FROM stock_analysis_cache c JOIN analysis_calibration_samples a
                      ON a.symbol = c.symbol AND a.record_date = c.record_date
                     AND a.analysis_type = c.analysis_type AND a.strategy_version = c.strategy_version
                    JOIN analysis_forward_validation_results v ON v.sample_id = a.id AND v.signal_date = c.record_date
                    WHERE v.status = 'validated' AND c.full_result IS NOT NULL AND c.analysis_is_final = 1
                    ORDER BY c.id, v.signal_date, v.window_days, v.validation_version, a.id
                """
            else:
                continue
            supported = True
            for _, group in groupby(db.execute(query), itemgetter("source_id", "signal_date")):
                outcomes = []
                for result in group:
                    row = dict(result)
                    if "replay_input" in row:
                        replay = obj(decoded(row["full_result"])).get("_calibration_replay_input")
                        if not replay or replay != decoded(row["replay_input"]):
                            continue
                    outcomes.append(
                        {
                            "window_days": row["window_days"],
                            "validation_version": row["validation_version"],
                            "outcome": decoded(row["outcome"]),
                        }
                    )
                if outcomes:
                    row["realized_outcomes"] = outcomes
                    yield from usable_db_sample(row)
        if not supported:
            raise ValueError("SQLite 缺少支援的快照與滿期驗證欄位；收盤標記不足以證明已滿期。")


def usable_db_sample(row):
    sample = from_db_row(row)
    if isinstance(sample.get("snapshot"), dict):
        yield sample


def invalid_as_of_fields(sample):
    """Check the dated evidence used by either packet, including inputs to rebuilt indicators."""
    invalid = []

    def check(path, value):
        if value is None or value == "":
            return
        day = date_text(value)
        if day == NA:
            local_time = timestamp(value)
            day = local_time.date().isoformat() if local_time else NA
        if day == NA or day > sample["signal_date"]:
            invalid.append(path)

    def inspect(value, path, date_field=False):
        if isinstance(value, dict):
            for key, child in value.items():
                dated = date_field or key == "date" or key.endswith(("_date", "_dates", "_through", "_time")) or key in (
                    "fetched_at", "aligned_window_start", "aligned_window_end",
                )
                if dated or isinstance(child, (list, dict)):
                    inspect(child, f"{path}.{key}", dated)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if date_field or isinstance(item, (dict, list)):
                    inspect(item, f"{path}[{i}]", date_field)
        elif date_field:
            check(path, value)

    for section in ("snapshot", "technical_indicators"):
        inspect(sample.get(section), section)
    # Companion records can also contain unrelated events such as a scheduled
    # ex-dividend date. Only these observations supply evidence to the packets.
    for section, fields in (
        ("institutional_flow", ("data_date", "daily_flows")),
        ("market_context", ("data_date", "aligned_window_start", "aligned_window_end")),
        ("chip_stability_context", ("as_of_date", "previous_as_of_date", "weekly_history", "history")),
        ("phase1_observation", ("data_date", "anchors")),
        ("fundamental_data", ("data_date",)),
    ):
        record = obj(sample.get(section))
        inspect({field: record[field] for field in fields if field in record}, section)
    return invalid


def json_samples(path):
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, list):
        raise TypeError("JSON 輸入必須為已滿期樣本清單。")
    for i, row in enumerate(values, start=1):
        if not isinstance(row, dict):
            raise TypeError(f"JSON 第 {i} 筆須為物件。")
        if any(row[k] not in (True, 1) for k in MATURITY_FLAGS if k in row):
            continue
        if any(row[k] not in COMPLETED for k in STATUS_FIELDS if k in row):
            continue
        yield row


def select_samples(rows, count, rng):
    selected, rejected = [], []
    eligible = 0
    # Keep at most count eligible snapshots in memory, plus diagnostics for rejections.
    for index, row in enumerate(rows):
        if (
            not isinstance(row.get("snapshot"), dict)
            or not isinstance(row.get("symbol"), str)
            or not row["symbol"].strip()
        ):
            raise ValueError(f"第 {index + 1} 筆缺少股票代碼或快照。")
        if date_text(row.get("signal_date")) == NA or type(row.get("is_final")) not in (bool, type(None)):
            raise ValueError(f"第 {index + 1} 筆的訊號日期或收盤狀態無效。")
        name = row.get("symbol_name") or row["snapshot"].get("name") or NA
        if not isinstance(name, str) or not all(value.isprintable() for value in (name, row["symbol"])):
            raise ValueError(f"第 {index + 1} 筆的標的名稱或代碼無效。")
        row = {**row, "symbol_name": name, "signal_date": date_text(row["signal_date"])}
        if row["snapshot"].get("symbol") and row["snapshot"]["symbol"] != row["symbol"]:
            raise ValueError("快照標的與樣本代碼不一致。")
        invalid = invalid_as_of_fields(row)
        if invalid:
            rejected.append({
                "sample_id": row.get("sample_id", f"input-{index + 1}"),
                "symbol": row["symbol"], "signal_date": row["signal_date"], "fields": invalid,
            })
            continue
        eligible += 1
        if eligible <= count:
            selected.append(row)
        else:
            slot = rng.randrange(eligible)
            if slot < count:
                selected[slot] = row
    rng.shuffle(selected)
    return selected, rejected


def export(rows, size, seed, with_prompt):
    rng = random.Random(seed)
    samples, rejected = select_samples(rows, size, rng)
    blind, answers = [], []
    for index, sample in enumerate(samples, start=1):
        i = indicators(sample)
        v1 = _legacy_packet(sample, i)
        v2, missing = _modern_packet(sample, i)
        versions = [("v1_legacy", v1), ("v2_6d_pure_data", v2)]
        rng.shuffle(versions)
        sample_id = f"S{index:03d}"
        packet = {k: sample[k] for k in ("symbol", "symbol_name", "signal_date")}
        packet["sample_id"] = sample_id
        answer = {
            "sample_id": sample_id,
            "missing_dimensions": missing,
            "line_counts": {"v1": len(v1.splitlines()), "v2": len(v2.splitlines())},
        }
        for side, (version, content) in zip(("packet_a", "packet_b"), versions, strict=True):
            packet[side] = content
            answer[side + "_version"] = version
            if with_prompt:
                packet[side + "_with_prompt"] = PROMPT + "\n\n" + content
        if any(FORBIDDEN.search(value) for value in packet.values()):
            raise ValueError(f"{sample_id} 盲測文字含版本標記或內部資訊，請核對來源。")
        if sample.get("realized_outcomes") is not None:
            answer["realized_outcomes"] = sample["realized_outcomes"]
        blind.append(packet)
        answers.append(answer)
    return blind, {"seed": seed, "sample_count": len(answers), "samples": answers, "rejected_samples": rejected}


def main(argv=None):
    parser = argparse.ArgumentParser(description="從本機已滿期樣本匯出匿名 A/B 封包與獨立解盲檔。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input-json", type=Path, help="已篩選滿期的 JSON 樣本清單；is_final 僅表示行情收盤狀態。")
    source.add_argument("--sqlite-db", type=Path, help="本機 SQLite 快照，僅讀取具有完成驗證或滿期標記的樣本。")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sample-size", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--include-neutral-prompt", action="store_true")
    args = parser.parse_args(argv)
    if args.sample_size <= 0:
        parser.error("--sample-size 必須為正整數。")
    path = args.input_json or args.sqlite_db
    out = args.output_dir
    try:
        rows = json_samples(path) if args.input_json else sqlite_samples(path)
        blind, key = export(rows, args.sample_size, args.seed, args.include_neutral_prompt)

        if not blind and key["rejected_samples"]:
            raise ValueError("全部樣本未通過日期檢查：" + json.dumps(key["rejected_samples"], ensure_ascii=False))

        def dump(value):
            return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"

        files = {"blind_packets.json": dump(blind), "answer_key.json": dump(key), "rubric.md": RUBRIC}
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            dest = out / name
            if dest.exists() and (dest.samefile(path) or not dest.is_file()):
                raise ValueError(f"輸出位置與輸入或既有目錄衝突：{dest}")
        with TemporaryDirectory(dir=out) as temp:
            for name, contents in files.items():
                (Path(temp) / name).write_text(contents, encoding="utf-8")
            for name in files:
                (Path(temp) / name).replace(out / name)
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(f"實際抽樣 {len(blind)} / {args.sample_size} 筆，輸出目錄 {out}")


if __name__ == "__main__":
    main()
