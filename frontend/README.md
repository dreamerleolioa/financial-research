# Frontend Dashboard

React + TypeScript + Tailwind 的前端儀表板專案。

## 套件管理

此專案使用 **pnpm**（非 npm）。

Node.js 使用 `.node-version` 指定的 22.23.5；本機與前端 CI 共用此版本檔。
pnpm 使用 `package.json` 的 `packageManager` 指定的 10.34.9。

## 安裝與執行

```bash
pnpm install
pnpm dev
```

預設開啟：`http://localhost:5173`

## 常用指令

```bash
pnpm dev
pnpm build
pnpm preview
pnpm lint
pnpm test:e2e
```

## E2E 測試

E2E 使用 Playwright Chromium，測試會自行啟動隔離的 `http://127.0.0.1:4173`，不會使用開發中的 5173；若 4173 已被占用會直接失敗，避免誤測其他服務。

第一次執行先安裝瀏覽器：

```bash
pnpm test:e2e:install
pnpm test:e2e
```

測試以 Playwright route interception 提供固定的登入使用者與 API fixture，不需要真實 Google 帳號、個人瀏覽器 session、production data 或啟動 backend。登入狀態只在測試 browser context 寫入假 token。

若本機已安裝 Chromium-based browser，也可指定執行檔：

```bash
PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" pnpm test:e2e
```

測試涵蓋登入與受保護路由、桌面與行動版導覽、單股分析與複製、雷達候選池和前瞻驗證，以及主動式 ETF 區間觀察。案例在 [e2e](e2e/)。

## 目前頁面

| 路由 | 可以查到什麼 |
| --- | --- |
| `/analyze` | 查詢上市或上櫃個股。若回應有 `local_signals`，顯示「多維本地研究證據」及截至日期，包含月營收與本業獲利、主動式 ETF、籌碼、AVWAP 和同業強弱。複製給 AI 的客觀資料包也會帶入這些證據，可選擇附上中立提問。 |
| `/daily-radar` | 查看加權與櫃買指數狀態、全市場及上市／上櫃站上 MA20 的比例。從候選清單開啟明細，查看入選原因、風險與前瞻驗證結果。 |
| `/active-etf` | 切換單日與區間，查看主動式 ETF 持股變化與跨基金共識。 |
| `/login` | 使用 Google 登入，`/login/callback` 處理授權回傳。 |

登入後的預設頁為 `/analyze`。路由定義見 [src/main.tsx](src/main.tsx)。
