import { expect, test } from "@playwright/test";
import { activeEtfDaily, authenticate, installApiMocks } from "./fixtures";

test("desktop shell exposes the four research routes", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await authenticate(page);
  await installApiMocks(page, { activeEtfDaily });

  await page.goto("/analyze");
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute("href", /\/favicon\.svg$/);
  await expect(page.locator('link[rel="apple-touch-icon"]')).toHaveAttribute("href", /\/apple-touch-icon\.png$/);
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#0B1612");
  const brand = page.getByRole("link", { name: /個股研究台/ });
  await expect(brand.locator('svg[aria-hidden="true"]')).toBeVisible();
  await expect(brand).toContainText("Taiwan Research Desk");
  const gradients = await page.locator("a").filter({ hasText: "個股研究台" })
    .locator("svg defs [id]").evaluateAll(nodes => nodes.map(node => node.id));
  expect(new Set(gradients).size).toBe(4);
  const navigation = page.getByRole("navigation", { name: "主要功能", exact: true });
  await expect(navigation).toBeVisible();
  await expect(navigation.getByRole("link")).toHaveCount(4);
  await expect(page.getByRole("navigation", { name: "行動版主要功能", exact: true })).toBeHidden();

  await expect(navigation.getByRole("link", { name: "個股分析" })).toHaveAttribute("aria-current", "page");
  await navigation.getByRole("link", { name: "盤後觀察雷達" }).click();
  await expect(page).toHaveURL(/\/daily-radar$/);
  await navigation.getByRole("link", { name: "釘選哨兵" }).click();
  await expect(page).toHaveURL(/\/sentinel$/);
  await expect(page.getByRole("heading", { name: "釘選哨兵", level: 2 })).toBeVisible();
  await navigation.getByRole("link", { name: "主動式 ETF" }).click();
  await expect(page).toHaveURL(/\/active-etf$/);
  await expect(page.getByRole("heading", { name: "主動式 ETF 持股追蹤", level: 2 })).toBeVisible();
});

test("mobile shell uses bottom navigation and keeps the selected theme", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await authenticate(page, "light");
  await installApiMocks(page);

  await page.goto("/analyze");
  const brand = page.getByRole("link", { name: "個股研究台", exact: true });
  await expect(brand.locator('svg[aria-hidden="true"]')).toBeVisible();
  await expect(brand).not.toContainText("Taiwan Research Desk");
  await expect(page.getByRole("navigation", { name: "行動版主要功能", exact: true })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "主要功能", exact: true })).toBeHidden();
  const mobile = page.getByRole("navigation", { name: "行動版主要功能" });
  await expect(mobile.getByRole("link")).toHaveCount(4);
  await mobile.getByRole("link", { name: "哨兵" }).click();
  await expect(page).toHaveURL(/\/sentinel$/);
  await expect(mobile.getByRole("link", { name: "哨兵" })).toHaveAttribute("aria-current", "page");

  await page.getByRole("button", { name: "切換為暗色模式" }).click();
  await expect(page.locator("html")).toHaveClass(/dark/);

  await mobile.getByRole("link", { name: "雷達" }).click();
  await expect(page).toHaveURL(/\/daily-radar$/);

  await page.reload();
  await expect(page.locator("html")).toHaveClass(/dark/);
});

for (const width of [1280, 1024, 375, 320]) {
  test(`core routes do not overflow horizontally at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await authenticate(page);
    await installApiMocks(page, { activeEtfDaily });

    for (const pathname of [
      "/analyze",
      "/daily-radar",
      "/sentinel",
      "/active-etf",
    ]) {
      await page.goto(pathname);
      await expect(page.locator("main")).toBeVisible();
      if (pathname === "/sentinel") {
        await expect(page.getByRole("heading", { name: "尚未釘選標的" })).toBeVisible();
        if (width < 1024) {
          const link = page.getByRole("navigation", { name: "行動版主要功能" }).getByRole("link", { name: "哨兵" });
          expect(await link.evaluate(element => element.clientHeight)).toBeGreaterThanOrEqual(48);
        }
      }
      const dimensions = await page.evaluate(() => ({
        clientWidth: document.documentElement.clientWidth,
        scrollWidth: document.documentElement.scrollWidth,
      }));
      expect(dimensions.scrollWidth, `${pathname} overflowed at ${width}px`).toBe(dimensions.clientWidth);
    }
  });
}

for (const pathname of ["/watchlist", "/portfolio", "/portfolio/closed"]) {
  test(`retired route ${pathname} returns to research without obsolete API requests`, async ({ page }) => {
    await authenticate(page);
    const requests: string[] = [];
    await installApiMocks(page, { requestLog: requests });
    await page.goto(pathname);
    await expect(page).toHaveURL(/\/analyze$/);
    await expect(page.getByRole("button", { name: "開始分析" })).toBeVisible();
    await expect(page.getByRole("link", { name: /關注列表|持股管理|已結案/ })).toHaveCount(0);
    expect(requests.filter((request) => /\/(portfolio|watchlist)/.test(request))).toEqual([]);
  });
}
