import { expect, test } from "@playwright/test";
import { authenticate, installApiMocks, radarRun, sentinelItem } from "./fixtures";

test("analysis, radar and its drawer share pins and all risk signals", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun });
  await page.goto("/analyze?symbol=3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();
  const pin = page.getByTestId("pin-sentinel-3661.TW");
  await expect(pin).toHaveAttribute("aria-pressed", "false");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("2454.TW");
  await pin.click();
  await expect(pin).toHaveAttribute("aria-pressed", "true");
  await pin.click();
  await expect(pin).toHaveAttribute("aria-pressed", "false");
  await pin.click();
  await expect(pin).toHaveText("已釘選");

  const nav = page.getByRole("navigation", { name: "主要功能", exact: true });
  await nav.getByRole("link", { name: "盤後觀察雷達" }).click();
  const row = page.locator('[data-daily-radar-candidate="2330.TW"]');
  const rowPin = row.getByTestId("pin-sentinel-2330.TW");
  await rowPin.click();
  await expect(rowPin).toHaveAttribute("aria-pressed", "true");
  await row.getByRole("button", { name: "查看細節" }).click();
  const dialog = page.getByRole("dialog");
  const drawerPin = dialog.getByTestId("pin-sentinel-2330.TW");
  await expect(drawerPin).toHaveAttribute("aria-pressed", "true");
  await drawerPin.click();
  await expect(rowPin).toHaveAttribute("aria-pressed", "false");
  await drawerPin.click();
  await expect(rowPin).toHaveAttribute("aria-pressed", "true");
  await dialog.getByRole("button", { name: "關閉候選追蹤細節" }).click();

  await nav.getByRole("link", { name: "釘選哨兵" }).click();
  await expect(page.getByText("已釘選 2 / 20 檔")).toBeVisible();
  await expect(page.getByText("資料基準日：2026-07-16")).toBeVisible();
  const cards = page.getByRole("article");
  const first = cards.first();
  await expect(first).toContainText("2330.TW");
  for (const alert of sentinelItem("2330.TW", 2).alerts) {
    await expect(first.getByText(alert.label, { exact: true })).toBeVisible();
    await expect(first.getByText(alert.detail, { exact: true })).toBeVisible();
    await expect(first).not.toContainText(alert.code);
  }
  await expect(first).toContainText("60 日大量 AVWAP");
  await expect(first).toContainText("未失守");
  await expect(cards.nth(1)).toContainText("防守正常");
  await expect(cards.nth(1)).toContainText("60 日低點 AVWAP");
  await expect(cards.nth(1)).not.toContainText("尚無當日 AVWAP 快照");
  await expect(cards.nth(1)).toContainText("0%");
  await expect(cards.nth(1)).toContainText("0 股");

  const input = page.getByRole("textbox", { name: "股票代碼" });
  await input.fill(" 6488.two ");
  await page.getByRole("button", { name: "加入釘選" }).click();
  await expect(page.getByText("已釘選 3 / 20 檔")).toBeVisible();
  const missing = cards.nth(2);
  await expect(missing).toContainText("6488.TWO");
  await expect(missing).toContainText("資料待補");
  await expect(missing).not.toContainText("防守正常");
  await expect(missing).toContainText("尚無當日 AVWAP 快照");
  for (const metric of ["收盤價", "漲跌幅", "MA20", "三大法人單日淨買賣超"]) {
    const cell = missing.locator("dl > div").filter({ has: page.getByText(metric, { exact: true }) });
    await expect(cell.locator("dd")).toHaveText("—");
  }
  await expect(missing).not.toContainText(/0%|0 股/);
  for (const width of [1280, 320]) {
    await page.setViewportSize({ width, height: 850 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
  await missing.getByRole("button", { name: "移除釘選" }).click();
  await expect(cards).toHaveCount(2);
  await first.getByRole("link", { name: "前往分析" }).click();
  await expect(page).toHaveURL(/\/analyze\?symbol=2330\.TW$/);
  await expect(page.getByRole("textbox", { name: "股票代碼" })).toHaveValue("2330.TW");
});

test("the twentieth pin stops additions but can still be removed from radar", async ({ page }) => {
  const sentinelItems = Array.from({ length: 19 }, (_, i) => sentinelItem(`${1101 + i}.TW`, i + 1));
  await authenticate(page, "light");
  await installApiMocks(page, { sentinelItems, dailyRadar: radarRun });
  await page.goto("/sentinel");
  const input = page.getByRole("textbox", { name: "股票代碼" });
  const add = page.getByRole("button", { name: "加入釘選" });
  await input.fill("0050.TW");
  await add.click();
  await expect(page.getByRole("alert")).toContainText("台灣上市");
  await input.fill("1101.TW");
  const duplicate = page.waitForResponse(response => response.request().method() === "POST" && response.url().endsWith("/sentinel"));
  await add.click();
  expect((await duplicate).status()).toBe(200);
  await expect(input).toHaveValue("");
  await expect(page.getByText("已釘選 19 / 20 檔")).toBeVisible();
  await input.fill("2330.TW");
  await add.click();
  await expect(page.getByText("已釘選 20 / 20 檔")).toBeVisible();
  await expect(page.getByText(/已達 20 檔上限/)).toBeVisible();
  await expect(add).toBeDisabled();
  await page.goto("/analyze?symbol=3661.TW");
  await page.getByRole("button", { name: "開始分析" }).click();
  await expect(page.getByTestId("pin-sentinel-3661.TW")).toBeDisabled();
  await expect(page.getByTestId("pin-sentinel-3661.TW")).toHaveAttribute("title", /已達 20 檔上限/);
  await page.goto("/daily-radar");
  const pinned = page.getByTestId("pin-sentinel-2330.TW");
  await expect(pinned).toHaveAttribute("aria-pressed", "true");
  await pinned.click();
  await expect(pinned).toHaveAttribute("aria-pressed", "false");
  await page.goto("/sentinel");
  await expect(page.getByText("已釘選 19 / 20 檔")).toBeVisible();
  await expect(add).toBeEnabled();
});

test("conflicts and validation errors show localized copy and never expose server codes", async ({ page }) => {
  await authenticate(page);
  await installApiMocks(page, { dailyRadar: radarRun });
  const errors = [
    { status: 409, json: { code: "SENTINEL_LIMIT_REACHED", message: "最多只能釘選 20 檔標的。" } },
    { status: 422, json: { detail: "不支援此台股代碼。" } },
    { status: 500, json: { detail: "INTERNAL_ERROR: below_ma20" } },
  ];
  await page.route("**/sentinel", route => {
    if (route.request().method() !== "POST") return route.fallback();
    return route.fulfill(errors.shift()!);
  });
  await page.goto("/sentinel");
  await page.getByRole("textbox", { name: "股票代碼" }).fill("2330.TW");
  for (const message of ["最多只能釘選 20 檔標的。", "不支援此台股代碼。"]) {
    await page.getByRole("button", { name: "加入釘選" }).click();
    await expect(page.getByRole("alert")).toHaveText(message);
  }
  await page.goto("/daily-radar");
  await page.getByTestId("pin-sentinel-2330.TW").click();
  await expect(page.getByRole("alert")).toHaveText("釘選清單更新失敗，請稍後再試。");
  await expect(page.getByRole("button", { name: "查看細節" })).toBeEnabled();
});

test("a pending pin locks both controls and cannot populate another account's cache", async ({ page, context }) => {
  const usersByToken = {
    first: { id: 1, name: "First", email: "first@example.com" },
    second: { id: 2, name: "Second", email: "second@example.com" },
  };
  const requestLog: string[] = [];
  await page.addInitScript(() => localStorage.setItem("auth_token", "first"));
  await installApiMocks(page, { usersByToken, requestLog, dailyRadar: radarRun });
  let release!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/sentinel", async route => {
    if (route.request().method() !== "POST") return route.fallback();
    await delayed;
    return route.fulfill({ status: 201, json: sentinelItem("2330.TW", 1) });
  });
  await page.goto("/daily-radar");
  const row = page.locator('[data-daily-radar-candidate="2330.TW"]');
  const sent = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith("/sentinel"));
  await row.getByTestId("pin-sentinel-2330.TW").click();
  const request = await sent;
  await row.getByRole("button", { name: "查看細節" }).click();
  await expect(row.getByTestId("pin-sentinel-2330.TW")).toBeDisabled();
  await expect(page.getByRole("dialog").getByTestId("pin-sentinel-2330.TW")).toBeDisabled();

  const otherTab = await context.newPage();
  await installApiMocks(otherTab, { usersByToken });
  await otherTab.goto("/login");
  await otherTab.evaluate(() => localStorage.setItem("auth_token", "second"));
  await expect(page.getByText("second@example.com", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "釘選哨兵" }).click();
  await expect(page.getByText("已釘選 0 / 20 檔")).toBeVisible();
  const reads = () => requestLog.filter(entry => entry === "GET /sentinel").length;
  const before = reads();
  release();
  const response = await request.response();
  expect(response?.status()).toBe(201);
  await response?.finished();
  await page.waitForLoadState("networkidle");
  await expect(page.getByText("已釘選 0 / 20 檔")).toBeVisible();
  expect(reads()).toBe(before);
});

test("Official event alerts use readable labels and details on narrow screens", async ({ page }) => {
  await authenticate(page);
  const item = sentinelItem("2330.TW", 1);
  item.alerts = [
    { code: "red_flag_disposal_stock", severity: "critical", label: "處置股交易管制", detail: "處置期間請留意交易限制" },
    { code: "red_flag_upcoming_ex_dividend_10d", severity: "warning", label: "近 10 日除權息預告", detail: "留意除息日價格變動" },
  ];
  await installApiMocks(page, { sentinelItems: [item] });
  await page.setViewportSize({ width: 320, height: 850 });
  await page.goto("/sentinel");
  const alerts = page.getByRole("list", { name: "風險警報" });
  for (const alert of item.alerts) {
    await expect(alerts).toContainText(alert.label);
    await expect(alerts).toContainText(alert.detail);
    await expect(alerts).not.toContainText(alert.code);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});
