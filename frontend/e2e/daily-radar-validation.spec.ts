import { expect, test } from "@playwright/test";
import { authenticate, installApiMocks, radarRun } from "./fixtures";
import type { DailyRadarObservationStats, DailyRadarValidationResponse } from "../src/lib/dailyRadarTypes";

const riskTab = (page: Parameters<typeof authenticate>[0]) => page.getByRole("tab", { name: "報酬與風險體檢" });
const diagnosticTab = (page: Parameters<typeof authenticate>[0]) => page.getByRole("tab", { name: "突破節奏診斷" });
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
        "10": { ...windowGroups, top_3: { ...stats, confirmation_rate: 0.7 } },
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
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("columnheader")).toHaveCount(5);
  await expect(panel.getByText("-12.0%", { exact: true })).toHaveCount(4);
  await expect(panel.getByText("-8.0%", { exact: true })).toHaveCount(4);
  await expect(panel.getByTestId("research-confidence")).toContainText("樣本不足");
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
  await expect(panel.getByTestId("research-confidence")).toContainText("區間包含 0，尚無明確優勢證據");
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
  await expect(page.getByText("相對基準報酬以訊號日價格計算，未扣交易成本。", { exact: false })).toBeVisible();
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
  await riskTab(page).click();
  const panel = page.getByRole("heading", { name: "候選池選股與排序品質 · 5 日" }).locator("..");
  await expect(panel).toContainText("非獨立交易樣本");
  await expect(panel).toContainText("非全市場召回率");
  await expect(panel.getByRole("row", { name: /可比較未入選/ })).toContainText("50.0%");
  await expect(panel.getByRole("row", { name: /可比較未入選/ })).toContainText("-0.5%");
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
  await expect(page.getByRole("heading", { name: "突破前觀察驗證" })).toBeVisible();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  await page.getByRole("button", { name: "10 日", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("70.0%");
  await page.getByRole("button", { name: "每日前 5 檔", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("50.0%");
  await expect(page.getByRole("columnheader", { name: "每日前 5 檔" })).toBeVisible();
  await page.getByRole("tab", { name: "觀察名單", exact: true }).click();
  await expect(page.getByRole("heading", { name: "候選觀察清單" })).toBeVisible();
  expect(requests).toEqual(["GET"]);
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
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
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
    await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  } finally {
    release();
  }
  await expect(page.getByText("更新失敗，以下保留上次成功讀取的驗證結果。", { exact: true })).toBeVisible();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
});

test("Validation renders at desktop and mobile widths without page overflow", async ({ page }) => {
  await setup(page);
  await page.getByRole("tab", { name: "驗證結果", exact: true }).click();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  for (const width of [1440, 1280, 375, 320]) {
    await page.setViewportSize({ width, height: 1000 });
    await expect(page.getByRole("heading", { name: "突破前觀察驗證" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: test.info().outputPath(`daily-radar-validation-${width}.png`), fullPage: true });
  }
});

test("Validation keeps strategy cohorts separate and supports keyboard tab navigation", async ({ page }) => {
  const old = structuredClone(validationFixture.cohorts[0]);
  old.id = "old";
  old.strategy.selection_version = "old-v1";
  old.windows["5"].top_3.confirmation_rate = 0.2;
  await setup(page, { ...validationFixture, cohorts: [...validationFixture.cohorts, old] });
  const observations = page.getByRole("tab", { name: "觀察名單", exact: true });
  await observations.focus();
  await observations.press("ArrowRight");
  await expect(page.getByRole("tab", { name: "驗證結果", exact: true })).toBeFocused();
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
  await page.getByText("進階口徑", { exact: true }).click();
  await page.getByLabel("策略批次").selectOption("old");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("20.0%");
  await page.getByLabel("策略批次").selectOption("current");
  await expect(page.getByTestId("confirmation-rate")).toHaveText("60.0%");
});

test("Validation shows initial loading and labels means from incomplete coverage", async ({ page }) => {
  const body = structuredClone(validationFixture);
  body.cohorts[0].windows["5"].top_3.coverage_complete = false;
  body.cohorts[0].windows["5"].top_3.confirmation_rate = null;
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
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  const row = panel.getByRole("row", { name: /全部入池/ });
  await expect(row.getByRole("rowheader")).toContainText("部分樣本 92.7%");
  await expect(row.getByRole("cell")).toHaveText([
    "38／44訊號日／股票數 38／38", "50.0%", "2.5%價格報酬 3.5%",
    "中位回撤 -4.0%最差 10% 平均 -8.0%期間最深跌幅 -12.0%",
  ]);
  const summary = panel.getByRole("region", { name: "樣本覆蓋與累積進度" });
  for (const label of ["92.7%", "部分樣本（≥85% 可參考）", "未滿期 2", "事件排除 1", "異常缺漏 3"]) {
    await expect(summary).toContainText(label);
  }
  await diagnosticTab(page).click();
  const confirmation = page.getByTestId("confirmation-rate");
  await expect(confirmation).toHaveText("50.0%");
  await expect(confirmation.locator("..")).toContainText("部分樣本");
  const invalidation = page.getByRole("tabpanel", { name: "突破節奏診斷" }).getByText("突破前失效率", { exact: true }).first().locator("..");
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
  await expect(page.getByRole("region", { name: "策略體檢結論" }).getByText("統計基準日（日曆確認至）2026-07-14，查詢日 2026-07-16")).toBeVisible();
});

test("Changing the lookback keeps the previous period and statistics until the new response arrives", async ({ page }) => {
  const next = structuredClone(validationFixture);
  next.lookback_days = 180;
  next.sample_start_date = "2026-01-18";
  next.cohorts[0].windows["5"].top_3.confirmation_rate = .7;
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
  await expect(confirmation).toHaveText("60.0%");
  await audit(page).click();
  const request = page.waitForRequest(url);
  await page.getByLabel("驗證樣本期間").selectOption("180");
  try {
    await request;
    await expect(page.getByText("樣本範圍（最近 90 日）", { exact: true })).toBeVisible();
    await expect(confirmation).toHaveText("60.0%");
    await expect(page.getByText("正在讀取驗證結果…")).toHaveCount(0);
  } finally {
    release();
  }
  await expect(page.getByText("樣本範圍（最近 180 日）", { exact: true })).toBeVisible();
  await expect(confirmation).toHaveText("70.0%");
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
  await riskTab(page).click();
  const panel = page.getByTestId("research-pool-quality");
  await expect(panel.getByRole("row", { name: /每日前 3 檔/ }).getByText("尚待滿期", { exact: true })).toHaveCount(6);
  await expect(panel.getByRole("row", { name: /每日前 5 檔/ })).toContainText("需至少 10 筆樣本");
  await expect(panel.getByRole("row", { name: /可比較未入選/ }).getByText("資料不足（低於 85%）", { exact: true })).toHaveCount(6);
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
  const verdict = page.getByRole("region", { name: "策略體檢結論" });
  await expect(verdict).toContainText("可判讀");
  await expect(verdict).toContainText("短波段（10 日）");
  await expect(verdict).toContainText("70.0%");
  await expect(verdict).toContainText("中波段（40 日）");
  await expect(verdict).toContainText("80.0%");
  await expect(verdict).toContainText("14.0 天");
  await expect(verdict).toContainText("+20.0 pp");
  const chart = page.getByRole("img", { name: /滿期結果分佈/ });
  await expect(chart).toHaveAccessibleName(/突破確認 60.0%.*滿期盤整未表態 25.0%.*突破前失效 15.0%/);
  await expect(page.getByText("4.0x", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "每日前 5 檔", exact: true }).click();
  await expect(verdict).toContainText("每日前 5 檔");
  await expect(verdict).toContainText("-15.0 pp");
  await expect(page.getByText("尚無失效樣本", { exact: true })).toBeVisible();
  await expect(page.locator("main")).not.toContainText(/Infinity|NaN/);
  await page.getByRole("button", { name: "每日前 3 檔", exact: true }).click();
  for (const day of [10, 20, 40, 60, 5]) {
    const button = page.getByRole("button", { name: day + " 日", exact: true });
    await button.click();
    await expect(button).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("heading", { name: "每日前 3 檔 · " + day + " 日觀察" })).toBeVisible();
    if (day === 60) {
      await expect(verdict).toContainText("樣本累積中");
      await expect(verdict).toContainText("正常等待滿期，非異常");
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
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("報酬與風險體檢");
  const details = audit(page).locator("..");
  await expect(details).toHaveJSProperty("open", false);
  await alert.getByRole("button", { name: "展開資料健康與稽核明細" }).click();
  await expect(details).toHaveJSProperty("open", true);
});

test("A data gap links to the collapsed audit and an unknown cutoff stays explicit", async ({ page }) => {
  const body = partialValidation();
  await setup(page, body);
  await page.getByRole("tab", { name: "驗證結果" }).click();
  const details = audit(page).locator("..");
  await expect(details).toHaveJSProperty("open", false);
  await expect(page.getByRole("region", { name: "策略體檢結論" })).toContainText("有資料缺口");
  await page.getByRole("alert").getByRole("button").click();
  await expect(details).toHaveJSProperty("open", true);
  await expect(audit(page)).toBeInViewport();
  await expect(details.getByText("異常缺漏", { exact: true }).locator("+ dd")).toHaveText("3");
  body.effective_as_of_date = null;
  await page.getByRole("button", { name: "10 日", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.getByRole("button", { name: "重新整理", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("日曆");
  await expect(page.getByRole("region", { name: "策略體檢結論" })).toContainText("統計基準日無法確認，查詢日 2026-07-16");
});
