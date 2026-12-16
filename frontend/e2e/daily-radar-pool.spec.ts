import { expect, test } from "@playwright/test";
import { authenticate, installApiMocks, radarEtfExitCandidate, radarRun } from "./fixtures";

test("Pool summary discloses scan scope and separates data gaps from selection", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: {
    ...radarRun,
    pool_summary: {
      version: "candidate-pool-summary-v1", population_scope: "scored_raw_records",
      input_record_count: 8,
      state_counts: { selected: 2, data_pending: 2, eligibility_excluded: 1,
        signal_filtered: 1, limit_deferred: 1, processing_error: 0 },
      duplicate_record_count: 0, unclassified_record_count: 1,
      comparable_shadow_count: 2, eligibility_audit_shadow_count: 1,
      reason_counts: { data_gap: 2, low_liquidity: 1, disposal_stock: 1, fundamental_loss: 1 },
    },
  } });
  await page.goto("/daily-radar");
  await expect(page.getByRole("heading", { name: "候選池篩選摘要" })).toBeHidden();
  await page.getByText("篩選漏斗（掃描 8 → 入池 2 檔）").click();
  await expect(page.getByText("價格與成交量資料")).toBeVisible();
  const panel = page.getByRole("heading", { name: "候選池篩選摘要" }).locator("..");
  await expect(panel).toContainText("非全市場涵蓋率");
  await expect(panel.getByText("資料待確認", { exact: true }).locator("..")).toContainText("2");
  await expect(panel).toContainText("未分類資料列 1 筆");
  await panel.getByText("查看篩選原因", { exact: true }).click();
  await expect(panel).toContainText("必要資料缺漏：2 檔");
  await expect(panel.getByText("處置股管制：1 檔")).toBeVisible();
  await expect(panel.getByText("近期財報虧損：1 檔")).toBeVisible();
  await expect(panel).not.toContainText("其他篩選原因");
  await page.getByRole("tab", { name: "支撐回測", exact: false }).click();
  await expect(panel.getByText("已入池", { exact: true }).locator("..")).toContainText("2");
});

test("Research-state filtering retains waiting candidates and original ranking", async ({ page }) => {
  await authenticate(page);
  const base = radarRun.candidates[0];
  await installApiMocks(page, { dailyRadar: {
    ...radarRun, candidates: [
      { ...base, research_status: "waiting_for_consolidation", observation_score: 90 },
      { ...base, symbol: "2317.TW", name: "鴻海", research_status: "trend_forming", observation_score: 85 },
      { ...base, symbol: "1234.TW", name: "資料未齊", research_status: "data_pending", observation_score: 80 },
    ],
  } });
  await page.goto("/daily-radar");
  await expect(page.locator("[data-daily-radar-candidate]")).toHaveCount(3);
  await expect(page.locator("[data-daily-radar-candidate]").first()).toHaveAttribute("data-daily-radar-candidate", "2330.TW");
  await page.getByLabel("研究狀態", { exact: true }).selectOption("waiting_for_consolidation");
  await expect(page.locator("[data-daily-radar-candidate]")).toHaveCount(1);
  await expect(page.locator("[data-daily-radar-candidate]")).toHaveAttribute("data-daily-radar-candidate", "2330.TW");
  await page.getByRole("button", { name: "查看細節", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("研究狀態：等待整理");
  await page.getByRole("button", { name: "關閉候選追蹤細節" }).click();
  await page.getByLabel("研究狀態", { exact: true }).selectOption("data_pending");
  await expect(page.locator("[data-daily-radar-candidate]")).toHaveAttribute("data-daily-radar-candidate", "1234.TW");
  await page.getByLabel("研究狀態", { exact: true }).selectOption("all");
  await expect(page.locator("[data-daily-radar-candidate]")).toHaveCount(3);
});

test("Research details show discovery sources and an explicitly dated score change", async ({ page }) => {
  await authenticate(page);
  const base = radarRun.candidates[0];
  await installApiMocks(page, { dailyRadar: {
    ...radarRun, candidates: [{ ...base, research_status: "trend_forming", input_snapshot: {
      universe: { institutional_universe_tracks: ["market_trend", "foreign_same_day", "unknown_private_track"] },
      observation_history: { membership_status: "returning", score_comparison: {
        status: "comparable", previous_date: "2026-07-10", previous_score: 78, score_change: 8,
      } },
    } }],
  } });
  await page.goto("/daily-radar");
  await page.getByRole("button", { name: "查看細節", exact: true }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer).toContainText("較前次入池（2026-07-10）分數 +8");
  await expect(drawer).toContainText("市場中期趨勢探索、外資當日買超");
  await expect(drawer).not.toContainText("unknown_private_track");
});

test("Version changes do not display a misleading score improvement", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: {
    ...radarRun, candidates: [{ ...radarRun.candidates[0], input_snapshot: {
      observation_history: { membership_status: "returning", signal_status: "improved", score_comparison: {
        status: "version_changed", previous_date: "2026-07-10", previous_score: 78, score_change: null,
      } },
    } }],
  } });
  await page.goto("/daily-radar");
  await page.getByRole("button", { name: "查看細節", exact: true }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer).toContainText("前次策略版本不同，分數不直接比較");
  await expect(drawer).not.toContainText("觀察強度提升");
});

test("Run context supports nested, flat and missing market data", async ({ page }) => {
  await authenticate(page);
  const market = radarRun.market_context.market;
  await installApiMocks(page, { dailyRadar: radarRun });
  await page.goto("/daily-radar");
  const card = page.getByRole("region", { name: "今日大盤環境" });
  await expect(card).toContainText("TAIEX");
  await expect(card).toContainText("趨勢偏強");
  await expect(card).toContainText("+2%");
  await expect(card).toContainText("MA20 上方");
  await expect(card).toContainText("波動正常");
  await expect(card).toContainText("2026-07-16");
  await expect(card).toContainText("資料可用");
  const refresh = page.getByRole("button", { name: "重新整理" });
  await page.route("**/daily-radar/latest", route => route.fulfill({ json: {
    ...radarRun, status: "stale_data", market_context: {
      ...market, previous_close: null, above_ma60: false, regime: "risk_off", market_risk_flags: ["market_weakness"],
    },
  } }));
  await refresh.click();
  await expect(card).toContainText("大盤偏弱");
  await expect(card).toContainText("MA60 下方");
  await expect(card).toContainText("漲跌 —");
  await expect(page.getByText("資料日期落後掃描日", { exact: true })).toBeVisible();
  await page.route("**/daily-radar/latest", route => route.fulfill({ json: {
    ...radarRun, market_context: { benchmark: {} }, data_dates: { ohlcv: "2026-07-15" },
  } }));
  await refresh.click();
  await expect(card).toContainText("今日大盤環境資料尚未提供");
  await expect(page.getByText("資料日期落後掃描日", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看細節" })).toBeVisible();
});

test("Market card shows only fresh OTC and breadth evidence with localized warnings", async ({ page }) => {
  await authenticate(page);
  const market = {
    ...radarRun.market_context.market,
    market_risk_flags: ["index_breadth_divergence", "unknown_market_flag"],
    otc_market: { freshness: "fresh", regime: "risk_off" },
    breadth: { freshness: "fresh", all: { pct_above_ma20: 0.48 },
      TW: { pct_above_ma20: 0.52 }, TWO: { pct_above_ma20: 0.43 } },
  };
  await installApiMocks(page, { dailyRadar: { ...radarRun, market_context: { market } } });
  await page.goto("/daily-radar");
  const card = page.getByRole("region", { name: "今日大盤環境" });
  await expect(card).toContainText("櫃買 TPEX · 風險偏高");
  await expect(card).toContainText("站上 MA20 廣度：全市場 48%（上市 52% / 上櫃 43%）");
  await expect(card).toContainText("指數與市場廣度背離");
  await expect(card).toContainText("其他大盤風險");
  await expect(card).not.toContainText(/unknown_market_flag|index_breadth_divergence/);
  await page.route("**/daily-radar/latest", route => route.fulfill({ json: {
    ...radarRun, market_context: {
      ...market, otc_market: { freshness: "stale", regime: "risk_off" },
      breadth: { ...market.breadth, TW: { pct_above_ma20: 0 }, TWO: { pct_above_ma20: null } },
    },
  } }));
  await page.getByRole("button", { name: "重新整理" }).click();
  await expect(card).toContainText("上市 0% / 上櫃 —");
  await expect(card).not.toContainText("櫃買 TPEX");
});

test("A core or revenue penalty alone shows a red warning in the row and drawer research card", async ({ page }) => {
  await authenticate(page);
  const candidate = {
    ...radarRun.candidates[0],
    risk_labels: [],
    score_breakdown: { risk_penalties: [
      { label: null, rule_code: "risk_core_operating_loss_or_revenue_slump", reason: "月營收重摔" },
    ] },
  };
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates: [candidate] } });
  await page.goto("/daily-radar");
  const row = page.locator("[data-daily-radar-candidate]");
  const warning = "本業或營收警訊";
  await expect(row.getByText(warning, { exact: true })).toBeVisible();
  await expect(row.getByText(warning, { exact: true })).toHaveClass(/bg-red-/);
  await expect(row).not.toContainText("未觸發明確風險");
  await row.getByRole("button", { name: "查看細節" }).click();
  const drawer = page.getByRole("dialog");
  const card = drawer.locator("section").filter({ hasText: "本次入選原因" });
  await expect(card.getByText(warning, { exact: true })).toBeVisible();
  await expect(card.getByText(warning, { exact: true })).toHaveClass(/bg-red-/);
  await expect(drawer.getByText(warning, { exact: true })).toHaveCount(1);
  await expect(drawer).not.toContainText("未觸發明確風險");
});

test("ETF exits replace only the generic flow warning they caused", async ({ page }) => {
  await authenticate(page);
  const candidates = [
    radarEtfExitCandidate,
    { ...radarEtfExitCandidate, symbol: "2317.TW", name: "鴻海", score_breakdown: { risk_penalties: [
      { label: "flow_conflict", score_adjustment: -12, reason: "法人方向分歧" },
      ...radarEtfExitCandidate.score_breakdown.risk_penalties,
    ] } },
    { ...radarEtfExitCandidate, symbol: "2454.TW", name: "聯發科", score_breakdown: {} },
  ];
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates } });
  await page.goto("/daily-radar");
  const rows = page.locator("[data-daily-radar-candidate]");
  const etf = "主動式 ETF 同步減持";
  const generic = "量價籌碼分歧";
  await expect(rows.nth(1)).toContainText(etf);
  await expect(rows.nth(1)).toContainText(generic);
  await expect(rows.nth(2)).toContainText(generic);
  await expect(rows.nth(2)).not.toContainText(etf);
  await expect(rows.first().getByText(etf, { exact: true })).toBeVisible();
  await expect(rows.first()).not.toContainText(generic);
  await rows.first().getByRole("button", { name: "查看細節" }).click();
  const card = page.getByRole("dialog").locator("section").filter({ hasText: "本次入選原因" });
  await expect(card.getByText(etf, { exact: true })).toBeVisible();
  await expect(card).not.toContainText(generic);
});

test("Duplicate candidate risk labels and secondary buckets render once", async ({ page }) => {
  await authenticate(page);
  const candidate = {
    ...radarRun.candidates[0],
    risk_labels: ["overextended", "overextended"],
    score_breakdown: { risk_penalties: [
      { rule_code: "risk_valuation_overheated", label: "overextended" },
      { rule_code: "risk_lending_pressure" }, { rule_code: "risk_lending_pressure" },
      { rule_code: "risk_market_breadth_divergence" }, { rule_code: "risk_active_etf_exit" },
    ] },
    secondary_buckets: ["institutional_accumulation", "institutional_accumulation"],
  };
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates: [candidate] } });
  await page.goto("/daily-radar");

  const row = page.locator("[data-daily-radar-candidate]");
  const labels = ["短線過熱", "借券壓力偏高", "市場廣度背離", "主動式 ETF 同步減持"];
  for (const label of labels) await expect(row.getByText(label, { exact: true })).toHaveCount(1);
  await row.getByRole("button", { name: "查看細節" }).click();
  const dialog = page.getByRole("dialog");
  for (const label of labels) await expect(dialog.getByText(label, { exact: true })).toHaveCount(1);
  await expect(dialog.getByText("次要分類：法人籌碼延續", { exact: true })).toHaveCount(1);
});

test("Tiers and ranks follow the API order through combined filters", async ({ page }) => {
  await authenticate(page);
  const base = { ...radarRun.candidates[0], risk_labels: ["overextended"] };
  const candidates = Array.from({ length: 6 }, (_, i) => ({
    ...base, symbol: String(6000 - i), observation_score: 87, bucket_scores: { support_retest: 65 },
    research_status: i === 1 ? "data_pending" : "trend_forming",
    primary_bucket: i % 2 ? "support_retest" : "institutional_accumulation",
  }));
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates } });
  await page.goto("/daily-radar");
  const rows = page.locator("[data-daily-radar-candidate]");
  const priority = page.getByRole("heading", { name: "優先觀察（今日前 3 檔）" });
  const extended = page.getByRole("heading", { name: "延伸觀察（#4～#5）" });
  const remaining = page.getByRole("heading", { name: "其餘候選" });
  await expect(priority).toBeVisible();
  await expect(extended).toBeVisible();
  await expect(remaining).toBeVisible();
  await expect(rows).toHaveCount(6);
  for (const [index, candidate] of candidates.entries()) {
    await expect(rows.nth(index)).toHaveAttribute("data-daily-radar-candidate", candidate.symbol);
    await expect(rows.nth(index)).toContainText(`#${index + 1}`);
  }
  await expect(rows.first()).toContainText("短線過熱");
  await expect(rows.first()).toContainText("收盤 1,085");
  await expect(rows.first()).toContainText("漲跌 +3.33%");
  await expect(rows.first()).toContainText("量比 1.50 倍");
  await expect(rows.first()).toContainText("收盤維持在關鍵均線附近");
  await expect(rows.first()).toContainText("綜合評分 87");
  await expect(rows.first()).not.toContainText(/support_retest_ma20|\b65\b/);
  await page.getByRole("tab", { name: /支撐回測/ }).click();
  await page.getByLabel("研究狀態", { exact: true }).selectOption("trend_forming");
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText("#4");
  await expect(rows.last()).toContainText("#6");
  await rows.first().getByRole("button", { name: "查看細節" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("短線過熱", { exact: true })).toHaveCount(1);
  await expect(dialog.getByText("次要分類：法人籌碼延續", { exact: true })).toHaveCount(1);
  await page.keyboard.press("Escape");
  await expect(priority).toBeHidden();
  await expect(extended).toBeVisible();
  await expect(remaining).toBeVisible();
});

test("Radar rows align across different numbers of risk badges without overflow", async ({ page }) => {
  await authenticate(page);
  const base = radarRun.candidates[0];
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates: [
    base,
    { ...base, symbol: "2317.TW", name: "鴻海", risk_labels: ["overextended", "flow_conflict", "margin_crowding"] },
  ] } });
  await page.goto("/daily-radar");
  const rows = page.locator("[data-daily-radar-candidate]");
  await expect(rows).toHaveCount(2);
  for (const width of [320, 375, 1024, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    expect(await rows.evaluateAll(nodes => nodes.every(row => row.scrollWidth <= row.clientWidth))).toBe(true);
    if (width < 1024) continue;
    const scores = await rows.getByText(/^綜合評分 /).evaluateAll(nodes => nodes.map(n => n.getBoundingClientRect().left));
    expect(scores).toHaveLength(2);
    expect(scores[0]).toBe(scores[1]);
    const details = rows.last().getByRole("button", { name: "查看細節" });
    const right = await details.evaluate(node => node.getBoundingClientRect().right);
    const badge = rows.last().getByText("融資偏擁擠", { exact: true });
    expect(await badge.evaluate(node => node.getBoundingClientRect().right)).toBeCloseTo(right, 0);
  }
});

for (const width of [320, 375, 1024, 1280]) {
  test(`Radar and price map fit ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await authenticate(page);
    await installApiMocks(page, { dailyRadar: radarRun });
    await page.goto("/daily-radar");
    await page.locator("summary").filter({ hasText: "資料日期與批次明細" }).click();
    await expect(page.getByText("價格與成交量資料")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.getByRole("button", { name: "查看細節" }).click();
    const drawer = page.getByRole("dialog");
    const priceMap = drawer.getByRole("region", { name: "關鍵價位座標條" });
    await expect(priceMap).toContainText("1,060");
    await expect(priceMap).not.toContainText("1,010");
    await expect(priceMap).toContainText("-7.8%");
    await expect(priceMap).toContainText("+3.2%");
    await expect(drawer.getByRole("heading").nth(1)).toHaveText("關鍵價位座標條");
    await expect(drawer.getByText(/不改變.*排序/)).toHaveCount(1);
    expect(await drawer.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  });
}

test("Missing quotes stay unknown and a flat price range has labels only", async ({ page }) => {
  await authenticate(page);
  const base = radarRun.candidates[0];
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates: [
    { ...base, matched_rules: [{ rule_id: "private_rule", label: "private_rule", details: {} }],
      input_snapshot: { ohlcv: { close: null, previous_close: 0 }, indicators: { volume_ratio: "" } } },
    { ...base, symbol: "2317.TW", input_snapshot: {
      ohlcv: { close: 100 }, indicators: { ma20: 100, prior_low_20d: 100, prior_high_20d: "invalid" },
      phase1_avwap_context: {
        ...base.input_snapshot.phase1_avwap_context,
        anchors: { breakout_20d: { available: false, avwap: 123 }, swing_low_60d: { available: true, avwap: 100 } },
      },
    } },
  ] } });
  await page.goto("/daily-radar");
  const first = page.locator('[data-daily-radar-candidate="2330.TW"]');
  for (const label of ["收盤 —", "漲跌 —", "量比 —"]) await expect(first).toContainText(label);
  await expect(first).not.toContainText("private_rule");
  await expect(first).toContainText("回測後支撐是否繼續有效");
  await first.getByRole("button", { name: "查看細節" }).click();
  const priceMap = page.getByRole("region", { name: "關鍵價位座標條" });
  await expect(priceMap).toContainText("尚無可用價位");
  await page.keyboard.press("Escape");
  await page.locator('[data-daily-radar-candidate="2317.TW"]').getByRole("button", { name: "查看細節" }).click();
  await expect(priceMap.locator("dt")).toHaveText(["支撐價", "現價", "MA20", "AVWAP"]);
  await expect(priceMap.locator("dd")).toHaveText(Array(4).fill(/100\s*0%/));
  await expect(priceMap.locator("[aria-hidden=true]")).toHaveCount(0);
  await expect(priceMap).not.toContainText(/123|NaN|Infinity/);
});

const earlyFlash = {
  status: "completed", market: "TW", run_date: radarRun.run_date, formal_published: false,
  market_overview: { TW: { above_ma20: 6, total: 10, pct_above_ma20: .6 },
    TWO: { above_ma20: 3, total: 10, pct_above_ma20: .3 } },
  candidates: [
    { symbol: "2330.TW", name: "台積電", primary_bucket: "support_retest",
      early_score: 83, close: 1080, ma20: 1055, consecutive_buy_days: 3, institutional_net_shares: 31000,
      warnings: ["注意股警示", "近 4 日除權息", "unmapped_warning"] },
    { symbol: "2317.TW", name: "鴻海", primary_bucket: "support_retest",
      early_score: 75, close: 101, ma20: 104, prior_low_20d: 99, consecutive_buy_days: 3,
      institutional_net_shares: -20000, foreign_buy_days: 3, investment_trust_buy_days: 0, warnings: [] },
  ],
};

test("Early radar remains useful before any formal run, even at 320px", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { earlyFlash });
  await page.setViewportSize({ width: 320, height: 830 });
  await page.goto("/daily-radar");
  const card = page.getByTestId("early-flash-card");
  await expect(card.getByRole("heading", { level: 2 })).toHaveText("16:45 法人＋量價初版快報（待 21:30 融資覆核定版）");
  for (const text of ["60.0%", "30.0%", "支撐回測", "83", "1080", "1055", "連買 3 日", "31,000", "注意股警示", "近 4 日除權息"]) {
    await expect(card).toContainText(text);
  }
  await expect(card).not.toContainText("unmapped_warning");
  const positive = card.getByRole("link", { name: /2330\.TW/ });
  await expect(positive).toContainText("法人淨買超 31,000 股 · 法人連買 3 日");
  await expect(positive).toContainText("MA20 防守位 1055");
  const retest = card.getByRole("link", { name: /2317\.TW/ });
  await expect(retest).toContainText("收盤 101 · 前低防守位 99");
  await expect(retest).toContainText("法人淨賣超 20,000 股 · 外資連買 3 日");
  await expect(retest).not.toContainText(/淨買超|法人連買|投信連買|MA20 防守位/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  await positive.click();
  await expect(page).toHaveURL(/\/analyze\?symbol=2330\.TW$/);
});

test("Published radar shows official warnings and collapses the same-day evening review", async ({ page }) => {
  await authenticate(page);
  const base = radarRun.candidates[0];
  const selection = { symbol: "2330.TW", name: "台積電", formal_rank: 1, formal_score: 88, margin_crowding: false };
  await installApiMocks(page, {
    dailyRadar: { ...radarRun, candidates: [{ ...base, score_breakdown: {
      ...base.score_breakdown, risk_penalties: [{ rule_code: "risk_attention_stock" }, { rule_code: "risk_upcoming_ex_dividend" }],
    } }] },
    earlyFlash: { ...earlyFlash, formal_published: true, evening_review: {
      retained: [selection], dropped: [{ symbol: "2317.TW", name: "鴻海", reason: "融資偏擁擠剔除" },
        { symbol: "2308.TW", name: "台達電", reason: "初篩未過" }],
      newly_promoted: [{ ...selection, symbol: "2454.TW", name: "聯發科", formal_rank: 2 }],
    } },
  });
  await page.goto("/daily-radar");
  const row = page.locator('[data-daily-radar-candidate="2330.TW"]');
  await expect(row).toContainText("注意股警示");
  await expect(row).toContainText("近 10 日除權息");
  await expect(row).not.toContainText(/risk_attention_stock|risk_upcoming_ex_dividend/);
  const card = page.getByTestId("early-flash-card");
  await expect(card.getByText("融資偏擁擠剔除", { exact: false })).toBeHidden();
  await card.getByText("查看今日 16:45 初版快報與 21:30 融資覆核差異").click();
  for (const text of ["通過覆核續留", "融資偏擁擠剔除", "初篩未過", "晚間新進 Top 5", "聯發科"]) {
    await expect(card.getByText(text, { exact: false }).first()).toBeVisible();
  }
  await page.setViewportSize({ width: 320, height: 830 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});

test("Evening differences never attach to another formal date", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun, earlyFlash: {
    ...earlyFlash, formal_published: true, run_date: "2026-07-15",
  } });
  await page.goto("/daily-radar");
  await expect(page.getByRole("heading", { name: "候選觀察清單" })).toBeVisible();
  await expect(page.getByTestId("early-flash-card")).toHaveCount(0);
});
