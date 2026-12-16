import { expect, test, type Page } from "@playwright/test";
import { parseAnalyzeResponse } from "../src/lib/analysisSchemas";
import { buildRedTeamPromptCopyText } from "../src/lib/redTeamPrompt";
import {
  buildTechnicalIndicatorsCopyText, buildTechnicalIndicatorsNeutralPromptCopyText,
} from "../src/lib/technicalIndicators";
import {
  activeEtfDaily,
  authenticate,
  installApiMocks,
  quickAnalyzeResult,
  radarRun,
} from "./fixtures";

test("Active ETF tracking filters funds, shows consensus, and restores drawer focus", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/active-etf");
  await expect(page.getByText("4 / 5", { exact: true })).toBeVisible();
  await expect(page.getByText("有資料缺口", { exact: true })).toBeVisible();
  await expect(
    page.getByText("MoneyDJ 有資料就顯示；累積前後兩個資料日後，即可計算持股變化。", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "查看 2330.TW 台積電 持股變化" })).toHaveCount(2);
  await expect(page.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);

  await page
    .getByRole("button", { name: /00985A/ })
    .first()
    .click();
  await expect(page.getByText("本期來源 2026-08-28", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看 2330.TW 台積電 持股變化" })).toHaveCount(1);
  await expect(page.getByRole("table").getByText("2454.TW", { exact: true })).toBeVisible();
  await expect(page.getByText("2317.TW", { exact: true })).toHaveCount(0);

  const openDrawerButton = page.getByRole("button", { name: "查看 2454.TW 聯發科 持股變化" });
  await openDrawerButton.click();
  const drawer = page.getByRole("dialog", { name: "2454.TW 聯發科" });
  await expect(drawer).toContainText("可能受基金規模變動影響");
  await expect(drawer.getByText("比較與資料來源", { exact: true })).toBeVisible();
  const currentEvidence = drawer.getByRole("region", { name: "本期證據 2026-08-28" });
  const previousEvidence = drawer.getByRole("region", { name: "前期證據 2026-08-27" });
  await expect(currentEvidence).toContainText("MoneyDJ");
  await expect(previousEvidence).toContainText("MoneyDJ");
  await expect(currentEvidence.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);
  await expect(previousEvidence.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "關閉持股變化明細" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(openDrawerButton).toBeFocused();

  await page.getByRole("button", { name: /00982A/ }).click();
  await expect(
    page.getByText("已取得 2026-08-28 MoneyDJ 持股，可比較 2026-08-27 → 2026-08-28", { exact: true }),
  ).toBeVisible();
  const openSingleSourceDrawerButton = page.getByRole("button", { name: "查看 2881.TW 富邦金 持股變化" });
  await expect(openSingleSourceDrawerButton).toBeVisible();
  await openSingleSourceDrawerButton.click();
  const singleSourceDrawer = page.getByRole("dialog", { name: "2881.TW 富邦金" });
  await expect(singleSourceDrawer.getByText("比較與資料來源", { exact: true })).toBeVisible();
  await expect(singleSourceDrawer.getByRole("region", { name: "本期證據 2026-08-28" })).toContainText("MoneyDJ");
  await expect(singleSourceDrawer.getByRole("region", { name: "前期證據 2026-08-27" })).toContainText("MoneyDJ");
  await expect(singleSourceDrawer.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: /00983A/ }).click();
  await expect(page.getByText("已取得 2026-08-28 MoneyDJ 持股，尚無前期資料可比較", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "個股共識" }).click();
  await expect(page.getByText("共同增加", { exact: true })).toBeVisible();
  await expect(page.getByText("2 檔共識", { exact: true })).toBeVisible();
  await expect(page.getByText("單一基金增加", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("1 檔基金", { exact: true }).first()).toBeVisible();

  await page.getByRole("button", { name: "增加 3" }).click();
  await expect(page.getByRole("button", { name: "增加 3" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("2330.TW", { exact: true })).toBeVisible();
  await expect(page.getByText("2317.TW", { exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "減少 1" }).click();
  await expect(page.getByRole("button", { name: "減少 1" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByText("2317.TW", { exact: true })).toBeVisible();
  await expect(page.getByText("2330.TW", { exact: true })).toHaveCount(0);
});

test("Active ETF consensus search persists across dates and combines with direction", async ({ page }, testInfo) => {
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });
  await page.route("**/active-etf-holdings/daily?*", async (route) => {
    const date = new URL(route.request().url()).searchParams.get("data_date");
    await route.fulfill({
      json: {
        ...activeEtfDaily,
        data_date: date,
        consensus: date === "2026-08-27" ? [] : activeEtfDaily.consensus,
      },
    });
  });
  await page.goto("/active-etf");
  await page.getByRole("button", { name: "個股共識" }).click();
  const search = page.getByRole("searchbox", { name: "搜尋個股" });
  await search.fill(" 2330.tw ");
  await expect(page.getByRole("button", { name: "全部 1", exact: true })).toBeVisible();
  await expect(page.getByText("2330.TW", { exact: true })).toBeVisible();
  await expect(page.getByText("2317.TW", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "減少 0", exact: true }).click();
  await expect(page.getByRole("heading", { name: "找不到符合篩選條件的個股" })).toBeVisible();
  await page.getByRole("button", { name: "全部 1", exact: true }).click();
  await page.getByRole("combobox", { name: "選擇 ETF 持股資料日" }).selectOption("2026-08-27");
  await expect(search).toHaveValue(" 2330.tw ");
  await expect(page.getByRole("button", { name: "全部 0", exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "選擇 ETF 持股資料日" }).selectOption("2026-08-28");
  await expect(search).toHaveValue(" 2330.tw ");
  await expect(page.getByText("2330.TW", { exact: true })).toBeVisible();
  await search.fill("聯發科");
  await expect(page.getByText("2454.TW", { exact: true })).toBeVisible();
  await search.fill("");
  await expect(
    page.getByRole("button", { name: `全部 ${activeEtfDaily.consensus.length}`, exact: true }),
  ).toBeVisible();
  await page.setViewportSize({ width: 375, height: 812 });
  await expect(search).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("active-etf-search-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.screenshot({ path: testInfo.outputPath("active-etf-search-desktop.png"), fullPage: true });
});

test("Active ETF tracking distinguishes unchanged holdings from an unavailable source date", async ({ page }) => {
  const unchangedFund = activeEtfDaily.funds.find((fund) => fund.fund_code === "00982A");
  if (!unchangedFund) throw new Error("00982A fixture is required");
  const unchangedDaily = {
    ...activeEtfDaily,
    expected_funds: 1,
    covered_funds: 1,
    summary: {
      changed_funds: 0,
      changed_stocks: 0,
      changed_rows: 0,
      additions: 0,
      increases: 0,
      decreases: 0,
      removals: 0,
    },
    funds: [{ ...unchangedFund, change_count: 0 }],
    changes: [],
    consensus: [],
  };

  await page.setViewportSize({ width: 1280, height: 900 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily: unchangedDaily });

  await page.goto("/active-etf");
  await page.getByRole("button", { name: /00982A/ }).click();
  await expect(page.getByText("已更新・無持股變化", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("00982A 已更新，沒有持股變化", { exact: true })).toBeVisible();
  await expect(page.getByText("沒有差異也可能代表基金持股尚未更新", { exact: false })).toHaveCount(0);

  await installApiMocks(page, { activeEtfDaily });
  await page.reload();
  await page.getByRole("button", { name: /00982A/ }).click();
  await page.getByRole("button", { name: "新增持股 0" }).click();
  await expect(page.getByRole("heading", { name: "目前篩選條件沒有持股變化" })).toBeVisible();
  await expect(page.getByText("這不是零變化紀錄。", { exact: false })).toHaveCount(0);
  await page.getByRole("button", { name: /00409A/ }).click();
  await expect(page.getByText("來源尚未提供", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("heading", { name: "MoneyDJ 尚未提供 2026-08-28 持股" })).toBeVisible();
  await expect(page.getByText("00409A 最新資料日 2026-08-27；這不是零變化紀錄。", { exact: true })).toBeVisible();
});

test("Active ETF consensus opens contributing fund details and restores focus", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/active-etf");
  await page.getByRole("button", { name: "個股共識" }).click();

  const openDrawerButton = page.getByRole("button", { name: "查看 2330.TW 台積電 的 2 檔 ETF 變化" });
  await openDrawerButton.click();

  const drawer = page.getByRole("dialog", { name: "2330.TW 台積電" });
  await expect(drawer.getByText("00985A", { exact: true })).toBeVisible();
  await expect(drawer.getByText("00980A", { exact: true })).toBeVisible();
  await expect(drawer.getByText("新增持股", { exact: true })).toHaveCount(2);
  await expect(drawer.getByText("+800,000", { exact: true })).toBeVisible();
  await expect(drawer.getByText("+320,000", { exact: true })).toBeVisible();
  await expect(drawer.getByText("雙來源確認", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "關閉個股 ETF 變化明細" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(openDrawerButton).toBeFocused();
});

test("Active ETF consensus preserves each fund comparison period", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      funds: activeEtfDaily.funds.map((fund) =>
        fund.fund_code === "00980A" ? { ...fund, previous_date: "2026-08-26" } : fund,
      ),
      changes: activeEtfDaily.changes.map((change) =>
        change.fund_code === "00980A" && change.symbol === "2330.TW"
          ? { ...change, previous_date: "2026-08-26" }
          : change,
      ),
    },
  });

  await page.goto("/active-etf");
  await page.getByRole("button", { name: "個股共識" }).click();
  await page.getByRole("button", { name: "查看 2330.TW 台積電 的 2 檔 ETF 變化" }).click();

  const drawer = page.getByRole("dialog", { name: "2330.TW 台積電" });
  await expect(drawer.getByText("比較區間依基金而異 · 2 檔基金", { exact: true })).toBeVisible();
  await expect(drawer.getByText("2026-08-27 → 2026-08-28", { exact: true })).toBeVisible();
  await expect(drawer.getByText("2026-08-26 → 2026-08-28", { exact: true })).toBeVisible();
});

test("Active ETF tracking resets the selected fund when search is cleared", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/active-etf");
  await page
    .getByRole("button", { name: /00985A/ })
    .first()
    .click();

  const search = page.getByRole("searchbox", { name: "搜尋標的或基金" });
  await search.fill("2454");
  await expect(page.getByText("已顯示 1 / 1 筆", { exact: true })).toBeVisible();

  await search.fill("");
  await expect(page.getByText("已顯示 5 / 5 筆", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "全部基金 5" })).toHaveAttribute("aria-pressed", "true");
});

test("Active ETF tracking can clear the selected fund from its summary", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 700 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/active-etf");
  await page
    .getByRole("button", { name: /00985A/ })
    .first()
    .click();
  await expect(page.getByText("本期來源 2026-08-28", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "查看全部基金" }).click();

  await expect(page.getByRole("button", { name: "全部基金 5" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "查看全部基金" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "查看 2330.TW 台積電 持股變化" })).toHaveCount(2);
});

test("Active ETF tracking can clear an unavailable date from the error state", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily: {} });

  await page.goto("/active-etf?date=2026-08-28");
  await expect(page.getByRole("heading", { name: "持股變化暫時無法載入", level: 2 })).toBeVisible();
  await page.getByRole("button", { name: "查看最新資料" }).click();

  await expect(page).toHaveURL(/\/active-etf$/);
});

test("Active ETF tracking keeps MoneyDJ status readable on mobile", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/active-etf");
  await expect(page.getByText("4 / 5", { exact: true })).toBeVisible();
  await expect(
    page.getByText("MoneyDJ 有資料就顯示；累積前後兩個資料日後，即可計算持股變化。", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText("雙來源確認", { exact: true })).toHaveCount(0);

  await page.getByRole("combobox", { name: "基金" }).selectOption("00985A");
  await expect(page.getByRole("button", { name: "查看全部基金" })).toBeVisible();
  expect(await page.locator("body").evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);

  await page.getByRole("button", { name: "查看 2454.TW 聯發科 持股變化" }).click();
  const mobileDrawer = page.getByRole("dialog", { name: "2454.TW 聯發科" });
  await expect(mobileDrawer.getByRole("region", { name: "本期證據 2026-08-28" })).toBeAttached();
  await expect(mobileDrawer.getByRole("region", { name: "前期證據 2026-08-27" })).toBeAttached();
  expect(await mobileDrawer.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.keyboard.press("Escape");

  await page.getByRole("combobox", { name: "基金" }).selectOption("00409A");
  await expect(page.getByRole("heading", { name: "MoneyDJ 尚未提供 2026-08-28 持股" })).toBeVisible();
  expect(await page.locator("body").evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);

  await page.getByRole("button", { name: "個股共識" }).click();
  await expect(page.getByText("2 檔共識", { exact: true })).toBeVisible();
  await expect(page.getByText("1 檔基金", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: "增加 3" }).click();
  await expect(page.getByText("2317.TW", { exact: true })).toHaveCount(0);
  expect(await page.locator("body").evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);

  const openConsensusDrawerButton = page.getByRole("button", { name: "查看 2330.TW 台積電 的 2 檔 ETF 變化" });
  await openConsensusDrawerButton.click();
  const consensusDrawer = page.getByRole("dialog", { name: "2330.TW 台積電" });
  await expect(consensusDrawer.getByText("00985A", { exact: true })).toBeVisible();
  await expect(consensusDrawer.getByText("00980A", { exact: true })).toBeVisible();
  expect(await consensusDrawer.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.setViewportSize({ width: 320, height: 700 });
  expect(await consensusDrawer.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(openConsensusDrawerButton).toBeFocused();
});

test("Active ETF consensus labels multi-fund direction conflicts without overstating consensus", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      consensus: activeEtfDaily.consensus.map((item, index) =>
        index === 0
          ? {
              ...item,
              direction: "mixed",
              added_count: 1,
              decreased_count: 1,
            }
          : item,
      ),
    },
  });

  await page.goto("/active-etf");
  await page.getByRole("button", { name: "個股共識" }).click();
  await expect(page.getByText("2 檔方向分歧", { exact: true })).toBeVisible();
  await expect(page.getByText("2 檔共識", { exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "增加 2" }).click();
  await expect(page.getByText("2330.TW", { exact: true })).toHaveCount(0);
  await expect(page.getByText("2454.TW", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "減少 1" }).click();
  await expect(page.getByText("2317.TW", { exact: true })).toBeVisible();
  await expect(page.getByText("2330.TW", { exact: true })).toHaveCount(0);
});

test("Active ETF tracking normalizes the previous verified-only API contract", async ({ page }) => {
  const legacyChanges = activeEtfDaily.changes
    .slice(0, 4)
    .map((change) =>
      Object.fromEntries(
        Object.entries(change).filter(([key]) => !["verification_status", "source_count"].includes(key)),
      ),
    );
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      covered_funds: 2,
      summary: {
        ...activeEtfDaily.summary,
        changed_funds: 2,
        changed_stocks: 3,
        changed_rows: 4,
        increases: 1,
      },
      funds: activeEtfDaily.funds.map((fund) => {
        const legacyFund = Object.fromEntries(Object.entries(fund).filter(([key]) => key !== "evidence_periods"));
        return fund.fund_code === "00982A"
          ? { ...legacyFund, status: "single_source", previous_date: null, change_count: 0, common_scale_ratio: null }
          : legacyFund;
      }),
      changes: legacyChanges,
      consensus: activeEtfDaily.consensus.slice(0, 1),
    },
  });

  await page.goto("/active-etf");
  await expect(page.getByText("雙來源確認", { exact: true })).toHaveCount(0);
  await expect(page.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "查看 2454.TW 聯發科 持股變化" }).click();
  const drawer = page.getByRole("dialog", { name: "2454.TW 聯發科" });
  await expect(
    drawer.getByText("此 API 版本未提供前後期來源明細，無法顯示各期的原始資料連結。", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(drawer.getByText("MoneyDJ", { exact: true })).toHaveCount(1);
  await expect(drawer.getByText("發行投信官方資料", { exact: true })).toHaveCount(0);
});

test("Active ETF tracking reveals large change sets in bounded batches", async ({ page }) => {
  const baseChange = activeEtfDaily.changes[0];
  const changes = Array.from({ length: 101 }, (_, index) => ({
    ...baseChange,
    symbol: `${String(index + 1).padStart(4, "0")}.TW`,
    name: `批次標的 ${index + 1}`,
  }));
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      summary: {
        ...activeEtfDaily.summary,
        changed_funds: 1,
        changed_rows: changes.length,
        changed_stocks: changes.length,
      },
      funds: activeEtfDaily.funds.map((fund, index) =>
        index === 0 ? { ...fund, change_count: changes.length } : { ...fund, change_count: 0 },
      ),
      changes,
    },
  });

  await page.goto("/active-etf");
  await expect(page.getByText("已顯示 100 / 101 筆", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "顯示更多" }).click();
  await expect(page.getByText("已顯示 101 / 101 筆", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "顯示更多" })).toHaveCount(0);
});

test("Active ETF tracking rejects malformed decimal fields at the API boundary", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      changes: [{ ...activeEtfDaily.changes[0], current_weight_pct: "" }],
    },
  });

  await page.goto("/active-etf");
  await expect(page.getByRole("heading", { name: "持股變化暫時無法載入", level: 2 })).toBeVisible();
  await expect(page.getByText("新增持股", { exact: true })).toHaveCount(0);
});

test("Active ETF tracking rejects changes attributed to a conflicted fund", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      changes: [{ ...activeEtfDaily.changes[0], fund_code: "00983A", fund_name: "測試來源衝突基金" }],
    },
  });

  await page.goto("/active-etf");
  await expect(page.getByRole("heading", { name: "持股變化暫時無法載入", level: 2 })).toBeVisible();
  await expect(page.getByText("新增持股", { exact: true })).toHaveCount(0);
});

test("Active ETF tracking rejects evidence attached to the wrong comparison date", async ({ page }) => {
  const currentFund = activeEtfDaily.funds[0];
  const previousEvidence = currentFund.evidence_periods[1];
  await authenticate(page);
  await installApiMocks(page, {
    activeEtfDaily: {
      ...activeEtfDaily,
      funds: activeEtfDaily.funds.map((fund, index) =>
        index === 0
          ? {
              ...fund,
              evidence_periods: [
                currentFund.evidence_periods[0],
                {
                  ...previousEvidence,
                  sources: previousEvidence.sources.map((source) => ({ ...source, data_date: "2026-08-28" })),
                },
              ],
            }
          : fund,
      ),
    },
  });

  await page.goto("/active-etf");
  await expect(page.getByRole("heading", { name: "持股變化暫時無法載入", level: 2 })).toBeVisible();
  await expect(page.getByText("新增持股", { exact: true })).toHaveCount(0);
});

test("Packet boundary preserves missing columns, explicit zero and unknown units", () => {
  const result = parseAnalyzeResponse({
    ...quickAnalyzeResult, symbol_name: null,
    snapshot: { symbol: "3661.TW", current_price: 3100, previous_close: 3000, price_limit_status: "normal", daily_bar_date: "2026-05-04" },
    technical_indicators: { ma5: 3100, recent_ohlcv: [{ date: null, close: 3100, change_pct: 0 }] },
    institutional_flow: { foreign_net_1d: 0, margin_delta: 30, unexpected: "internal sentinel" },
    market_context: { relative_strength_missing_reason: "insufficient_aligned_dates" },
    phase1_observation: null, action_plan: { action: "internal sentinel" },
  });
  const packet = buildTechnicalIndicatorsCopyText(result, result.snapshot);
  expect(packet).toMatch(/^# 3661\.TW｜客觀市場資料包/);
  expect(packet.split("\n")[1]).toMatch(/缺口：.*行情交易日/);
  expect(packet).not.toContain("行情日 2026-05-04");
  expect(packet).toContain("原始快照日漲跌 +3.33%");
  expect(packet).toContain("外資 0 / —");
  expect(packet).toContain("（單位未提供）");
  expect(packet).toContain("融資餘額變化：30（—");
  expect(packet).toContain("未提供（對齊交易日不足）");
  expect(packet).toContain("| — | — | — | — | 3100.00 | 0.00% | — |");
  expect(packet).not.toMatch(/漲停|跌停|internal sentinel|NaN|undefined|30 張/);
  const prompt = buildTechnicalIndicatorsNeutralPromptCopyText(result, result.snapshot);
  expect(prompt.endsWith("\n\n" + packet)).toBe(true);
  expect(prompt).not.toMatch(/(?:RSI|BIAS|R:R)\d*\s*[<>≤≥]|否決|買進|賣出|必買|推薦/);
});

test("Packet boundary preserves the exact objective text under the red-team questions", () => {
  const result = parseAnalyzeResponse(quickAnalyzeResult);
  const legacy = parseAnalyzeResponse({
    ...quickAnalyzeResult, position_risk_plan: undefined,
    technical_indicators: { ...quickAnalyzeResult.technical_indicators, chart_bars: undefined },
  });
  const packet = buildTechnicalIndicatorsCopyText(legacy, legacy.snapshot);
  expect(packet.split("\n").length).toBeLessThanOrEqual(38);
  expect(buildTechnicalIndicatorsCopyText(result, result.snapshot)).toBe(packet);
  const prompt = buildRedTeamPromptCopyText(result, result.snapshot);
  expect(prompt.split("\n\n")).toEqual([expect.stringContaining("反方挑刺"), ...packet.split("\n\n")]);
  expect(prompt).not.toMatch(/atr_2x|上限 16.5%|3208\.5/);
});

test("Packet boundary accepts legacy responses and rejects malformed new numeric columns", () => {
  const legacy = { ...quickAnalyzeResult, position_risk_plan: undefined, technical_indicators: null, institutional_flow: undefined, market_context: null };
  const result = parseAnalyzeResponse(legacy);
  const packet = buildTechnicalIndicatorsCopyText(result, result.snapshot);
  expect(packet).toContain("技術指標：資料不足");
  expect(packet).not.toMatch(/RSI14|BIAS20/);
  for (const invalid of [
    { technical_indicators: { return_5d_pct: "5" } },
    { technical_indicators: { recent_ohlcv: [{ volume_ratio_20: false }] } },
    { technical_indicators: { chart_bars: [{ close: "3100" }] } },
    { position_risk_plan: { max_position_pct: "16.5" } },
    { action_plan: { position_risk_plan: { stop_loss_price: false } } },
    { action_plan: { chase_limit_price: Infinity } },
    { red_flags: [{ code: "invalid", severity: "veto", title: "資料不足", detail: 42 }] },
    { market_context: { above_ma20: 1 } }, { institutional_flow: { foreign_net_5d: "0" } },
  ]) expect(() => parseAnalyzeResponse({ ...legacy, ...invalid })).toThrow();
});

const localSignals = {
  as_of_date: "2026-07-16",
  fundamental: {
    revenue_ym: "2026-06", revenue_status: "available", revenue_yoy_pct: 18.25,
    revenue_mom_pct: 2.5, revenue_accelerating: true, operating_margin_pct: -1.2,
    non_operating_earnings_reliance: true, pe_current: 22, pe_band: "fair", ttm_eps: 12,
  },
  active_etf: { freshness: "fresh", direction: "increase", active_buy_fund_count: 3, active_sell_fund_count: 0 },
  chip: {
    major_holders_freshness: "fresh", thousand_lot_delta_pct_pts: 0.23, large_holder_400_delta_pct_pts: 0,
    retail_delta_pct_pts: -0.25, lending_pressure: "elevated",
  },
  peer_strength: {
    industry_name: "半導體業", industry_return_percentile: 82, industry_rank_percentile: 60,
    industry_excess_return_20d: 0.023, market_excess_return_20d: -0.008, market_return_percentile: 44,
  },
  avwap: { freshness: "missing", missing_reason: "raw_internal_reason" },
};

test("Packet boundary includes local evidence even without technical history and hides stale or unknown codes", () => {
  const local_signals = {
    ...localSignals,
    avwap: { freshness: "fresh", anchors: {
      high_volume_60d: { available: true, avwap: 3089, distance_to_avwap_pct: 1.25 },
      breakout_20d: { available: false, avwap: 7777 },
    } },
    chip: { major_holders_freshness: "stale", thousand_lot_delta_pct_pts: 99, lending_pressure: "raw_unknown" },
    active_etf: { freshness: "missing", active_buy_fund_count: 0, active_sell_fund_count: 0 },
    fundamental: { pe_band: "raw_unknown", operating_profit_applicability: "not_applicable" },
  };
  const result = parseAnalyzeResponse({ ...quickAnalyzeResult, local_signals, technical_indicators: null });
  const packet = buildTechnicalIndicatorsCopyText(result, result.snapshot);
  expect(packet).toContain("60日大量 3089.00");
  expect(packet).toContain("+1.25%");
  expect(packet).toContain("不適用");
  expect(packet).not.toMatch(/7777|99\.00 百分點|增持 0 家|raw_unknown|not_applicable/);
  const absent = parseAnalyzeResponse({ ...quickAnalyzeResult, local_signals: null });
  expect(buildTechnicalIndicatorsCopyText(absent, absent.snapshot)).not.toContain("多維本地研究證據");
});

test("Analyze shares local evidence and missing snapshots with the objective packet", async ({ page, context }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: { ...quickAnalyzeResult, local_signals: localSignals } });
  await page.goto("/analyze");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();
  const evidence = page.getByRole("region", { name: "多維本地研究證據" });
  await expect(evidence).toBeVisible();
  await page.getByRole("button", { name: "複製客觀資料包" }).click();
  await expect(page.getByRole("status").filter({ hasText: "已複製客觀資料包" })).toBeVisible();
  const packet = await page.evaluate(() => navigator.clipboard.readText());
  for (const text of [await evidence.innerText(), packet]) {
    for (const fact of [
      "2026-06", "年增 +18.25%", "月增 +2.50%", "年增加速", "業外依賴", "合理區間",
      "增持 3 家", "減持 0 家", "+0.23 百分點", "借券壓力偏高", "半導體業",
      "82.0 百分位", "+2.30%", "-0.80%", "尚無快照",
    ]) expect(text).toContain(fact);
    expect(text).not.toMatch(/raw_internal_reason|missing|elevated|increase|fair/);
  }
  expect(await evidence.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
});

async function expectAuditRow(page: Page, label: string, value: string) {
  const detail = page.locator("details[open]").filter({ has: page.getByText("進階技術明細與資料核對", { exact: true }) });
  const row = detail.getByText(label, { exact: true }).locator("..");
  await expect(row).toBeVisible();
  await expect(row).toContainText(value);
}

test("Analyze deterministic research supports copy without retired feature requests", async ({
  page,
  context,
}) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: quickAnalyzeResult });

  await page.goto("/analyze");
  const symbolInput = page.getByRole("textbox", { name: "股票代碼" });
  await symbolInput.fill("3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();

  await expect(page.getByText("世芯-KY 3661.TW", { exact: true }).first()).toBeVisible();
  const risk = page.getByRole("region", { name: "部位與風控" });
  for (const text of ["觀察買區", "3010", "3080", "跳空勿追上限（+3.5%）", "3208.5",
    "硬性停損防守價", "2914", "-6%", "1% 風險預算部位上限", "上限 16.5%"]) {
    await expect(risk).toContainText(text);
  }
  const chart = page.getByTestId("stock-structure-chart");
  await expect(chart.locator("canvas").first()).toBeVisible();
  for (const text of ["日 K", "成交量", "MA20", "MA60", "AVWAP", "3090", "2940", "3010", "3080", "2914", "3208.5"]) {
    await expect(chart).toContainText(text);
  }
  await expect(chart).not.toContainText("3500");
  const panel = page.getByRole("article").filter({ has: page.getByRole("heading", { name: "技術指標摘要" }) });
  await expect(panel.getByText("漲停", { exact: true }).first()).toBeVisible();
  await expect(panel.getByRole("region", { name: "關鍵價位座標條" })).toContainText("前20日支撐");
  const map = panel.getByRole("region", { name: "關鍵價位座標條" });
  await expect(map).toContainText("AVWAP（20日突破）");
  await expect(map).toContainText("3090.00");
  for (const title of ["價位結構與短／中波段位階", "動能與波動", "量能與近 10 日價量", "台股籌碼與大盤環境", "基本面估值與資料邊界"]) {
    await expect(panel.getByRole("heading", { name: title })).toBeVisible();
  }
  const bars = panel.getByRole("table", { name: "近 10 交易日價量序列" });
  await expect(bars.getByRole("row")).toHaveCount(11);
  await expect(bars.getByRole("row").nth(1).getByRole("cell").nth(1)).toHaveText("—");
  const disclosure = panel.locator("details").filter({ has: page.getByText("進階技術明細與資料核對", { exact: true }) });
  await expect(disclosure).toHaveJSProperty("open", false);
  await expect(panel.getByText("MACD 柱體單日增減", { exact: true })).toBeHidden();
  const copy = panel.getByRole("button", { name: "複製客觀資料包" });
  await copy.click();
  await expect(panel.getByRole("status")).toHaveText("已複製客觀資料包");
  const packet = await page.evaluate(() => navigator.clipboard.readText());
  expect(packet.split("\n").length).toBeLessThanOrEqual(38);
  expect(packet).toMatch(/^# 3661\.TW 世芯-KY｜客觀市場資料包\n- 資料狀態：收盤快照（指標日K截至 2026-07-16，已收盤確認）/);
  for (const fact of [
    "TWSE MIS（3120）（漲停）", "個股近 20 日相對大盤：+4.20%", "TAIEX 23120.00",
    "現價：3120（TWSE MIS 即時）（漲停）", "行情開／高／低 3075 / 3155 / 3050",
    "20／60 日均成交量 2,100 / 1,800", "5日斜率 +1.234%", "區間漲跌：5日 +3.10%",
    "BIAS20 +2.99%", "RSI14：61.00", "3日變化 多方動能收斂", "2026-07-03 | — |",
    "| 日期 | 開 | 高 | 低 | 收 | 漲跌% | 量/20均 |", "| 2026-07-16 |", "0.00% | 1.13x",
    "外資 120 / 450（連買 3 日）", "近1日 / 近5日（張）", "投信 0 / 30", "自營 -15 / —",
    "融資餘額變化：-15 張（-1.20%", "PE 64.58（歷史分位 71.00%）", "殖利率 1.52%",
    "千張大戶：持股 71.80%｜週變動 +0.32 pp（資料日 2026-07-10）", "60日大量 —",
    "資料邊界：本資料包不含新聞、財報／法說日程、除權息與處置股公告。",
  ]) expect(packet).toContain(fact);
  expect(packet).not.toMatch(/波動狀態|訊號衝突|3日斜率|技術分|訊號分數|technical_profile|confidence_score|action_plan|推薦|否決|買進|賣出|勿跨摘要相減/);

  await panel.getByRole("button", { name: "複製數據＋中立提問框" }).click();
  await expect(panel.getByRole("status")).toHaveText("已複製數據＋中立提問框");
  const prompt = await page.evaluate(() => navigator.clipboard.readText());
  expect(prompt).toBe([
    "請僅依據以下客觀資料分析，不可捏造未提供的事件或數據。",
    "請區分「短波段（5–10 日）」與「中波段（20–60 日）」視角，分別整理：",
    "(1) 正面結構證據", "(2) 主要風險與反面理由", "(3) 關鍵攻防價位與觀察條件",
    "(4) 需自行確認的外部事件風險", "", packet,
  ].join("\n"));

  await panel.getByRole("button", { name: "複製資料包＋反方挑刺 Prompt" }).click();
  await expect(panel.getByRole("status")).toHaveText("已複製資料包＋反方挑刺 Prompt");
  const redTeam = await page.evaluate(() => navigator.clipboard.readText());
  expect(redTeam.endsWith("\n\n" + packet)).toBe(true);
  const instructions = redTeam.slice(0, -packet.length);
  for (const phrase of ["反方", "嚴禁捏造", "5–10 日", "20–60 日", "3 個", "AVWAP", "跳空", "法說", "退場觀望"]) {
    expect(instructions).toContain(phrase);
  }

  for (const width of [320, 375, 1024, 1280]) {
    await page.setViewportSize({ width, height: 812 });
    await expect.poll(() => chart.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    for (const opened of [false, true]) {
      if (await disclosure.evaluate(node => (node as HTMLDetailsElement).open) !== opened) {
        await disclosure.locator("summary").click();
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth), `width ${width}, expanded ${opened}`).toBeLessThanOrEqual(width);
    }
  }
  await expectAuditRow(page, "行情開／高／低", "3075 / 3155 / 3050");
  await expectAuditRow(page, "20／60 日均成交量", "2,100 / 1,800");
  await expectAuditRow(page, "MA20 5日斜率", "+1.234%");
  await expectAuditRow(page, "MACD 動能變化（3日）", "-0.0456%");
  await expectAuditRow(page, "MACD 柱體單日增減", "+0.167");
  await expectAuditRow(page, "MACD 三日分類資料日", "2026-07-15");
  await expectAuditRow(page, "OBV 起算日（首筆歸零）", "2025-07-17");
  await expectAuditRow(page, "OBV 單日增減（同序列）", "+13,535,774");
  await expectAuditRow(page, "OBV 比較說明", "勿跨摘要相減");
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { configurable: true,
    value: { writeText: async () => { throw new Error("clipboard unavailable"); } },
  }));
  for (const [button, status] of [
    ["複製客觀資料包", "客觀資料包複製失敗"], ["複製數據＋中立提問框", "數據＋中立提問框複製失敗"],
    ["複製資料包＋反方挑刺 Prompt", "資料包＋反方挑刺 Prompt複製失敗"],
  ]) {
    await panel.getByRole("button", { name: button }).click();
    await expect(panel.getByRole("status")).toHaveText(status);
  }
  await expect(page.getByRole("button", { name: /加入持股|加入關注/ })).toHaveCount(0);

});

test("Analyze keeps precise legend items and omits overlapping axis prices and canvas titles", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: {
    ...quickAnalyzeResult,
    position_risk_plan: { ...quickAnalyzeResult.position_risk_plan, chase_limit_price: 3080.004 },
  } });
  // Observe real canvas labels, including a distant stop and two prices near the latest close.
  await page.addInitScript(() => {
    const titles = new Set<string>();
    Object.assign(window, { priceLineTitles: titles });
    const fillText = CanvasRenderingContext2D.prototype.fillText;
    CanvasRenderingContext2D.prototype.fillText = function (text, ...args) {
      const sticker = this.fillStyle === "#000000" || this.fillStyle === "#ffffff";
      if (/觀察買區|跳空勿追|硬性停損|AVWAP/.test(text) || (sticker && /^(2914|3080|3090|3100)\.00$/.test(text))) titles.add(text);
      fillText.call(this, text, ...args);
    };
  });
  await page.goto("/analyze");
  await page.getByRole("button", { name: "開始分析" }).click();
  const legend = page.getByTestId("stock-structure-chart").getByRole("listitem");
  await expect(legend.filter({ hasText: /觀察買區上緣|跳空勿追上限/ })).toHaveCount(2);
  await expect(legend.filter({ hasText: "觀察買區上緣" })).toContainText("3080");
  await expect(legend.filter({ hasText: "跳空勿追上限" })).toContainText("3080.004");
  await expect.poll(() => page.evaluate(() =>
    [...(window as typeof window & { priceLineTitles: Set<string> }).priceLineTitles].sort()
  )).toEqual(["2914.00", "3100.00"]);
  await expect(legend.filter({ hasText: "20 日突破 AVWAP" }).locator("svg")).toBeVisible();
  await expect(legend.filter({ hasText: "硬性停損" }).locator("svg")).toBeVisible();
});

test("Analyze veto overrides a positive position and keeps only readable warnings and sparse price levels", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: {
    ...quickAnalyzeResult,
    red_flags: [{ code: "non_operating_earnings_reliance", severity: "veto",
      title: "獲利依賴業外", detail: "稅後有盈餘，但本業營業利益未轉正" }],
    technical_indicators: { chart_bars: [{ date: "2026-07-16", close: 3100 }] },
    phase1_observation: { ...quickAnalyzeResult.phase1_observation, freshness: "stale" },
  } });
  await page.goto("/analyze");
  await page.getByRole("button", { name: "開始分析" }).click();
  await expect(page.getByText("排雷紅燈（一票否決・觀望 0%）")).toBeVisible();
  await expect(page.getByText("獲利依賴業外")).toBeVisible();
  await expect(page.getByText("稅後有盈餘，但本業營業利益未轉正")).toBeVisible();
  const risk = page.getByRole("region", { name: "部位與風控" });
  await expect(risk).toContainText("觀望 0%");
  await expect(page.locator("body")).not.toContainText(/non_operating_earnings_reliance|上限 16.5%|atr_2x/);
  const chart = page.getByTestId("stock-structure-chart");
  await expect(chart).toContainText("日線序列不足，以下為關鍵價位參考");
  await expect(chart).toContainText("2914");
  await expect(chart).not.toContainText("3090");
  await expect(chart.locator("canvas")).toHaveCount(0);
});

test("Analyze shows only observed prices when every chart bar lacks an open", async ({ page }) => {
  await authenticate(page);
  const indicators = quickAnalyzeResult.technical_indicators;
  await installApiMocks(page, { analyzeResult: {
    ...quickAnalyzeResult,
    technical_indicators: { ...indicators, chart_bars: indicators.chart_bars.map(bar => ({ ...bar, open: null })) },
  } });
  await page.goto("/analyze");
  await page.getByRole("button", { name: "開始分析" }).click();
  const chart = page.getByTestId("stock-structure-chart");
  await expect(chart.locator("canvas").first()).toBeVisible();
  await expect(chart.locator("figcaption")).toHaveText("每日高低與收盤價 與成交量");
  await expect(chart).toContainText("日 K 資料不完整的日期僅標出已知價格");
  await expect(chart.getByText("開 —", { exact: true })).toBeVisible();
  await expect(chart.getByText("收 3100", { exact: true })).toBeVisible();
});

test("Analyze reads intraday estimates and warnings from flat action plan fields", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: {
    ...quickAnalyzeResult, is_final: false, position_risk_plan: null,
    action_plan: {
      ...quickAnalyzeResult.action_plan, ...quickAnalyzeResult.position_risk_plan,
      max_position_pct: 0, intraday_estimated_max_position_pct: 12.5,
      red_flags: [{ code: "active_etf_sync_sell", severity: "warning",
        title: "主動式 ETF 同步減持", detail: "多檔主動式 ETF 減持且沒有增持" }],
    },
    technical_indicators: { ...quickAnalyzeResult.technical_indicators, chart_bars: null },
    local_signals: { avwap: { freshness: "fresh", anchors: {
      high_volume_60d: { available: true, avwap: 3089 },
    } } },
  } });
  await page.goto("/analyze");
  await page.getByRole("button", { name: "開始分析" }).click();
  await expect(page.getByText("風險降級警示")).toBeVisible();
  const risk = page.getByRole("region", { name: "部位與風控" });
  await expect(risk).toContainText(/盤中暫估.*12\.5%/);
  await expect(risk).toContainText("收盤確認前不建新倉");
  await expect(risk).not.toContainText("上限 16.5%");
  const chart = page.getByTestId("stock-structure-chart");
  await expect(chart.locator("canvas").first()).toBeVisible();
  await expect(chart).toContainText("3089");
  await expect(chart).not.toContainText(/MA20|MA60|3500/);
});

test("Analyze presents a bearish directional score without calling it low consistency", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    analyzeResult: {
      ...quickAnalyzeResult,
      analysis: "多維偏空訊號測試。",
      confidence_score: 13,
      data_confidence: 50,
      action_plan: {
        ...quickAnalyzeResult.action_plan,
        conviction_level: "low",
      },
      cross_validation_note: "技術、籌碼與消息皆偏空。",
    },
  });

  await page.goto("/analyze");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
  await page.getByRole("button", { name: /開始分析/ }).click();

  await expect(page.getByText("綜合訊號強度", { exact: true })).toBeVisible();
  await expect(page.getByText("強烈偏空", { exact: true })).toBeVisible();
  await expect(page.getByText("低一致性", { exact: true })).toHaveCount(0);
  await expect(page.getByText("資料不足 50%", { exact: true })).toBeVisible();
  await expect(page.getByText("訊號分數", { exact: true })).toBeVisible();
  await expect(page.getByText("13 / 100", { exact: true })).toBeVisible();
  await expect(page.getByText("13%", { exact: true })).toHaveCount(0);
});

test("Analyze presents a user-facing failure without backend codes or exception text", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, {
    analyzeResult: {
      ...quickAnalyzeResult,
      errors: [{ code: "CRAWL_ERROR", message: "yfinance connection reset by peer" }],
    },
  });

  await page.goto("/analyze");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
  await page.getByRole("button", { name: /開始分析/ }).click();

  await expect(page.getByText("無法取得這檔股票的市場資料，請稍後再試。")).toBeVisible();
  await expect(page.getByText(/CRAWL_ERROR|yfinance|connection reset/)).toHaveCount(0);
});

test("Daily Radar shows the score and an adaptive close-only chart without adding tab stops", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun });
  await page.goto("/daily-radar");
  const row = page.locator("[data-daily-radar-candidate]");
  await expect(row).toContainText("綜合評分 86");
  await row.getByRole("button", { name: "查看細節" }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer).toContainText("綜合評分 86");
  const chart = drawer.getByTestId("stock-structure-chart");
  await expect(chart.locator("canvas").first()).toBeVisible();
  await expect(chart).toContainText("雷達快照為歷史收盤序列（完整日 K 與量能請至單股完整分析查看）");
  for (const text of ["MA20", "MA60", "1000", "1120", "AVWAP", "1010", "1060"]) {
    await expect(chart).toContainText(text);
  }
  await expect(chart.locator("button, a[href]:not([tabindex='-1']), [tabindex='0']")).toHaveCount(0);
  for (const width of [375, 320, 1024, 1280]) {
    await page.setViewportSize({ width, height: 812 });
    await expect.poll(() => chart.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await drawer.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
});

test("Daily Radar draws real daily bars, preserves missing volume and skips stale anchors", async ({ page }) => {
  const candidate = radarRun.candidates[0];
  const history = [
    { date: "2026-07-16", open: 1050, high: 1090, low: 1040, close: 1085, volume: null },
    { date: "2026-07-15", open: 1055, high: 1075, low: 1040, close: 1050, volume: 4800 },
    { date: "2026-07-15", open: 1055, high: 1075, low: 1040, close: 1050, volume: 4800 },
    { date: "2026-07-32", close: 9999 },
  ];
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: { ...radarRun, candidates: [{
    ...candidate,
    input_snapshot: {
      ...candidate.input_snapshot,
      replay_input: { record: { price_history: history } },
      phase1_avwap_context: { ...candidate.input_snapshot.phase1_avwap_context, freshness: "stale" },
    },
  }] } });
  await page.goto("/daily-radar");
  await page.getByRole("button", { name: "查看細節" }).click();
  const chart = page.getByTestId("stock-structure-chart");
  await expect(chart.locator("canvas").first()).toBeVisible();
  for (const value of ["日 K 與成交量", "2026-07-16", "開 1050", "高 1090", "低 1040", "收 1085", "量 —", "MA20", "1048"]) {
    await expect(chart).toContainText(value);
  }
  await expect(chart).not.toContainText(/歷史收盤序列|AVWAP|9999/);
});

test("Daily Radar detail drawer traps focus and restores it on Escape", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun });

  await page.goto("/daily-radar");
  const openDrawerButton = page.getByRole("button", { name: "查看細節" });
  await openDrawerButton.click();

  const drawer = page.getByRole("dialog", { name: "台積電 · 2330.TW" });
  await expect(drawer).toHaveAttribute("aria-modal", "true");
  await expect(drawer).toBeVisible();
  await expect(page.getByRole("button", { name: "關閉候選追蹤細節" })).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  const analysisLink = drawer.getByRole("link", { name: "前往單股完整分析" });
  await expect(analysisLink).toBeFocused();
  await expect(analysisLink).toHaveAttribute("href", "/analyze?symbol=2330.TW");
  await page.keyboard.press("Shift+Tab");
  await expect(drawer.getByText("資料與規則細節", { exact: true })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(analysisLink).toBeFocused();

  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(openDrawerButton).toBeFocused();
});

test("Daily Radar localizes background data gaps without exposing internal reason codes", async ({ page }) => {
  const internalReason = "context_cache_missing";
  const runWithGap = {
    ...radarRun,
    candidates: [
      {
        ...radarRun.candidates[0],
        background_context_labels: [
          {
            context_type: "lending",
            label: "借券資料尚未準備完成",
            source: {},
            as_of_date: null,
            freshness: "missing",
            missing_reason: internalReason,
            replay_key: "lending:2330.TW:2026-07-16",
            applicable_consumers: ["daily_radar"],
          },
        ],
      },
    ],
  };

  await authenticate(page);
  await installApiMocks(page, { dailyRadar: runWithGap });
  await page.goto("/daily-radar");
  await page.getByRole("button", { name: "查看細節" }).click();

  const drawer = page.getByRole("dialog", { name: "台積電 · 2330.TW" });
  await expect(drawer).toContainText("缺資料原因：尚無背景資料快照");
  await expect(drawer).not.toContainText(internalReason);
});

test("Legacy indicator summaries leave unavailable comparisons unknown", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await authenticate(page);
  await installApiMocks(page, {
    analyzeResult: {
      ...quickAnalyzeResult,
      technical_indicators: { ma5: 3080, ma20: 3010, ma60: 2860, macd_hist: 2.293, obv: 597572897 },
    },
  });
  await page.goto("/analyze");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();
  await page.getByRole("button", { name: "複製客觀資料包" }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain("近 10 交易日價量序列：資料不足");
  await page.getByText("進階技術明細與資料核對", { exact: true }).click();
  await expectAuditRow(page, "OBV 單日增減（同序列）", "資料不足");
  await expectAuditRow(page, "MACD 柱體單日增減", "資料不足");
  await expectAuditRow(page, "OBV 起算日（首筆歸零）", "資料不足");
  await expectAuditRow(page, "指標資料日／前一交易日", "資料不足 / 資料不足");
});

test("Indicator provenance keeps historical dates and full calculation precision", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await authenticate(page);
  await installApiMocks(page, { analyzeResult: {
    ...quickAnalyzeResult,
    is_final: false,
    snapshot: { ...quickAnalyzeResult.snapshot, market_current_price: 2460,
      market_quote_time: "2026-09-07T10:15:23+08:00", market_day_open: null,
      market_day_high: null, market_day_low: null },
    technical_indicators: { ...quickAnalyzeResult.technical_indicators,
      ma5: 2405.12, ma20: 2403.25, ma60: 2300.77, bollinger_mid: 2403.25, bollinger_upper: 2452.06,
      indicator_data_date: "2026-09-04", donchian_position: "upper_half", donchian_upper: 2445, donchian_lower: 2300,
      input_context: { indicator_mode: "completed_daily", indicator_close_confirmed: true,
        breakout_close_confirmed: false, history_completed_through: "2026-09-04",
        breakout_reference_price: 2440, indicator_close: 2440, hlc_status: "complete" } },
    phase1_observation: { data_date: "2026-09-04", symbol: "3661.TW", dataset: "daily",
      adjustment_mode: "adjusted", freshness: "fresh", missing_reason: null,
      source: { provider: "test", dataset: "daily", adjustment_mode: "adjusted" },
      source_granularity: "daily", data_quality: {}, anchors: {
      swing_low_60d: { available: true, avwap: 2450, current_distance_to_avwap_pct: 0.50 },
    } },
  } });
  await page.goto("/analyze");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();
  await page.getByRole("button", { name: "複製客觀資料包" }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain("資料狀態：盤中快照（指標日K截至 2026-09-04，已收盤確認）");
  const packet = await page.evaluate(() => navigator.clipboard.readText());
  expect(packet).toContain("行情日 2026-09-07，未納入日K重算");
  expect(packet).toContain("60日低點 2450.00（距離 +0.41%）");
  expect(packet).not.toContain("盤中單日增減尚未定案");
  await page.getByText("進階技術明細與資料核對", { exact: true }).click();
  await expectAuditRow(page, "行情時間", "2026-09-07 10:15:23 +08:00");
  await expectAuditRow(page, "行情開／高／低", "—");
  await expectAuditRow(page, "指標所屬交易日", "2026-09-04");
  await expectAuditRow(page, "行情／指標日期核對", "不同交易日；日線指標未以所列現價重算");
  await expectAuditRow(page, "均線 MA5/20/60", "2405.12 / 2403.25 / 2300.77");
  await expectAuditRow(page, "布林通道", "高於上軌");
  await expectAuditRow(page, "唐奇安通道", "高於唐奇安上緣");
  await expectAuditRow(page, "指標狀態", "完整日線收盤");
});

for (const [price, position] of [[2500, "高於唐奇安上緣"], [2460, "觸及唐奇安上緣，尚未突破"], [2400, "現價位於唐奇安通道內"], [2300, "觸及唐奇安下緣，尚未跌破"], [2200, "低於唐奇安下緣"]] as const) {
  test(`Undated quote ${price} separates Donchian position from event`, async ({ page }) => {
    await authenticate(page);
    await installApiMocks(page, { analyzeResult: {
      ...quickAnalyzeResult, is_final: false,
      snapshot: { ...quickAnalyzeResult.snapshot, market_current_price: price, market_quote_time: null, market_trade_date: null },
      technical_indicators: { ...quickAnalyzeResult.technical_indicators,
        indicator_data_date: "2026-09-07", macd_hist_change_1d: 3.223,
        donchian_upper: 2460, donchian_lower: 2300,
        macd_trend_hist: 3.247, macd_hist_3d_previous: 1.5, macd_hist_change_3d: 1.747,
        macd_trend_price: 2440, macd_trend_previous_date: "2026-09-02",
        obv_window_previous_date: "2026-08-31", obv_window_previous_close: 2400,
        obv_window_close: 2440, obv_window_previous: 1000, obv_window_change: 500,
        obv_window_price_change_pct: 1.6666667,
        input_context: { indicator_mode: "completed_daily", indicator_close_confirmed: true,
          breakout_baseline_through: "2026-09-07", obv_lookback: 5 } },
    } });
    await page.goto("/analyze");
    await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
    await page.getByRole("button", { name: "開始分析" }).click();
    await page.getByText("進階技術明細與資料核對", { exact: true }).click();
    await expectAuditRow(page, "唐奇安通道", position);
    await expectAuditRow(page, "突破事件", "無法確認（行情交易日未知）");
    await expectAuditRow(page, "MACD 比較說明", "單日增減 +3.223 已收盤確認");
    await expectAuditRow(page, "MACD 三交易日前柱體（同序列）", "1.500");
    await expectAuditRow(page, "MACD 三日淨變化", "+1.747");
    await expectAuditRow(page, "OBV 比較起日收盤價", "2400.00");
    await expectAuditRow(page, "OBV 比較窗淨變化", "+500");
    await expectAuditRow(page, "MA20 5日斜率公式", "(MA20[t] / MA20[t-5] - 1) × 100%");
  });
}

for (const source of ["unavailable", "realtime"] as const) {
  test(`Zero snapshot volume with ${source} source in panel, copy and audit`, async ({ page, context }) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await authenticate(page);
    await installApiMocks(page, { analyzeResult: {
      ...quickAnalyzeResult,
      snapshot: { ...quickAnalyzeResult.snapshot, volume: 0, volume_source: source },
    } });
    await page.goto("/analyze");
    await page.getByRole("textbox", { name: "股票代碼" }).fill("3661.TW");
    await page.getByRole("button", { name: "開始分析" }).click();
    const available = source === "realtime";
    const ratio = available ? "0.00x / 0.00x" : "— / —";
    await expect(page.getByText(`量／全日均量 ${ratio}`, { exact: false }).first()).toBeVisible();
    await page.getByRole("button", { name: "複製客觀資料包" }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(`量／全日均量 ${ratio}`);
    const packet = await page.evaluate(() => navigator.clipboard.readText());
    expect(packet).toContain(available ? "成交量：0 股" : "成交量：資料不足");
    const gaps = packet.split("\n")[1].split("缺口：")[1].split("、");
    expect(gaps.includes("成交量")).toBe(!available);
    await page.getByText("進階技術明細與資料核對", { exact: true }).click();
    await expectAuditRow(page, "成交量", available ? "0" : "—");
    await expectAuditRow(page, "快照成交量／20日完整日均量", available ? "0.00 倍" : "—");
  });
}
