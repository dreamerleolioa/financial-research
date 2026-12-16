import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import { authenticate, installApiMocks, monthlyCalibration, radarRun } from "./fixtures";
import type { DailyRadarObservationStats, DailyRadarValidationResponse } from "../src/lib/dailyRadarTypes";

const riskTab = (page: Parameters<typeof authenticate>[0]) => page.getByRole("tab", { name: "模擬報酬與風險" });
const diagnosticTab = (page: Parameters<typeof authenticate>[0]) => page.getByRole("tab", { name: "技術結構追蹤" });
const audit = (page: Parameters<typeof authenticate>[0]) => page.getByText("資料健康與稽核明細", { exact: true });

const stats: DailyRadarObservationStats = {
  signal_date_count: 10,
  selected_count: 30,
  evaluated_observation_count: 20,
  evaluated_signal_date_count: 8,
  evaluated_distinct_symbol_count: 20,
  missing_outcome_count: 0,
  missing_diagnostic_count: 0,
  immature_observation_count: 5,
  excluded_repeat_count: 5,
  ranking_pool_complete: true,
  skipped_validation_count: 0,
  status_counts: { confirmed: 12, invalidated: 3, unconfirmed: 5 },
  missing_reasons: {},
  coverage_complete: true,
  confirmation_rate: 0.6,
  invalidation_rate: 0.15,
  mean_lead_trading_days: 3,
  mean_waiting_max_adverse_excursion_pct: -2.5,
  means_scope: "evaluated_first_observations_only",
};

const windowGroups = {
  all_selected: stats,
  top_3: stats,
  remaining_after_3: { ...stats, confirmation_rate: 0.4 },
  top_5: { ...stats, confirmation_rate: 0.5 },
  remaining_after_5: { ...stats, confirmation_rate: 0.3 },
};

const validationFixture: DailyRadarValidationResponse = {
  diagnostic_version: "daily-radar-observation-v1",
  as_of_date: "2026-07-16",
  sample_start_date: "2026-04-18",
  sample_end_date: "2026-07-16",
  lookback_days: 90,
  calendar_through_date: "2026-07-16",
  last_evaluated_date: "2026-07-15",
  default_cohort_id: "current",
  cohorts: [
    {
      id: "current",
      strategy: { scoring_version: "s1", rule_version: "r1", config_version: "c1", selection_version: "v1" },
      signal_start_date: "2026-06-01",
      signal_end_date: "2026-07-16",
      windows: {
        "5": windowGroups,
        "10": { ...windowGroups, top_3: { ...stats, confirmation_rate: 0.7, status_counts: { confirmed: 14, invalidated: 3, unconfirmed: 3 } } },
        "20": windowGroups,
      },
    },
  ],
};

const qualityStats = {
  sample_count: 10, evaluated_count: 8, signal_date_count: 4, distinct_symbol_count: 6,
  missing_outcome_count: 0, skipped_count: 0, immature_count: 2, missing_metric_count: 0,
  benchmark_symbols: ["TAIEX"], coverage_complete: true, positive_excess_count: 6,
  positive_excess_rate: .75, median_excess_return_pct: 2.5,
};

test("Validation supports 40 and 60 trading-day windows and requests longer history", async ({ page }) => {
  const body = structuredClone(validationFixture);
  body.cohorts[0].windows["40"] = windowGroups;
  body.cohorts[0].windows["60"] = Object.fromEntries(Object.entries(windowGroups).map(([key, value]) =>
    [key, { ...value, confirmation_rate: .8 }]));
  await setup(page, body);
  await page.route("**/daily-radar/validation?lookback_days=365", (route) => route.fulfill({
    contentType: "application/json", body: JSON.stringify({ ...body, lookback_days: 365 }),
  }));
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "40 日", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  await page.getByRole("button", { name: "60 日", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("80.0%");
  await page.getByLabel("驗證樣本期間").selectOption("365");
  await audit(page).click();
  await expect(page.getByText("樣本範圍（最近 365 日）", { exact: true })).toBeVisible();
});

test("Next-open research shows downside, cost sensitivity and insufficient confidence without false zeros", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const researchStats = { ...qualityStats, evaluated_count: 10, immature_count: 0,
    median_return_pct: 10, worst_decile_mean_return_pct: -8,
    worst_adverse_excursion_pct: -12, median_adverse_excursion_pct: -4,
    risk_sample_count: 10, missing_risk_count: 0, missing_reasons: {} };
  const confidence = { status: "insufficient_blocks" as const, method: "paired_daily_moving_block_bootstrap" as const,
    level: .95, block_trading_days: 5, minimum_blocks: 10, paired_date_count: 4, effective_block_count: 0,
    mean_difference_pct: 2, lower_pct: null, upper_pct: null };
  const scenario = { selected: researchStats, top_3: researchStats, top_5: researchStats,
    comparable_shadow: researchStats, confidence, observed_positive_capture_share: .5,
    population_scope: "observed_daily_comparable_pool" as const };
  body.cohorts[0].research_pool_comparison = { "5": {
    validation_version: "daily-radar-next-open-price-v1", return_basis: "next_open", price_basis: "unadjusted_price",
    dividends_included: false, cost_model: "assumed_total_cost_percentage_points", last_evaluated_date: "2026-07-15",
    cost_scenarios: { "0": scenario, "0.5": { ...scenario, selected: { ...researchStats, median_return_pct: 9.5 } },
      "1": scenario },
  }};
  body.cohorts[0].pool_comparison = { "5": { selected: qualityStats, top_3: qualityStats, top_5: qualityStats,
    comparable_shadow: qualityStats, population_scope: "observed_daily_comparable_pool", observed_positive_capture_share: .5 }};
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("columnheader")).toHaveCount(5);
  await expect(panel.getByText("-12.0%", { exact: true })).toHaveCount(4);
  await expect(panel.getByText("-8.0%", { exact: true })).toHaveCount(4);
  await expect(panel.getByTestId("research-confidence")).toContainText("觀察期尚短，暫無法下定論");
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("假設總成本").selectOption("0.5");
  await expect(panel.getByText("9.5%", { exact: true })).toBeVisible();
  for (const width of [1280, 320, 375]) {
    await page.setViewportSize({ width, height: 812 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  }
  await page.screenshot({ path: test.info().outputPath("next-open-research-mobile.png"), fullPage: true });
  const research = body.cohorts[0].research_pool_comparison["5"];
  for (const scenario of Object.values(research.cost_scenarios)) {
    scenario.confidence = { ...confidence, status: "estimated", paired_date_count: 50,
      effective_block_count: 10, lower_pct: -.5, upper_pct: 3 };
  }
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(panel.getByTestId("research-confidence")).toContainText("95% 估計區間：-0.5% ～ 3.0%");
  await expect(panel.getByTestId("research-confidence")).toContainText("差異尚未達統計顯著，仍在隨機波動範圍");
  for (const scenario of Object.values(research.cost_scenarios)) {
    for (const key of ["selected", "top_3", "top_5", "comparable_shadow"] as const) {
      scenario[key] = { ...scenario[key], coverage_complete: false, evaluated_count: 0,
        median_return_pct: null, median_excess_return_pct: null, positive_excess_rate: null,
        worst_adverse_excursion_pct: null, median_adverse_excursion_pct: null,
        worst_decile_mean_return_pct: null, risk_sample_count: 0, skipped_count: 10,
        missing_reasons: { missing_entry_open: 10 } };
    }
    scenario.confidence = { ...confidence, status: "calendar_missing", effective_block_count: null };
    scenario.observed_positive_capture_share = null;
  }
  research.last_evaluated_date = null;
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(panel.getByTestId("research-confidence")).toContainText("完整日期區塊無法判定");
  await expect(panel.getByText("0.0%", { exact: true })).toHaveCount(0);
  await audit(page).click();
  await expect(page.getByText(/缺少股票次日開盤價 10 筆/)).toHaveCount(4);
  await page.getByLabel("報酬計算口徑").selectOption("signal_close");
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole("tabpanel", { name: "模擬報酬與風險" })).toContainText("訊號日收盤起算，未扣交易成本");
});

test("Pool quality compares saved selected and shadow samples with explicit scope", async ({ page }) => {
  const body = structuredClone(validationFixture);
  body.cohorts[0].pool_comparison = { "5": {
    selected: qualityStats, top_3: qualityStats, top_5: qualityStats,
    comparable_shadow: { ...qualityStats, positive_excess_rate: .5, median_excess_return_pct: -.5 },
    population_scope: "observed_daily_comparable_pool", observed_positive_capture_share: .6,
  } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const panel = page.getByRole("heading", { name: "候選池選股與排序品質 · 5 日" }).locator("..");
  await expect(panel).toContainText("非獨立交易樣本");
  await expect(panel).toContainText("非全市場召回率");
  await expect(panel.getByRole("row", { name: /未入選對照組/ })).toContainText("50.0%");
  await expect(panel.getByRole("row", { name: /未入選對照組/ })).toContainText("-0.5%");
  await expect(page.getByTestId("pool-capture-share")).toHaveText("60.0%");
  for (const width of [1280, 320, 375]) {
    await page.setViewportSize({ width, height: 812 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  }
  await page.screenshot({ path: test.info().outputPath("candidate-pool-quality-mobile.png"), fullPage: true });
  await page.getByRole("button", { name: "10 日", exact: true }).click();
  await expect(page.getByTestId("pool-capture-share")).toHaveCount(0);
  await diagnosticTab(page).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
});

test("Missing pool outcomes keep rates unavailable", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const missing = { ...qualityStats, missing_outcome_count: 1, coverage_complete: false,
    positive_excess_rate: null, median_excess_return_pct: null };
  body.cohorts[0].pool_comparison = { "5": {
    selected: missing, top_3: missing, top_5: missing, comparable_shadow: qualityStats,
    population_scope: "observed_daily_comparable_pool", observed_positive_capture_share: null,
  } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const panel = page.getByRole("heading", { name: "候選池選股與排序品質 · 5 日" }).locator("..");
  await expect(panel.getByRole("row", { name: /全部入池/ })).toContainText("資料不足");
  await expect(page.getByTestId("pool-capture-share")).toHaveText("資料不足或尚待累積");
});

async function setup(page: Parameters<typeof authenticate>[0], body: unknown = validationFixture) {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun });
  await page.route("**/daily-radar/validation", (route) =>
    route.fulfill({
      contentType: "application/json",
      body: JSON.stringify(body),
    }),
  );
  await page.goto("/daily-radar");
}

test("Validation is a lazy read-only tab with period and priority comparisons", async ({ page }) => {
  const requests: string[] = [];
  page.on("request", (req) => {
    if (req.url().includes("/daily-radar/validation")) requests.push(req.method());
  });
  await setup(page);
  await expect(page.getByRole("heading", { name: "候選觀察清單" })).toBeVisible();
  expect(requests).toHaveLength(0);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByRole("heading", { name: "雷達歷史成績單" })).toBeVisible();
  await expect(page.getByRole("button", { name: "10 日", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "優先觀察（前 3 檔）" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  await page.getByRole("button", { name: "10 日", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  await page.getByRole("button", { name: "延伸範圍（前 5 檔）", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("50.0%");
  await expect(page.getByRole("columnheader", { name: "每日前 5 檔" })).toBeVisible();
  await page.getByRole("tab", { name: "觀察名單", exact: true }).click();
  await expect(page.getByRole("heading", { name: "候選觀察清單" })).toBeVisible();
  expect(requests).toEqual(["GET"]);
});

test("Monthly reports load on expansion with authentication and export the selected month on both tracks", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const requests: string[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname === "/daily-radar/calibration/monthly") {
      requests.push(`${request.method()} ${url.search || "latest"} ${request.headers().authorization}`);
    }
  });
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const card = page.getByTestId("monthly-calibration-card");
  const toggle = card.getByText("月度校準與規則覆核紀錄", { exact: true });
  await expect(toggle).toBeVisible();
  await expect(card).toHaveJSProperty("open", false);
  expect(requests).toEqual([]);
  await toggle.click();
  const selector = card.getByLabel("檢視校準月份");
  await expect(selector).toHaveValue("2026-11");
  await expect(selector.locator("option")).toHaveText(["2026-11", "2026-10"]);
  expect(requests).toEqual(["GET latest Bearer e2e-token"]);
  const radar = card.getByRole("region", { name: "Daily Radar 規則覆核" });
  const general = card.getByRole("region", { name: "一般分析信心校準" });
  await expect(radar).toContainText("daily-radar-rule-review-v6");
  await expect(radar).toContainText("2026-12-06 04:30");
  await expect(radar).toContainText("尚未達標");
  await expect(radar).toContainText("樣本不足，維持目前層級");
  await expect(radar).toContainText("成熟月份不足");
  await expect(radar).toContainText("3 個月");
  await expect(radar).toContainText("120 筆");
  await expect(radar).toContainText("95.0%");
  await expect(general.getByText("達標", { exact: true })).toBeVisible();
  await expect(general).toContainText("6 個月");
  await expect(general).toContainText("130 筆");
  await expect(card).not.toContainText(/insufficient_|keep_current_tier/);

  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const selected = monthlyCalibration("2026-10");
  await page.route("**/daily-radar/calibration/monthly?month=2026-10", async route => {
    await pending;
    // The selected report has dropped out of the latest months while the card was open.
    await route.fulfill({ json: { ...selected, available_months: ["2026-11"] } });
  });
  await selector.selectOption("2026-10");
  try {
    await expect(card.getByRole("status")).toContainText("正在讀取月報");
    await expect(card.getByRole("button", { name: /複製報告|下載/ })).toHaveCount(0);
  } finally {
    release();
  }
  await expect(radar).toContainText("80 筆");
  await expect(selector).toHaveValue("2026-10");
  await expect(selector.locator("option")).toHaveText(["2026-11", "2026-10"]);
  await expect(radar.getByText("最低月驗證覆蓋率").locator("..")).toContainText("—");
  await expect(radar.getByText("重播覆蓋率").locator("..")).toContainText("0.0%");
  await expect(radar).toContainText("未判定");
  await expect(radar).toContainText("其他檢核項目");
  await expect(general).toContainText("90 筆");
  await expect(general).toContainText("基準重播結果不一致");
  await expect(card).not.toContainText(/new_action_code|new_gate_code|baseline_replay_mismatch/);
  expect(requests).toEqual(["GET latest Bearer e2e-token", "GET ?month=2026-10 Bearer e2e-token"]);

  for (const [section, report, filename] of [
    [radar, selected.daily_radar_rule_review, "2026-10-daily-radar-rule-review.md"],
    [general, selected.general_analysis_calibration, "2026-10-general-analysis-calibration.md"],
  ] as const) {
    const markdown = report!.report_markdown;
    await expect(section.locator("pre")).toBeHidden();
    await section.getByText("展開完整報告（Markdown）").click();
    await expect(section.locator("pre")).toBeVisible();
    expect(await section.locator("pre").textContent()).toBe(markdown);
    await section.getByRole("button", { name: "複製報告" }).click();
    await expect(section.getByText("已複製", { exact: true })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(markdown);
    const downloading = page.waitForEvent("download");
    await section.getByRole("button", { name: "下載 .md" }).click();
    const download = await downloading;
    expect(download.suggestedFilename()).toBe(filename);
    expect(await readFile(await download.path(), "utf8")).toBe(markdown);
  }
  for (const width of [1280, 375, 320]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    expect(await card.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  }
});

test("Monthly reports distinguish loading, retry, no saved reports and an absent track", async ({ page }) => {
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const card = page.getByTestId("monthly-calibration-card");
  const url = "**/daily-radar/calibration/monthly";
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route(url, async route => {
    await pending;
    await route.fulfill({ status: 503, json: { detail: "internal_error_code" } });
  });
  await card.getByText("月度校準與規則覆核紀錄").click();
  await expect(card.getByRole("status")).toContainText("正在讀取月報");
  release();
  await expect(card.getByRole("alert")).toContainText("月報讀取失敗");
  await expect(card).not.toContainText("internal_error_code");
  await page.route(url, route => route.fulfill({ json: {
    available_months: [], selected_month: null, daily_radar_rule_review: null, general_analysis_calibration: null,
  } }));
  await card.getByRole("button", { name: "重新讀取月報" }).click();
  await expect(card).toContainText("每月 6 日");
  await expect(card.getByLabel("檢視校準月份")).toHaveCount(0);
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");

  await page.route(url, route => route.fulfill({ json: { ...monthlyCalibration(), general_analysis_calibration: null } }));
  await page.reload();
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await card.getByText("月度校準與規則覆核紀錄").click();
  await expect(card.getByRole("region", { name: "一般分析信心校準" })).toContainText("本月尚未保存這份報告");
  await expect(card.getByRole("button", { name: "複製報告" })).toHaveCount(1);
});

test("Validation explains missing and immature data without displaying false zero rates", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const empty = {
    ...stats,
    evaluated_observation_count: 0,
    confirmation_rate: null,
    invalidation_rate: null,
    coverage_complete: false,
    missing_diagnostic_count: 12,
    immature_observation_count: 8,
    mean_lead_trading_days: null,
    mean_waiting_max_adverse_excursion_pct: null,
    status_counts: {},
    missing_reasons: {},
  };
  body.cohorts[0].windows["5"] = Object.fromEntries(Object.keys(windowGroups).map((key) => [key, empty]));
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await expect(page.getByText("尚未累積可評估結果", { exact: true })).toBeVisible();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("資料不足");
  await expect(page.getByRole("alert")).toContainText("有資料缺口");
  await audit(page).click();
  await expect(page.getByText("尚未計算突破診斷", { exact: true })).toBeVisible();
  await expect(page.getByText("資料尚未涵蓋完整觀察期", { exact: true })).toBeVisible();
  await expect(page.getByText("0.0%", { exact: true })).toHaveCount(0);
});

test("Validation handles no history and a first read failure with retry", async ({ page }) => {
  await setup(page, { ...validationFixture, cohorts: [], default_cohort_id: null });
  await page.route("**/daily-radar/validation", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ detail: "temporary failure" }),
    }),
  );
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByText("驗證結果暫時無法載入", { exact: true })).toBeVisible();
  await page.unroute("**/daily-radar/validation");
  await page.route("**/daily-radar/validation", (route) =>
    route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({ ...validationFixture, cohorts: [], default_cohort_id: null }),
    }),
  );
  await page.getByRole("button", { name: "重新讀取驗證結果" }).click();
  await expect(page.getByText("目前沒有可統計的觀察批次", { exact: true })).toBeVisible();
});

test("Validation preserves previous statistics during refresh and refresh failure", async ({ page }) => {
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/daily-radar/validation", async (route) => {
    await pending;
    await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "failed" }) });
  });
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  try {
    await expect(page.getByRole("button", { name: "讀取中…", exact: true })).toBeVisible();
    await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  } finally {
    release();
  }
  await expect(page.getByText("更新失敗，以下保留上次成功讀取的驗證結果。", { exact: true })).toBeVisible();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
});

test("Validation renders at desktop and mobile widths without page overflow", async ({ page }) => {
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  for (const width of [1440, 1280, 375, 320]) {
    await page.setViewportSize({ width, height: 1000 });
    await expect(page.getByRole("heading", { name: "雷達歷史成績單" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: test.info().outputPath(`daily-radar-validation-${width}.png`), fullPage: true });
  }
});

test("Validation keeps strategy cohorts separate and supports keyboard tab navigation", async ({ page }) => {
  const old = structuredClone(validationFixture.cohorts[0]);
  old.id = "old";
  old.strategy.selection_version = "old-v1";
  old.windows["10"].top_3.confirmation_rate = 0.2;
  await setup(page, { ...validationFixture, cohorts: [...validationFixture.cohorts, old] });
  const observations = page.getByRole("tab", { name: "觀察名單", exact: true });
  await observations.focus();
  await observations.press("ArrowRight");
  await expect(page.getByRole("tab", { name: "驗證結果", exact: true })).toBeFocused();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("策略批次").selectOption("old");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("20.0%");
  await page.getByLabel("策略批次").selectOption("current");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
});

test("Validation shows initial loading and labels means from incomplete coverage", async ({ page }) => {
  const body = structuredClone(validationFixture);
  body.cohorts[0].windows["10"].top_3.coverage_complete = false;
  body.cohorts[0].windows["10"].top_3.confirmation_rate = null;
  await setup(page, body);
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/daily-radar/validation", async (route) => {
    await pending;
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  try {
    await expect(page.getByText("正在讀取驗證結果…", { exact: true })).toBeVisible();
  } finally {
    release();
  }
  await expect(page.getByTestId("confirmation-rate")).toHaveText("資料不足");
  await expect(page.getByText("部分樣本 · 僅計已確認突破，按交易日計算", { exact: true })).toBeVisible();
  await expect(page.getByText("部分樣本 · 以首次訊號收盤至等待結束期間低點計算", { exact: true })).toBeVisible();
});

function partialValidation() {
  const body = structuredClone(validationFixture);
  const coverage = { coverage_status: "partial" as const, coverage_complete: false, coverage_ratio: .927,
    evaluable_count: 41, excluded_event_count: 1, data_gap_count: 3 };
  const observation = { ...stats, ...coverage, selected_count: 44, signal_date_count: 40,
    evaluated_observation_count: 38, evaluated_signal_date_count: 38, evaluated_distinct_symbol_count: 38,
    immature_observation_count: 2, excluded_repeat_count: 0, skipped_validation_count: 1, missing_outcome_count: 3,
    status_counts: { confirmed: 19, invalidated: 4, unconfirmed: 15 }, confirmation_rate: .5, invalidation_rate: 4 / 38 };
  body.cohorts[0].windows["5"] = Object.fromEntries(Object.keys(windowGroups).map(key => [key, observation]));
  const selected = { ...qualityStats, ...coverage, sample_count: 44, evaluated_count: 38, signal_date_count: 38,
    distinct_symbol_count: 38, skipped_count: 1, missing_outcome_count: 3, positive_excess_count: 19,
    positive_excess_rate: .5, median_return_pct: 3.5, worst_decile_mean_return_pct: -8,
    worst_adverse_excursion_pct: -12, median_adverse_excursion_pct: -4, risk_sample_count: 38,
    missing_risk_count: 0, missing_reasons: { stock_distribution_in_window: 1, missing_outcome: 3 } };
  const scenario = { selected, top_3: selected, top_5: selected, comparable_shadow: selected,
    population_scope: "observed_daily_comparable_pool" as const, observed_positive_capture_share: .5,
    confidence: { status: "insufficient_blocks" as const, method: "paired_daily_moving_block_bootstrap" as const,
      coverage_basis: "partial" as const, level: .95, block_trading_days: 5, minimum_blocks: 10,
      paired_date_count: 37, effective_block_count: 7, mean_difference_pct: 1.2, lower_pct: null, upper_pct: null } };
  body.cohorts[0].pool_comparison = { "5": scenario };
  body.cohorts[0].research_pool_comparison = { "5": {
    validation_version: "daily-radar-next-open-price-v2", return_basis: "next_open", price_basis: "unadjusted_price",
    dividends_included: false, cost_model: "assumed_total_cost_percentage_points", last_evaluated_date: "2026-07-15",
    cost_scenarios: { "0": scenario },
  } };
  return body;
}

test("Partial coverage publishes six next-open metrics and observation rates with event exclusions", async ({ page }) => {
  await setup(page, partialValidation());
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  const row = panel.getByRole("row", { name: /全部入池/ });
  await expect(row.getByRole("rowheader")).toContainText("部分樣本 92.7%");
  await expect(row.getByRole("cell")).toHaveText([
    "38／44訊號日／股票數 38／38", "50.0%", "2.5%價格報酬 3.5%",
    "中位回撤 -4.0%回撤樣本 38/41 筆（92.7%）最差 10% 平均 -8.0%期間最深跌幅 -12.0%",
  ]);
  const summary = panel.getByRole("region", { name: "樣本覆蓋與累積進度" });
  for (const label of ["92.7%", "部分樣本（≥85% 可參考）", "未滿期 2", "事件排除 1", "異常缺漏 3"]) {
    await expect(summary).toContainText(label);
  }
  await diagnosticTab(page).click();
  const confirmation = page.getByTestId("confirmation-rate");
  await expect(confirmation).toHaveText("50.0%");
  await expect(confirmation.locator("..")).toContainText("部分樣本");
  const invalidation = page.getByRole("tabpanel", { name: "技術結構追蹤" }).getByText("突破前失效率", { exact: true }).first().locator("..");
  await expect(invalidation).toContainText("10.5%");
  await expect(invalidation).toContainText("部分樣本");
  await expect(page.getByRole("row", { name: /資料完整度/ }).getByRole("cell")).toHaveText([...Array(3).fill("部分樣本（92.7%）"), "—"]);
  await audit(page).click();
  await expect(page.getByText("合法市場事件排除（拆股／減資／停牌／下市）", { exact: true }).locator("+ dd")).toHaveText("1");
  await expect(page.getByText("異常缺漏", { exact: true }).locator("+ dd")).toHaveText("3");
  await expect(page.getByText("0.0%", { exact: true })).toHaveCount(0);
  for (const width of [1440, 1280, 375, 320]) {
    await page.setViewportSize({ width, height: 812 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
  await riskTab(page).click();
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("報酬計算口徑").selectOption("signal_close");
  const legacyPool = page.getByRole("heading", { name: "候選池選股與排序品質 · 5 日" }).locator("..");
  await expect(legacyPool.getByRole("columnheader")).toHaveCount(5);
  await expect(legacyPool.getByRole("row", { name: /全部入池.*部分樣本 92.7%/ }).getByRole("cell"))
    .toHaveText(["38／44訊號日／股票數 38／38", "50.0%", "2.5%", "未滿期 2／事件排除 1／異常缺漏 3"]);
  await expect(page.getByTestId("pool-capture-share")).toHaveText("50.0%");
});

test("Seven paired blocks show progress and the daily point estimate before a confidence interval", async ({ page }) => {
  const body = partialValidation();
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const ci = page.getByTestId("research-confidence");
  const progress = ci.getByRole("progressbar", { name: "完整日期區塊累積進度" });
  await expect(progress).toHaveAttribute("value", "7");
  await expect(progress).toHaveAttribute("max", "10");
  await expect(ci).toContainText("已累積 7 / 10 個完整日期區塊，37 個配對日期");
  await expect(ci).toContainText("目前每日平均超額差（點估計）：1.2%");
  await expect(ci).toContainText("基於部分已覆蓋樣本（≥85%）");
  await expect(ci).toContainText("達 10 個完整日期區塊且配對日期覆蓋率達 80% 後，才估計 95% 區間");
  await expect(ci).not.toContainText("95% 估計區間：");
  body.cohorts[0].research_pool_comparison!["5"].cost_scenarios["0"].confidence.minimum_blocks = 20;
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(progress).toHaveAttribute("max", "20");
  await expect(ci).toContainText("已累積 7 / 20 個完整日期區塊，37 個配對日期");
});

test("The header identifies the confirmed calendar cutoff separately from the query date", async ({ page }) => {
  await setup(page, { ...validationFixture, effective_as_of_date: "2026-07-14", calendar_through_date: "2026-07-14" });
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByRole("alert").getByText("統計基準日（日曆確認至）2026-07-14，查詢日 2026-07-16")).toBeVisible();
});

test("Changing the lookback keeps the previous period and statistics until the new response arrives", async ({ page }) => {
  const next = structuredClone(validationFixture);
  next.lookback_days = 180;
  next.sample_start_date = "2026-01-18";
  next.cohorts[0].windows["10"].top_3.confirmation_rate = .8;
  await setup(page);
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const url = "**/daily-radar/validation?lookback_days=180";
  await page.route(url, async route => {
    await pending;
    await route.fulfill({ json: next });
  });
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const confirmation = page.getByTestId("confirmation-rate");
  await expect(confirmation).toHaveText("70.0%");
  await audit(page).click();
  const request = page.waitForRequest(url);
  await page.getByLabel("驗證樣本期間").selectOption("180");
  try {
    await request;
    await expect(page.getByText("樣本範圍（最近 90 日）", { exact: true })).toBeVisible();
    await expect(confirmation).toHaveText("70.0%");
    await expect(page.getByText("正在讀取驗證結果…")).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByText("樣本範圍（最近 180 日）", { exact: true })).toBeVisible();
  await expect(confirmation).toHaveText("80.0%");
});

test("Research distinguishes immature windows, small publishable samples and insufficient coverage", async ({ page }) => {
  const body = partialValidation();
  const report = body.cohorts[0].research_pool_comparison!["5"].cost_scenarios["0"];
  const unavailable = { median_return_pct: null, median_excess_return_pct: null, positive_excess_rate: null,
    worst_decile_mean_return_pct: null, worst_adverse_excursion_pct: null, median_adverse_excursion_pct: null };
  report.top_3 = { ...report.top_3, ...unavailable, coverage_status: "insufficient", coverage_ratio: null,
    evaluated_count: 0, evaluable_count: 0, sample_count: 4, immature_count: 4, excluded_event_count: 0, data_gap_count: 0 };
  report.top_5 = { ...report.top_5, coverage_ratio: .9, sample_count: 10, evaluated_count: 9,
    evaluable_count: 10, worst_decile_mean_return_pct: null, immature_count: 0, excluded_event_count: 0, data_gap_count: 1 };
  report.comparable_shadow = { ...report.comparable_shadow, ...unavailable, coverage_status: "insufficient", coverage_ratio: .8,
    sample_count: 10, evaluated_count: 8, evaluable_count: 10, immature_count: 0, excluded_event_count: 0, data_gap_count: 2 };
  report.confidence = { ...report.confidence, status: "incomplete_coverage", coverage_basis: "insufficient",
    paired_date_count: 0, effective_block_count: 0, mean_difference_pct: null };
  report.observed_positive_capture_share = null;
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  await expect(panel.getByRole("row", { name: /每日前 3 檔/ }).getByText("尚待滿期", { exact: true })).toHaveCount(6);
  await expect(panel.getByRole("row", { name: /每日前 5 檔/ })).toContainText("需至少 10 筆樣本");
  await expect(panel.getByRole("row", { name: /未入選對照組/ }).getByText("資料不足（低於 85%）", { exact: true })).toHaveCount(6);
  await expect(panel.getByText("0.0%", { exact: true })).toHaveCount(0);
});

test("Verdict, overview and distribution follow the selected window and priority", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const windows = body.cohorts[0].windows;
  windows["40"] = { ...windowGroups, top_3: { ...stats, confirmation_rate: .8, mean_lead_trading_days: 14 } };
  windows["60"] = { ...windowGroups, top_3: { ...stats, coverage_status: "insufficient",
    data_gap_count: 0, selected_count: 20, excluded_repeat_count: 0, coverage_complete: false, evaluated_observation_count: 0, immature_observation_count: 20,
    evaluable_count: 0, confirmation_rate: null, invalidation_rate: null, status_counts: {} } };
  windows["5"].top_5 = { ...stats, status_counts: { confirmed: 10, unconfirmed: 10 },
    confirmation_rate: .5, invalidation_rate: 0 };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果" }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  const verdict = page.getByRole("region", { name: "策略體檢結論" });
  const health = page.getByLabel("資料健康狀態", { exact: true });
  await expect(health).toContainText("可判讀");
  const horizons = page.getByRole("region", { name: "各天期演變一覽" });
  await expect(horizons).toContainText("短波");
  await expect(horizons).toContainText("中波");
  await expect(horizons.getByRole("button", { name: "檢視 10 日明細" })).toContainText("70.0%");
  const forty = horizons.getByRole("button", { name: "檢視 40 日明細" });
  await expect(forty).toContainText("80.0%");
  await expect(forty).toContainText("14.0 天");
  await expect(verdict).toContainText("突破率高 20.0 pp（較佳）");
  const chart = page.getByRole("tabpanel", { name: "技術結構追蹤" }).getByRole("img", { name: /滿期結果分佈/ });
  await expect(chart).toHaveAccessibleName(/突破確認 60.0%.*滿期盤整未表態 25.0%.*突破前失效 15.0%/);
  await expect(page.getByText("4.0x", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "延伸範圍（前 5 檔）", exact: true }).click();
  await expect(verdict).toContainText("前 5 檔");
  await expect(verdict).toContainText("失效率低 15.0 pp（較佳）");
  await expect(page.getByText("尚無失效樣本", { exact: true })).toBeVisible();
  await expect(page.locator("main")).not.toContainText(/Infinity|NaN/);
  await page.getByRole("button", { name: "優先觀察（前 3 檔）", exact: true }).click();
  await forty.click();
  await expect(page.getByRole("button", { name: "40 日", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("80.0%");
  for (const day of [10, 20, 40, 60, 5]) {
    const button = page.getByRole("button", { name: day + " 日", exact: true });
    await button.click();
    await expect(button).toHaveAttribute("aria-pressed", "true");
    await expect(horizons.getByRole("button", { name: `檢視 ${day} 日明細` })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("heading", { name: "每日前 3 檔 · " + day + " 日觀察" })).toBeVisible();
    if (day === 60) {
      await expect(verdict).toContainText("樣本累積中");
      await expect(health).toContainText("正常等待滿期，非異常");
      await expect(page.getByRole("alert")).toHaveCount(0);
      await expect(chart).toHaveCount(0);
    }
  }
  await diagnosticTab(page).focus();
  for (const [key, tab] of [["ArrowRight", riskTab(page)], ["Home", diagnosticTab(page)],
    ["End", riskTab(page)], ["ArrowLeft", diagnosticTab(page)]] as const) {
    await page.keyboard.press(key);
    await expect(tab).toBeFocused();
    await expect(tab).toHaveAttribute("aria-selected", "true");
  }
});

test("Return sample gaps alone open the validation audit from the header", async ({ page }) => {
  const body = structuredClone(validationFixture);
  body.cohorts[0].pool_comparison = { "5": {
    selected: qualityStats, top_3: qualityStats, top_5: qualityStats,
    comparable_shadow: { ...qualityStats, sample_count: 13, data_gap_count: 3 },
    population_scope: "observed_daily_comparable_pool", observed_positive_capture_share: .5,
  } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果" }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("模擬報酬與風險");
  const details = audit(page).locator("..");
  await expect(details).toHaveJSProperty("open", false);
  await alert.getByRole("button", { name: "展開資料健康與稽核明細" }).click();
  await expect(details).toHaveJSProperty("open", true);
});

test("A data gap links to the collapsed audit and an unknown cutoff stays explicit", async ({ page }) => {
  const body = partialValidation();
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果" }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  const details = audit(page).locator("..");
  await expect(details).toHaveJSProperty("open", false);
  await expect(page.getByRole("alert")).toContainText("有資料缺口");
  await page.getByRole("alert").getByRole("button").click();
  await expect(details).toHaveJSProperty("open", true);
  await expect(audit(page)).toBeInViewport();
  await expect(details.getByText("異常缺漏", { exact: true }).locator("+ dd")).toHaveText("3");
  body.effective_as_of_date = null;
  await page.getByRole("button", { name: "10 日", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("日曆");
  await expect(page.getByRole("alert")).toContainText("統計基準日無法確認，查詢日 2026-07-16");
});

test("Four verdicts follow scope, saved cost scenarios and the benchmark comparison", async ({ page }) => {
  const body = partialValidation();
  const cohort = body.cohorts[0];
  cohort.windows["10"].remaining_after_3 = { ...stats, confirmation_rate: .4, invalidation_rate: .2 };
  const research = cohort.research_pool_comparison!["5"];
  cohort.research_pool_comparison!["10"] = research;
  const report = research.cost_scenarios["0"];
  report.top_3 = { ...report.top_3, positive_excess_rate: .65 };
  report.comparable_shadow = { ...report.comparable_shadow, median_excess_return_pct: -.5 };
  research.cost_scenarios["0.5"] = { ...report, top_3: {
    ...report.top_3, positive_excess_rate: .6, median_excess_return_pct: 2, worst_decile_mean_return_pct: -8.5,
  } };
  cohort.pool_comparison!["10"] = {
    ...report, selected: { ...report.selected, positive_excess_rate: .8, median_excess_return_pct: 4 },
  };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const cards = page.getByRole("region", { name: "策略體檢結論" });
  await expect(cards.getByRole("article")).toHaveCount(4);
  const breakout = cards.getByRole("article", { name: /首次入選/ });
  const wait = cards.getByRole("article", { name: /等幾天/ });
  const returns = cards.getByRole("article", { name: /跑贏大盤/ });
  const ranking = cards.getByRole("article", { name: /排名/ });
  await expect(breakout).toContainText("首次入選去重");
  await expect(breakout).toContainText("已滿期結案 20 筆首次觀察中，14 筆在 10 日內站上壓力、3 筆先跌破支撐、3 筆盤整未表態。（另有 5 筆尚未滿期）");
  await expect(wait).toContainText("3.0 天");
  await expect(wait).toContainText("-2.5%");
  await expect(returns).toContainText("每日全部訊號");
  for (const value of ["65.0%", "2.5%", "-4.0%", "-8.0%", "部分樣本"]) await expect(returns).toContainText(value);
  await expect(ranking).toContainText("前 3 檔較有優勢");
  await expect(ranking).toContainText("突破率高 30.0 pp（較佳）");
  await expect(ranking).toContainText("失效率低 5.0 pp（較佳）");
  await expect(ranking).toContainText("7 / 10");
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("假設總成本").selectOption("0.5");
  for (const value of ["60.0%", "2.0%", "-4.0%", "-8.5%", "已扣假設成本 0.5%"]) await expect(returns).toContainText(value);
  await page.getByRole("button", { name: "全部入池", exact: true }).click();
  const all = cards.getByRole("article", { name: /全部入池/ });
  for (const value of ["2.5%", "-0.5%", "觀察期尚短，暫無法下定論"]) await expect(all).toContainText(value);
  await expect(page.getByRole("heading", { name: "全部入池 · 10 日觀察" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: /前 3 檔/ })).toBeVisible();
  await riskTab(page).click();
  const currentRow = page.getByRole("row").filter({ has: page.getByText("目前關注", { exact: true }) });
  await expect(currentRow).toHaveCount(1);
  await expect(currentRow.getByRole("rowheader")).toContainText("全部入池");
  await page.getByLabel("報酬計算口徑").selectOption("signal_close");
  await expect(returns).toContainText("80.0%");
  await expect(returns).toContainText("4.0%");
  await expect(returns).toContainText("訊號日收盤");
  await expect(currentRow.getByRole("rowheader")).toContainText("全部入池");
  await page.getByRole("button", { name: "延伸範圍（前 5 檔）" }).click();
  await expect(currentRow.getByRole("rowheader")).toContainText("前 5 檔");
  await expect(page.getByRole("row", { name: /未入選對照組/ })).toContainText("符合基本資格但未進榜");
});

test("Recent closed examples filter by rank and horizon, link to analysis and preserve missing returns", async ({ page }) => {
  const body = partialValidation();
  const cohort = body.cohorts[0];
  cohort.research_pool_comparison!["10"] = cohort.research_pool_comparison!["5"];
  const example = {
    symbol: "2330.TW", name: "台積電", signal_date: "2026-06-10", daily_rank: 1,
    primary_bucket: "support_retest" as const, status: "confirmed" as const, support_reference: 98,
    resistance_reference: 106, lead_trading_days: 3, event_date: "2026-06-15",
    waiting_max_adverse_excursion_pct: -2.6, next_open_return_pct: 4, next_open_excess_return_pct: 2,
  };
  cohort.recent_examples = {
    "10": [
      { ...example, symbol: "ETF+6", name: "全池實例", daily_rank: 6, status: "invalidated" },
      { ...example, symbol: "0004.TW", name: "延伸實例", daily_rank: 4, status: "unconfirmed" },
      example,
      { ...example, symbol: "0002.TW", name: "缺報酬實例", daily_rank: 2, status: "unconfirmed",
        lead_trading_days: null, next_open_return_pct: null, next_open_excess_return_pct: null },
      ...Array.from({ length: 7 }, (_, i) => ({ ...example, symbol: `X${i}`, name: `較早實例 ${i}`, signal_date: "2026-05-04" })),
    ],
    "5": [{ ...example, symbol: "X5D", name: "五日實例" }],
  };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const examples = page.getByRole("region", { name: "近期結案實例" });
  const links = examples.getByRole("link");
  await expect(links).toHaveCount(8);
  await expect(examples.getByRole("link", { name: /延伸實例|全池實例/ })).toHaveCount(0);
  const first = examples.getByRole("listitem").filter({ has: page.getByRole("link", { name: /台積電/ }) });
  await expect(first.getByRole("link")).toHaveAttribute("href", "/analyze?symbol=2330.TW");
  for (const text of ["#1", "2026-06-10", "98", "106", "第 3 天突破", "等待回撤 -2.6%", "確認突破", "4.0%", "2.0%"])
    await expect(first).toContainText(text);
  for (const width of [1440, 375]) {
    await page.setViewportSize({ width, height: width === 1440 ? 900 : 812 });
    await page.screenshot({ path: test.info().outputPath(`validation-full-showcase-${width}.png`), fullPage: true });
  }
  await examples.getByRole("button", { name: /展開/ }).click();
  await expect(links).toHaveCount(9);
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("假設總成本").selectOption("0.5");
  await expect(first).toContainText("3.5%");
  await expect(first).toContainText("1.5%");
  const missing = examples.getByRole("listitem").filter({ has: page.getByRole("link", { name: /缺報酬實例/ }) });
  await expect(missing).toContainText("滿期盤整");
  await expect(missing.getByText("—", { exact: true })).toHaveCount(2);
  await expect(missing).not.toContainText("0.0%");
  await page.getByRole("button", { name: "延伸範圍（前 5 檔）" }).click();
  await expect(links).toHaveCount(8);
  await expect(examples.getByRole("link", { name: /延伸實例/ })).toBeVisible();
  await expect(examples.getByRole("link", { name: /全池實例/ })).toHaveCount(0);
  await page.getByRole("button", { name: "全部入池", exact: true }).click();
  await expect(examples.getByRole("link", { name: /全池實例/ })).toHaveAttribute("href", "/analyze?symbol=ETF%2B6");
  await expect(examples).toContainText("先跌破支撐");
  await page.getByRole("button", { name: "檢視 5 日明細" }).click();
  await expect(links).toHaveCount(1);
  await expect(links).toHaveText(/五日實例/);
  await page.getByRole("button", { name: "檢視 60 日明細" }).click();
  await expect(links).toHaveCount(0);
  await expect(examples.locator("p")).toHaveText("此觀察天期與範圍目前沒有可顯示的結案實例。");
  await page.getByRole("button", { name: "檢視 5 日明細" }).click();
  await links.click();
  await expect(page).toHaveURL(/\/analyze\?symbol=X5D$/);
});

for (const scenario of [
  {
    name: "a lagging calendar", effectiveDate: "2026-11-30", immature: 1, repeats: 0,
    breakout: "截至 2026-11-30 尚有 1 筆首次觀察未滿期，交易日曆尚未更新至查詢日。",
    waiting: "截至 2026-11-30 尚有 1 筆未滿期，待日曆更新並滿期後才可估計等待天數與回撤。",
    misleading: /正常累積|正常等待滿期/,
  },
  {
    name: "repeat selections only", effectiveDate: "2026-12-10", immature: 0, repeats: 1,
    breakout: "目前尚無有效首次觀察。",
    waiting: "目前尚無有效首次觀察，暫無法估計等待天數與回撤。",
    misleading: /尚待滿期/,
  },
]) {
  test(`First observation verdicts account for ${scenario.name}`, async ({ page }) => {
    const body = structuredClone(validationFixture);
    body.as_of_date = "2026-12-10";
    body.calendar_through_date = body.effective_as_of_date = scenario.effectiveDate;
    body.cohorts[0].windows["10"].top_3 = {
      ...stats, signal_date_count: 1, selected_count: 1, excluded_repeat_count: scenario.repeats,
      evaluated_observation_count: 0, evaluated_signal_date_count: 0, evaluated_distinct_symbol_count: 0,
      immature_observation_count: scenario.immature, data_gap_count: 0, status_counts: {},
      confirmation_rate: null, invalidation_rate: null, mean_lead_trading_days: null,
      mean_waiting_max_adverse_excursion_pct: null,
    };
    await setup(page, body);
    await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
    const breakout = page.getByRole("article", { name: /首次入選/ });
    const waiting = page.getByRole("article", { name: /等幾天/ });
    await expect(breakout).toContainText(scenario.breakout);
    await expect(waiting).toContainText(scenario.waiting);
    for (const card of [breakout, waiting]) await expect(card).not.toContainText(scenario.misleading);
  });
}

test("Breakout counts use only closed observations and disclose immature observations", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const groups = body.cohorts[0].windows["10"];
  groups.top_3 = { ...stats, selected_count: 10, excluded_repeat_count: 0, evaluated_observation_count: 4,
    evaluated_distinct_symbol_count: 4, evaluated_signal_date_count: 4, immature_observation_count: 6,
    confirmation_rate: 1, invalidation_rate: 0, status_counts: { confirmed: 4 } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const card = page.getByRole("article", { name: /首次入選/ });
  await expect(card).toContainText("已滿期結案 4 筆首次觀察中，4 筆在 10 日內站上壓力、0 筆先跌破支撐、0 筆盤整未表態。（另有 6 筆尚未滿期）");
  await expect(card).not.toContainText("每 10 檔");
  groups.top_3.status_counts = {};
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(card).toContainText("已滿期結案 4 筆首次觀察中，突破確認率 100.0%、突破前失效率 0.0%。（另有 6 筆尚未滿期）");
});

test("Ranking verdict distinguishes tradeoffs and lower invalidation from similar outcomes", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const groups = body.cohorts[0].windows["10"];
  const ranked = { ...stats, signal_date_count: 20, evaluated_signal_date_count: 20, selected_count: 50,
    evaluated_observation_count: 50, evaluated_distinct_symbol_count: 50, excluded_repeat_count: 0, immature_observation_count: 0 };
  groups.top_3 = { ...ranked, confirmation_rate: .7, invalidation_rate: .14,
    status_counts: { confirmed: 35, invalidated: 7, unconfirmed: 8 } };
  groups.remaining_after_3 = { ...ranked, confirmation_rate: .4, invalidation_rate: .1,
    status_counts: { confirmed: 20, invalidated: 5, unconfirmed: 25 } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const card = page.getByRole("article", { name: /排名/ });
  await expect(card.getByText("前 3 檔較常突破，也較常先跌破支撐", { exact: true })).toBeVisible();
  groups.top_3 = { ...ranked, confirmation_rate: .42, invalidation_rate: .04,
    status_counts: { confirmed: 21, invalidated: 2, unconfirmed: 27 } };
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(card.getByText("前 3 檔較少先跌破支撐", { exact: true })).toBeVisible();
});

test("Drawdown sample coverage is disclosed at 85 percent and suppresses values below it", async ({ page }) => {
  const body = partialValidation();
  const report = body.cohorts[0].research_pool_comparison!["5"].cost_scenarios["0"];
  report.top_3 = { ...report.top_3, ...qualityStats, coverage_status: "complete", coverage_ratio: 1,
    sample_count: 20, evaluated_count: 20, evaluable_count: 20, immature_count: 0, excluded_event_count: 0,
    data_gap_count: 0, positive_excess_count: 15, risk_sample_count: 17, missing_risk_count: 3,
    missing_reasons: { missing_risk_metric: 3 } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const q3Metric = page.getByRole("article", { name: /跑贏大盤/ }).getByText("中位回撤", { exact: true }).locator("..");
  const detail = page.getByRole("row", { name: /每日前 3 檔/ }).getByRole("cell").filter({ hasText: "中位回撤" });
  const coverage = page.getByRole("region", { name: "樣本覆蓋與累積進度" });
  const label = "回撤樣本 17/20 筆（85.0%）";
  for (const metric of [q3Metric, detail]) {
    await expect(metric.getByText("-4.0%", { exact: true })).toBeVisible();
    await expect(metric.getByText(label, { exact: true })).toBeVisible();
  }
  await expect(coverage.getByText(label, { exact: true })).toBeVisible();
  Object.assign(report.top_3, { risk_sample_count: 16, missing_risk_count: 4, missing_reasons: { missing_risk_metric: 4 } });
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(detail.getByText("中位回撤 資料不足（低於 85%）", { exact: true })).toBeVisible();
  for (const metric of [q3Metric, detail]) {
    await expect(metric).toContainText("資料不足（低於 85%）");
    await expect(metric).not.toContainText("-4.0%");
    await expect(metric).not.toContainText("回撤樣本");
  }
});

test("Technical comparison highlights exactly the focused column at desktop and mobile widths", async ({ page }) => {
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const table = page.getByRole("region", { name: "優先候選比較表" });
  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 812 });
    for (const [button, column] of [["優先觀察（前 3 檔）", "每日前 3 檔"], ["延伸範圍（前 5 檔）", "每日前 5 檔"], ["全部入池", "全部候選"]]) {
      await page.getByRole("button", { name: button, exact: true }).click();
      const badge = table.getByText("目前關注", { exact: true });
      await expect(badge).toHaveCount(1);
      const header = table.getByRole("columnheader").filter({ hasText: "目前關注" });
      await expect(header).toContainText(column);
      await expect(header).toHaveClass(/\bbg-accent-soft\b/);
      for (const row of await table.locator("tbody tr").all()) {
        const highlighted = row.locator('td[class~="bg-accent-soft/50"]');
        await expect(highlighted).toHaveCount(1);
        await expect(highlighted).toHaveAttribute("data-label", column);
        await expect(highlighted).toBeVisible();
      }
    }
  }
});

test("Empty examples mention waiting only with immature observations and a confirmed calendar", async ({ page }) => {
  const body = structuredClone(validationFixture);
  const groups = body.cohorts[0].windows["10"];
  groups.top_3.immature_observation_count = 0;
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  const message = page.getByRole("region", { name: "近期結案實例" }).locator("p");
  const empty = "此觀察天期與範圍目前沒有可顯示的結案實例。";
  await expect(message).toHaveText(empty);
  groups.top_3.immature_observation_count = 6;
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(message).toHaveText(empty + "另有 6 筆首次觀察尚未滿期，將於滿期並完成驗證後顯示。");
  body.calendar_through_date = null;
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(message).toHaveText(empty);
});

test("Next-open comparison follows scope and cost and explains dividends and support stops", async ({ page }) => {
  const body = partialValidation();
  const research = body.cohorts[0].research_pool_comparison!["5"];
  const report = research.cost_scenarios["0"];
  const total = { ...report.top_3, median_return_pct: 5.5, median_excess_return_pct: 4.5,
    missing_reasons: { missing_total_return_dividend_dates: 1 } };
  const stop = { ...report.top_3, median_return_pct: 1.5, median_excess_return_pct: .5,
    median_adverse_excursion_pct: -2, stop_triggered_count: 19, stop_triggered_rate: .5,
    missing_reasons: { missing_stop_simulation_bars: 2, stop_basis_mismatch: 1 } };
  research.total_return_scenarios = { "0": { ...report, top_3: total } };
  research.stop_loss_scenarios = { "0": { ...report, top_3: stop },
    "0.5": { ...report, top_5: { ...stop, median_return_pct: 1, median_excess_return_pct: 0 } } };
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await page.getByRole("button", { name: "5 日", exact: true }).click();
  await riskTab(page).click();
  const tabs = page.getByTestId("next-open-mode-tabs");
  const panel = page.getByTestId("research-pool-quality");
  const summary = page.getByTestId("next-open-comparison");
  await expect(tabs.getByRole("button", { name: "純價格持有到期" })).toHaveAttribute("aria-pressed", "true");
  await expect(panel).toContainText("不含股息");
  for (const text of ["3.5%", "5.5%", "1.5%", "觸及停損比例", "50.0%"]) await expect(summary).toContainText(text);
  await tabs.getByRole("button", { name: "含現金股息總報酬" }).click();
  await expect(panel).not.toContainText("不含股息");
  await expect(panel.getByRole("row").filter({ hasText: "目前關注" })).toContainText("5.5%");
  await audit(page).click();
  await expect(page.getByText("缺少可核對的持有期間除息日期或金額 1 筆", { exact: true })).toBeVisible();
  await audit(page).click();
  await tabs.getByRole("button", { name: "觸及防守停損對照" }).click();
  await expect(panel).not.toContainText("不含股息");
  await expect(panel).toContainText("停損退場模擬");
  await expect(panel.getByRole("row").filter({ hasText: "目前關注" })).toContainText("-2.0%");
  await audit(page).click();
  await expect(page.getByText(/缺少停損回放日線 2 筆/).first()).toBeVisible();
  await expect(page.getByText(/防守價尺度不一致 1 筆/).first()).toBeVisible();
  await page.getByRole("button", { name: "延伸範圍（前 5 檔）" }).click();
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("假設總成本").selectOption("0.5");
  await expect(summary).toContainText("1.0%");
  await expect(panel.getByRole("row").filter({ hasText: "目前關注" })).toContainText("1.0%");
  await page.setViewportSize({ width: 320, height: 850 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});
