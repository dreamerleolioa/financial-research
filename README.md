# financial-research

AI Stock Sentinel 是一套個股研究與投資紀律輔助系統。後端以 Python / FastAPI / LangGraph / SQLAlchemy 建立可回放的確定性資料與分析流程，前端以 React / Vite / Tailwind 呈現個股分析、Daily Radar 與主動式 ETF 盤後觀察清單。線上產品不呼叫外部 LLM；需要延伸判讀時，可由使用者複製結構化摘要到自己選擇的對話工具。

## 核心分析維度 (Core Analysis Dimensions)

系統從三個面向整理個股證據，並與同業和市場狀態交叉比對。

| 維度       | 追蹤指標                                  | 系統判讀重點                                        |
| ---------- | ----------------------------------------- | -------------------------------------------------- |
| **技術面** | MA5/20/60、均線斜率、MACD 動能斜率、ATR/布林波動分位、量價與支撐壓力 | 同時判斷位階、趨勢是否加速、波動 regime 與訊號衝突 |
| **籌碼面** | 三大法人買賣超、融資餘額                  | 追蹤聰明錢流向，判斷籌碼是集中於大戶還是分散至散戶 |
| **基本面** | 本益比區間、歷史估值帶、月營收與營業利益率 | 檢查營收動能與稅後獲利是否有本業支撐 |

> **分析邊界**：技術指標、籌碼、基本面、風險語言與策略 trace 全部由版本化 Python 規則計算。Production 不持有或使用 Anthropic / OpenAI API key。

---

## 需求與架構文件

目前長期系統事實集中在 `docs/specs/`，短期執行計劃不再作為架構事實來源。

- 技術架構需求文件：`docs/specs/ai-stock-sentinel-architecture-spec.md`
- 後端 API 技術規格：`docs/specs/backend-api-technical-spec.md`
- Daily Radar 規格：`docs/specs/daily-stock-radar-spec.md`
- 歷史持股診斷規格（已退役）：`docs/specs/ai-stock-sentinel-position-diagnosis-spec.md`
- 自動化審核規格：`docs/specs/ai-stock-sentinel-automation-review-spec.md`
- 階段性 roadmap：`docs/specs/ai-stock-sentinel-execution-roadmap-spec.md`
- 規格導覽與維護規則：`docs/specs/README.md`
- 開發執行手冊：`docs/development-execution-playbook.md`
- [主動式 ETF 區間觀察](docs/specs/active-etf-period-observation.md)
- GCP 正式入口、main CI/CD、驗收與歷史補跑狀態：[切換操作](docs/gcp-cutover-runbook.md)（已切至 GCP；Zeabur 資源退役另行確認）
- Google 帳號白名單、無須發版的名單維護與基本監測：[存取操作](docs/auth-access-runbook.md)（首次發布須先 migration、初始化名單，再部署）

## 目前架構摘要

> 2026-12-15 Wave 2 提供個股分析、Daily Radar、釘選哨兵與主動式 ETF。舊關注列表、個人持股、持股診斷與復盤已下線；舊路由導向 `/analyze`，舊 API 回傳 404。歷史資料模型、資料與 Alembic migration 保留，未執行資料刪除。AVWAP 刷新涵蓋雷達標的及活躍帳號的台股釘選，籌碼背景仍採雷達標的，基本面保留 prepared universe／final raw pool，managed raw data 僅更新近期 general 分析標的。


- `/analyze` 將技術、籌碼與基本面分析搭配 `local_signals` 多維本地研究證據。可複製客觀資料包給自選的 AI 工具，服務本身不呼叫外部模型。
- `/daily-radar` 從市場歸檔建立候選池，以還原日線評分。除加權指數 `TAIEX` 外，也呈現櫃買中心官方指數 `TPEX` 與 `taiwan_daily_bars` 計算的上市、上櫃及全市場廣度。指數走強但廣度偏低時，背離濾網會標示風險。前瞻驗證仍以 `TAIEX` 為基準。
- 目前評分版本為 `daily-radar-scoring-v3.2`，規則版本為 `daily-radar-rules-v3.2`。前瞻驗證按策略版本分組，同一檔股票在新舊版本的首次入選分開統計。
- `/active-etf` 以 MoneyDJ 持股快照比較單日及區間變化，呈現跨基金共識，缺少當日資料的基金標為未更新。雷達從本機讀取可用的增減持證據。
- `phase1_avwap` 保存日線、錨點與資料品質。雷達可使用新鮮的錨定均價證據，缺資料時保留原因。
- `shared_background_contexts` 保存大戶持股、借券、融資融券與官方月營收 `monthly_revenue`。同業比較優先採用當時已可見的官方中文產業別。

---

## 目錄結構

```text
backend/
	Makefile
	pyproject.toml
	uv.lock
	scripts/
		backtest_win_rate.py    # 勝率回測 CLI 腳本
		daily_radar_forward_validation.py
		daily_radar_rule_ablation.py
		daily_radar_calibration.py
	src/ai_stock_sentinel/
		analysis/
			confidence_scorer.py
			strategy_generator.py
			metrics.py
		auth/
			dependencies.py
			google_verifier.py
			jwt_handler.py
			router.py
		data_sources/
			yfinance_client.py
			rss_news_client.py
			finmind_token.py
			institutional_flow/
				interface.py
				router.py           # 三層 fallback：FinMind → TWSE → TPEX
				finmind_provider.py
				twse_provider.py
				tpex_provider.py
				tools.py
			fundamental/
				interface.py
				finmind_provider.py
				tools.py
		daily_radar/
			background_context.py
			default_background_context.py
			finmind_background_context.py
			tdcc_background_context.py
			forward_validation.py
			rule_governance.py
			repository.py
			router.py             # 子路由組裝
			dependencies.py
			refresh_router.py
			managed_raw_data_router.py
			maintenance_router.py
			run_router.py
			read_router.py
			pipeline_support.py
			institutional_payloads.py
			universe.py
			institutional_universe_provider.py
			raw_data.py
			data_loader.py
			prefilter.py
			scoring.py
			service.py
		phase1_avwap/
			calculator.py
			provider.py
			projection.py
			repository.py
			service.py
			universe.py
		db/
			models.py               # DailyAnalysisLog / StockRawData / StockAnalysisCache / DailyRadarRun / DailyRadarCandidate
			session.py
		graph/
			builder.py
			nodes.py
			state.py
		services/
			history_loader.py
		user_models/
			user.py
		config.py
		models.py
		main.py
		api.py
frontend/
	package.json
	vite.config.ts
	src/
		App.tsx
		pages/
			AnalyzePage.tsx
			DailyRadarPage.tsx
			ActiveEtfPage.tsx
			LoginPage.tsx
			LoginCallbackPage.tsx
		components/
			daily-radar/          # 批次摘要、清單、明細與 query states
			InsightText.tsx
		lib/
			auth.ts
			formatters.ts
			dailyRadarApi.ts
			dailyRadarTypes.ts
		features/
			daily-radar/          # Query cache 與 presentation helpers
		stores/
			auth.tsx
			theme.ts
.github/
	workflows/
		deploy.yml                         # PR CI and main deployment using the verified Git tree
		daily-radar.yml                    # Daily Radar 內部排程
		daily-radar-chip-context.yml       # Shared background context 更新
		analysis-forward-validation.yml    # general analysis 每日驗證
		monthly-analysis-calibration.yml   # 雙軌月度報告入庫與加密備份
		investment-discipline-release-gate.yml
docs/
	development-execution-playbook.md
	specs/
		README.md
		ai-stock-sentinel-architecture-spec.md
		backend-api-technical-spec.md
		daily-stock-radar-spec.md
		ai-stock-sentinel-automation-review-spec.md
		ai-stock-sentinel-position-diagnosis-spec.md
		ai-stock-sentinel-execution-roadmap-spec.md
	development-execution-playbook.md
```

---

## 部署

PR CI 執行後端測試、前端 lint／E2E／build 與 PostgreSQL 17 遷移演練。Push 到 `main` 後，部署核對 Git tree 是否已通過 CI。Cloud Run 發布經 `gcp-production` 一次人工核准後，驗證固定映像、唯讀檢查 schema、自動套用符合資格的 migration，再部署並檢查健康。重跑同一個 Actions run 會沿用已驗證的映像；不符合自動資格的資料庫升版由維護者另行操作。正式後端發布已啟用時，GitHub Pages 等待後端健康檢查。前端與 internal workflows 都使用 GCP 正式入口，`ZEABUR_BACKEND_URL` secret 的值為 GCP URL。

Daily Radar 另有 GitHub Actions workflow，可手動執行或於台灣市場交易日收盤後排程執行。正式 workflow 會分段 POST 到 `${ZEABUR_BACKEND_URL}/internal/daily-radar/*`，用 `DAILY_RADAR_INTERNAL_TOKEN` 做內部 API 驗證，且每個 step 都由 workflow 明確帶入 `run_date`。Scheduled run 會用 GitHub Actions run API 讀取該次 workflow run 不變的原始 `created_at`，再回推 `github.event.schedule` 對應的 UTC cron slot；因此 runner 延遲、跨過台灣午夜或對舊 run 按 Re-run 都會保留原本 intended trading date。手動執行可指定 `run_date`，未指定時則固定使用該 workflow run 首次建立當下的台北日期，Re-run 不會改日。一般下游 job 啟動前，workflow 先呼叫 `POST /internal/daily-radar/market-session`，以 TWSE `MI_INDEX` 確認該 `run_date` 是否開市；週末、國定假日或颱風停市會讓 scheduled pipeline 正常 skip，provider 失敗或回應無法判斷則 fail closed，不會被誤當成休市。明確日期範圍的 `refresh-market-bars`、`backfill-institutional-flows` 與唯讀 `replay-institutional-universe` 是手動 maintenance exceptions，不依賴目前 `run_date` 的 `market_open`。

### Daily Radar 盤後結算

在「觀察名單」可先看初版焦點，點選股票前往單股分析。融資覆核版發布後，展開摘要即可查看初版前五檔的續留、退榜原因與晚間新進前五檔。初版快報獨立保存，不列入正式前瞻驗證。處置股會被初篩排除，注意股與近 10 個日曆日除權息預告會顯示警示並扣分。

畫面與 Discord 上的「16:45 初版」和「21:30 融資覆核」沿用原版次名稱。以下是台北時間的預定觸發時刻。一般排程和持久化佇列依 `DAILY_RADAR_RELIABILITY_ENABLED` 擇一執行。

| 時間 | 一般排程 |
| --- | --- |
| 16:52 | Wave 3 先刷新市場事件並嘗試歸檔法人與行情。上市、上櫃當日資料都齊備時，建立法人＋量價初版快照供網頁顯示，17:52 再檢查是否需要補建。初版不推播 Discord。 |
| 17:37、17:52 | 依序歸檔上市與上櫃法人日報、官方全市場行情。 |
| 18:07、19:07、20:07 | 建立最多 250 檔的候選池、刷新 AVWAP、更新借券。 |
| 21:37 | `refresh-full-margin` 成功後，同輪執行 `refresh-ohlcv` → `refresh-managed-raw-data` → `refresh-market-context` → `run-scoring` → 檢查發布就緒狀態。 |
| 22:37、23:37、次日 00:37 | 保留原始資料、市場背景、評分三個補跑時段。週二至週六 07:07 另有前一交易日的補修與重評分。 |

設為 `true` 時由佇列按階段門檻推進，21:30 起可評分，實際發布時間取決於資料是否齊備。兩條路徑都要核對相同 `run_date` 的法人、借券、融資融券、還原日線與市場背景。近期單股分析的 `refresh-managed-raw-data` 和 AVWAP 缺口不阻擋發布。詳見[雷達排程與運維](docs/specs/daily-stock-radar-spec.md#12-排程與運維)。

兩種模式在 21:37 與次日 00:37 都照常更新並發布網頁資料，不發送 Discord 通知。排程只在次日表定 07:07 的最後一輪補修結案後嘗試呼叫一次 `POST /internal/daily-radar/notify-discord`，同輪處理正式摘要與釘選哨兵警報。手動執行 `run-scoring` 或 `repair-avwap-and-rescore` 仍可觸發通知。

只有最新公開版本為 `completed` 時，才推送大盤與廣度、當日 Top 5 焦點及前 5 個公開交易日 Top 10 的突破或失效異動。同一市場、同一交易日重跑後，摘要與上次送達的內容相同就不重發，除非指定 `force=true`。未設定 webhook 會略過，傳送失敗不回滾發布。

基本面另由 `.github/workflows/fundamental-data.yml` 於台灣時間週一至週五 07:15 刷新官方快照，再以 bounded backfill 補查目前雷達與最近 30 天 general 分析標的。官方月營收整表含中文產業別、月增率、年增率及累計年增率。雷達另從季報原始欄位計算本業營業利益率，辨識 EPS 為正但營業利益不為正的情況。TWSE/TPEX 財報與股利以 payload hash 版本化保存；歷史 EPS 缺漏時每批最多 10 檔，先查 MOPS 官方歷史季 EPS，失敗或歷史仍不足才降級 FinMind 財報，股利歷史仍由 FinMind 回補。每輪最多六次請求，跨 workflow 只依 server-owned `backfill_after_symbol` 與 `backfill_job_id` 有界續跑。舊 maintenance 工作可完成凍結的股票快照；不再由舊 AI 資料池建立新工作。

Daily Radar 的 live 資料載入有 request budget：法人 universe 只讀已歸檔的 TWSE `T86` / TPEX `3itrade_hedge` 市場級報表，分成外資／投信當日與近期累積四條軌道，不做逐檔法人 request；舊 `TWT38U` / `TWT44U` 只保留相容用途。Phase 1 AVWAP 以獨立 `DAILY_RADAR_AVWAP_PROVIDER_MODE=archive_first` 優先讀官方未還原歸檔；需要至少 60 根有效日 K、同日 final 行情，並拒絕已知歸檔交易日缺口。歸檔不足時，上市 `.TW` 使用 TWSE `STOCK_DAY`，明確 HTTP 403 會停止當次 refresh 的後續 TWSE 請求，改以 FinMind `TaiwanStockPrice` 取得完整所需窗口；上櫃 `.TWO` 仍由 FinMind 補取。每次 refresh 重設拒絕狀態，fallback 保存實際來源及原始 403，不混接不同來源月份。融資主來源即使為 `finmind_only`，成功空回應仍會批次查官方同日信用資格，或既有初上市／初上櫃證據；有效資料優先，來源錯誤或無法證明不適用時仍保留缺口。

Wave 4 的 DR2 讓 Daily Radar 和盤後四碼台股 `/analyze` 優先使用官方還原日線。系統以 `taiwan_daily_bars` 的未還原日線和已生效的官方公司行動即時計算，不改寫歷史行情。事件歸檔未涵蓋整段期間、事件不支援或日線不足時，保留既有備援。盤中報價路徑不變。

借券與融資融券分時刷新，官方整表抓取或解析失敗才依來源設定使用 FinMind，每段都讀同一批 selected symbols，其中 lending / full-margin 會先重用同日 fresh `shared_background_contexts`。使用 yfinance 備援時，對 selected universe 中缺少 final raw row，或 final row 缺少必要且為有限數值的 OHLCV / compatibility indicators、canonical `technical_profile`、`price_history`、資料日期的 symbols 做 batch download；若實際日期落後，僅對落後標的補抓一次不指定固定 end 的 adjusted 日線，計算前仍裁切至原日期窗口。只有通過 candidate/replay 完整度與同日日期檢查的既有 `StockRawData` 才會重用，並在 refresh 後回寫 prepared universe 的技術面 tracks。

台股以 `TAIEX` 作為相對強度基準，另查櫃買官方 `TPEX` 指數並從本地行情計算廣度。Analyze AVWAP read path 可使用 requested date 當日或以前最新 fresh snapshot，但最多回看 7 個 calendar days，超過時回 `phase1_snapshot_stale`。`run-scoring` 不打外部資料源，讀取本地行情、基本面與籌碼證據、AVWAP 快照及已準備的市場背景，並在評分前拒絕空 selected universe、再次確認每個 selected symbol 都有完整 raw row，或有同日且可驗證的歷史不足證據可交由 prefilter 排除；未知缺資料仍阻擋評分；`weekly_major_holders` 維持週頻 GitHub Actions workflow 呼叫 `/internal/daily-radar/chip-context/update` 更新 cache。Phase 2B 起，Daily Radar detail 可顯示 shared background context labels，但 labels 不參與分數或排序。Phase 2C/2D 起，`/analyze` 以 read/reference 方式讀取 shared context；它只作 evidence、caveat 與資料品質 trace，不覆寫 deterministic action 或 Daily Radar ranking。

若 selected-symbol adjusted OHLCV 經一般補抓仍落後，僅對有同日官方 final 行情的標的，先以一次 `auto_adjust=False, repair=False, actions=True` Yahoo 回應驗證還原依據；全部既有歷史 OHLC、當日價格單位、`Adj Close / Close` 及公司行動連續性都須通過，才換算官方當日 OHLC、採官方成交量並追加當日資料。既有歷史值不變。原始依據不足時才嘗試一次 `repair=True`；兩條路徑都失敗則維持缺口。所有 Yahoo 回應先裁切至 requested `run_date`，不使用未來資料。

`technical.source_provenance.repair.adjustment_from_repaired_data` 依實際採用來源記錄：獨立原始回應為 `false`，`repair=True` 回應為 `true`；它不宣稱 yfinance 必然改過因子，也不依賴列級 `Repaired?` 旗標。來源、官方行情與還原因子分別保留於 provenance。

若 `repair=True` 使歷史價格缺值，重用同次已取得的原始回應作歷史核對，不重複抓取。原始回應須涵蓋全部既有日期，原始 OHLC × 還原因子須符合既有歷史，repair 仍有效的歷史價格與 `Adj Close` 也須符合原始來源。任何缺值、改價、重複日期或因子不連續均拒絕；此歷史 fallback 不供應 repair 分支的當日因子。`refresh-ohlcv` 回應及 prepared step 保存 `symbol_diagnostics`，包含 requested／actual 日期、final、缺欄位及逐次恢復階段與原因，成功恢復也保留診斷；nightly artifact 和 repair log 保留診斷。

CI/CD 與排程現況以 `.github/workflows/` 與 `docs/specs/ai-stock-sentinel-architecture-spec.md` 的 workflow 地圖為準。

Radar 的唯讀 readiness 查詢、兩種 validation 完整度及分階段續跑契約見 [完整度與續跑說明](docs/daily-radar-reliability.md)。正式 migration、部署與歷史補修仍分別授權。

---

## 環境需求

- Python 3.14
- 後端依賴使用 `uv` 管理，CI 與 Docker 建置使用 uv 0.13.8
- Node.js 22.23.5（本機與前端 CI 共用 `frontend/.node-version`；前端使用 pnpm 10.34.9）

## 安裝與啟動

```bash
cd backend
uv sync
```

或使用 Makefile：

```bash
cd backend
make install
```

## 環境變數

### 本機開發（backend/.env）

```bash
FINMIND_API_TOKEN="your-finmind-api-token"
FINMIND_MAX_CONCURRENT_REQUESTS="8"
FINMIND_HOLDING_SHARES_PER_ENABLED="false"
CORS_ORIGINS="http://localhost:5173,https://<username>.github.io"
GOOGLE_CLIENT_ID="your_google_client_id"    # Google OAuth 登入用
GOOGLE_CLIENT_SECRET="your_google_client_secret"
GOOGLE_OAUTH_REDIRECT_URIS="http://localhost:5173/login/callback,https://<username>.github.io/<repo>/login/callback"
JWT_SECRET="your_jwt_secret"
DATABASE_URL="postgresql://..."             # 本機可用 SQLite
DAILY_RADAR_INTERNAL_TOKEN="..."            # Daily Radar 內部執行 API 用
DISCORD_WEBHOOK_URL=""  # 選填，後端每日雷達摘要
DAILY_RADAR_BACKGROUND_PROVIDER_MODE="official_first" # finmind_only | official_first | official_only
DAILY_RADAR_LENDING_PROVIDER_MODE="official_first" # 借券單獨覆寫；未設定時沿用背景來源模式
DAILY_RADAR_TW_OHLCV_PROVIDER_MODE="official_first"  # yfinance_only | official_first | official_only
DAILY_RADAR_AVWAP_PROVIDER_MODE="archive_first"    # archive_first | remote_only | official_only
FUNDAMENTAL_PROVIDER_MODE="official_cache_first"             # finmind_only | official_cache_first | official_cache_only
```

> `.env` 不進版控。換電腦時複製 `backend/.env.example` 建立：`cp backend/.env.example backend/.env`

### CI/CD（GitHub Actions）

| 類型     | 名稱                         | 用途                                              |
| -------- | ---------------------------- | ------------------------------------------------- |
| Secret   | `ZEABUR_BACKEND_URL`         | Daily Radar／ETF／基本面 workflow 呼叫的 GCP 後端 URL（保留既有名稱） |
| Secret   | `DAILY_RADAR_API_BASE_URL`   | 一般分析 forward validation 與月度 calibration workflow 呼叫的後端 URL |
| Secret   | `DAILY_RADAR_INTERNAL_TOKEN` | Daily Radar workflow 呼叫內部 API 的 Bearer token |
| Secret   | `CALIBRATION_REPORT_PASSPHRASE` | 月度 production calibration artifact 的 AES-256 對稱加密密碼 |
| Secret | `DISCORD_WEBHOOK_URL` | 選填。供月度校準成功／失敗通知及每日雷達焦點、突破與失效摘要使用。 |
| Secret | `DISCORD_SENTINEL_WEBHOOK_URL` | 選填。盤後通知請求可傳入擁有者專用頻道。 |
| Variable | `VITE_API_URL`               | 前端 build 時注入後端 URL                         |
| Variable | `VITE_GOOGLE_CLIENT_ID`      | 前端 Google OAuth client ID                       |

### 生產環境（Cloud Run 設定與 Secret Manager）

正式部署基準見 `scripts/gcp/production-env.yaml`；敏感值由 Secret Manager 注入，詳細權限及人工 migration gate 見 [正式準備手冊](docs/gcp-production-preparation-runbook.md)。
部署前唯讀 schema 檢查、一次性 job／最小 IAM 設定及獨立 owner migration 見 [正式 schema 與 migration 流程](docs/gcp-schema-migration-runbook.md)。

| 名稱                | 值                                                   |
| ------------------- | ---------------------------------------------------- |
| `FINMIND_API_TOKEN` | FinMind 使用者頁取得的 API token                     |
| `FINMIND_MAX_CONCURRENT_REQUESTS` | 單一 backend process 共用的 FinMind HTTP 並行上限，預設 `8` |
| `FINMIND_HOLDING_SHARES_PER_ENABLED` | 是否啟用 sponsor 限定的持股分級資料，預設 `false` |
| `CORS_ORIGINS`      | `http://localhost:5173,https://<username>.github.io` |
| `GOOGLE_CLIENT_ID`  | Google OAuth client ID                               |
| `GOOGLE_CLIENT_SECRET` | Google OAuth code flow client secret              |
| `GOOGLE_OAUTH_REDIRECT_URIS` | 逗號分隔的 Google OAuth callback 精確 allowlist；應包含 GitHub Pages base path |
| `JWT_SECRET`        | JWT 簽名密鑰                                         |
| `DATABASE_URL`      | PostgreSQL 連線字串                                  |
| `DAILY_RADAR_INTERNAL_TOKEN` | 與 GitHub Actions secret 同一組 token |
| `DAILY_RADAR_BACKGROUND_PROVIDER_MODE` | 正式範本 `official_first`，優先使用官方整表 |
| `DAILY_RADAR_LENDING_PROVIDER_MODE` | 借券來源覆寫；正式部署範本為 `official_first`，融資融券仍沿用背景模式 |
| `DAILY_RADAR_TW_OHLCV_PROVIDER_MODE` | 台股日線正式範本為 `official_first`，未設定時沿用 `yfinance_only` |
| `DAILY_RADAR_AVWAP_PROVIDER_MODE` | AVWAP 未還原行情來源；預設 `archive_first`，獨立於 scoring 日線；`remote_only` 可跳過本地歸檔 |
| `FUNDAMENTAL_PROVIDER_MODE` | 正式範本 `official_cache_first`，先讀本地官方版本庫，歷史不足再補查 |
| `DISCORD_WEBHOOK_URL` | 每日推播選填。後端設定優先，未設定時才使用工作流隨請求傳入的 webhook。 |
| `DISCORD_SENTINEL_OWNER_USER_ID` 或 `DISCORD_SENTINEL_OWNER_EMAIL` | 選填。指定唯一活躍擁有者，ID 優先。未指定或無法識別時略過哨兵通知。 |
| `DISCORD_SENTINEL_WEBHOOK_URL` | 擁有者專用 webhook，後端設定優先於工作流。兩者均未設時，擁有者的警報會另發到原雷達頻道。若該頻道有其他成員，請先設定私人頻道再啟用擁有者。 |

借券只有在官方市場報表成功解析且包含資料日證據時，才將未出現的個股記為零成交；
解析不完整或報表取得失敗會保留缺口／退回 FinMind，不以零代替來源失敗。
AVWAP 官方日 K 使用驗證 TLS 的既有 HTTP 工具，每次月份請求最多兩次嘗試、預設兩個月份併發；
失敗會記錄股票、月份、階段、例外類別與 HTTP 狀態，不記錄回應本文。
同一 provider 與資料截止日可重用成功月份，空回應及新截止日會重新抓取；此快取不跨程序重啟。
EPS 歷史回補仍保存實際觀測時間，後取得的值不會回填為較早 Radar 日期已知。

#### 正式資料庫遷移

早期 Zeabur 的持股與校準資料遷移需要跨版本停寫。目前 GCP 正式 API 以 `DATABASE_MIGRATION_MODE=verify` 啟動，部署前由獨立工作核對版本並執行符合條件的遷移。人工操作與回復程序見[正式 schema 遷移手冊](docs/gcp-schema-migration-runbook.md)。

---

## 使用方式

### 前端儀表板（React + Tailwind）

```bash
cd frontend
pnpm install
pnpm dev
```

預設開啟：`http://localhost:5173`

目前前端已包含：

**新倉分析頁（`/analyze`）**

- 股票代碼輸入框 + 一鍵分析
- 有方向的綜合訊號強度與資料品質提示（含 `cross_validation_note`；`confidence_score` 以 50 為中性基準，badge 分為 `>= 80` 強烈偏多、`60–79` 偏多、`41–59` 中性／混合、`21–40` 偏空、`<= 20` 強烈偏空，並以 `x / 100` 呈現，不借用 `action_plan.conviction_level`，也不使用百分比暗示勝率；`data_confidence < 60` 時仍顯示資料不足百分比）
- 快照資訊（symbol / current_price / volume）
- 技術面、籌碼面與基本面資料卡，以及 rule-based 綜合判讀
- Wave 3 的 `STRATEGY_VERSION = "3.1.0"` 納入處置、注意與除權息預告，沿用 Wave 1 的 `STRATEGY_VERSION = "3.0.0"` 風控欄位。先看 `red_flags` 排雷警示，再看 `position_risk_plan` 的觀察買區、隔日跳空勿追上限（+3.5%）、硬性停損防守價與 1% 風險預算部位上限。單檔最高 25%，一票否決時觀望 0%，盤中暫估須等收盤確認。
- `StockStructureChart` 使用 `lightweight-charts` 顯示最多 120 日的 `technical_indicators.chart_bars`、成交量、MA20／60、新鮮 AVWAP 與攻防價位。舊資料沿用近 10 日 `recent_ohlcv`。
- 可單獨複製客觀資料包，或附上中立提問、反方挑刺 Prompt。`redTeamPrompt.ts` 在原資料包前加上風控問題，只寫入剪貼簿，由使用者選擇是否貼到外部工具。
- 錯誤 banner + loading 狀態

**Daily Radar（`/daily-radar`）**

- 每日觀察候選清單、大盤與櫃買狀態、均線廣度、候選明細和前瞻驗證結果
- 主清單與明細顯示綜合評分 `observation_score`、分類與紅橘色風險標籤。評分用於排序與校準，不代表勝率或交易建議。
- 候選抽屜依既有快照繪製歷史收盤折線，資料足夠時疊加 MA20／60、可用 AVWAP 與支撐壓力線。目前快照只存日期與收盤價。有完整開高低收時才畫日 K，想看日 K 與成交量可從抽屜前往單股完整分析。
- candidate trace 包含 market regime、relative strength 或缺資料原因、scoring/rule version、score breakdown、data dates、replayable evidence、shared background context cache trace 與 background context labels

**Wave 2 釘選哨兵（`/sentinel`）**

- 從個股分析結果、雷達清單或明細一鍵釘選，也可直接輸入 `2330.TW`、`6488.TWO` 等完整代碼。每人最多 20 檔，只記代碼，不記持股。
- 依資料基準日合併顯示跌破 MA20、跌破當日 AVWAP 支撐、法人淨賣超達成交量 5% 和個股排雷紅燈。缺值保留為「—」。`phase1_avwap` 每日刷新納入釘選，新增後可能尚無當日快照。

**主動式 ETF（`/active-etf`）**

- 單日與區間持股變化、相鄰快照差異與跨基金共識

**登入（`/login`）**

- Google OAuth authorization-code 登入流程；redirect 前會保存一次性 `state`，callback 必須比對並消耗後才可交換 code
- Backend 只接受 `GOOGLE_OAUTH_REDIRECT_URIS` 的精確 callback；未設定時才 fallback 到 `CORS_ORIGINS` 中可信 origin 的 `/login/callback` 路徑

### FastAPI 服務

```bash
cd backend
make run-api
```

預設開啟：`http://127.0.0.1:8000`

API lifespan 依 `DATABASE_MIGRATION_MODE` 執行 upgrade 或 verify；GCP 正式固定使用 `verify`，並在部署前以唯讀 job 檢查 schema。獨立 migration 缺少人工確認、逾時或執行失敗時必須中止，API 版本驗證失敗也不得在舊 schema 上提供服務。未指定模式的本機／舊 Zeabur 入口仍使用原本 upgrade 行為。

- `GET /health`
- `POST /analyze` — 新倉策略分析
- `GET /sentinel`、`POST /sentinel`、`DELETE /sentinel/{symbol}` — 登入者本人的釘選清單、新增與移除。舊 `/watchlist`、`/portfolio`、`/analyze/position` 仍回 404。
- `POST /internal/daily-radar/market-session`：以 TWSE `MI_INDEX` 判斷指定 `run_date` 是開市或休市，供正式 workflow 在 scheduled pipeline 與一般手動 step 前做 fail-closed guard；三個明確歷史日期的 maintenance steps 不依賴當日 `market_open`，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-institutional-flows`：歸檔指定交易日 TWSE/TPEX 全市場法人日報；`prepare-universe` 只讀完整 archive，分開建立外資／投信當日與近期累積四條軌道，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/backfill-institutional-flows`：以最多 11 個含首尾 calendar days 的明確範圍回補法人 archive，重用完整日期並修復損壞 snapshot，拒絕未來日期，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/institutional-universe-replay`：唯讀比較四條分法人軌道與 archive-combined legacy proxy；至少 5 個完整市場日才標記可供人工審閱，永不自動修改 live universe 或 scoring，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/prepare-universe`：保存當日 selected universe，正式排程 capped 250 symbols，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-market-bars`：以 TWSE/TPEX 官方整表行情刷新 unadjusted `taiwan_daily_bars`，支援最多 180 個 calendar days 的 bounded backfill；此 archive 供 AVWAP 與基本面季末價格使用，不直接取代 adjusted technical history，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-avwap` / `refresh-lending` / `refresh-full-margin` / `refresh-ohlcv` / `refresh-managed-raw-data` / `refresh-market-context`：分段刷新 Daily Radar 與近期 general 分析標的所需資料；managed refresh 只輸出聚合計數且不阻擋 scoring，皆需 `DAILY_RADAR_INTERNAL_TOKEN`。
- `POST /internal/fundamentals/refresh`：刷新 TWSE/TPEX 官方季報、月營收整表與股利版本庫，允許 dataset-level partial success，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/fundamentals/backfill`：對 managed/specified symbols 做歷史基本面回填；EPS 依序使用 MOPS 官方歷史季資料與 FinMind fallback，股利由 FinMind 回補。每次最多 10 檔；GitHub workflow 每次最多六批，未完成時須用回傳 cursor 續跑，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/run-scoring`：只讀已準備資料並持久化 Daily Radar run/candidates；會要求法人歸檔、lending、full-margin、OHLCV、market context refresh step 完成，AVWAP 缺漏只保留為 optional evidence caveat，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/notify-discord` 依 `run_date` 和市場傳送已發布版本的摘要，需 `DAILY_RADAR_INTERNAL_TOKEN`。詳見[通知契約](docs/specs/backend-api-technical-spec.md#post-internaldaily-radarnotify-discord)。
- `POST /internal/daily-radar/run`：保留一鍵手動相容入口；正式排程使用上述分段 workflow
- `POST /internal/daily-radar/chip-context/update`：更新 shared background context cache，背景資料包含 weekly major holders、lending 與 full margin
- `POST /internal/daily-radar/forward-validation/run`：執行 Daily Radar 成熟 5／10／20／40／60 日候選驗證；`return_basis` 可選 `signal_close`（預設）或 `next_open`，結果依版本分開保存
- `POST /internal/analysis-calibration/forward-validation/run`：執行 final `/analyze` 樣本的成熟 5 / 10 / 20 日驗證
- `POST /internal/daily-radar/rule-review/monthly`：產生 Daily Radar 六個成熟月份 training / holdout 調權報表
- `POST /internal/analysis-calibration/monthly`：產生一般分析 confidence 六個成熟月份 training / holdout 調權報表

Daily Radar due validation 由 `.github/workflows/daily-radar-validation.yml` 在台北時間週二至週六 02:22 驗證、06:52 補修，沿用前一個交易日的排程日期。durable 模式下，Radar 每小時 07 分與 37 分續跑發布及輔助工作，validation 在每小時 22 分與 52 分續跑歷史窗口。平日 16:52 和 17:52 留給 Radar 初版快照與行情歸檔。確認當日開市且上市、上櫃行情均已歸檔後，下一次 validation 續跑就會登記當日到期窗口。凌晨排程沿用同一份工作與進度。到期的舊混合待辦會把原工作與進度交給各自的排程；一般分析由 `.github/workflows/analysis-forward-validation.yml` 每日執行，月報則由 `.github/workflows/monthly-analysis-calibration.yml` 每月執行。一般分析第一版 calibration 只收 `.TW`／`.TWO` 的 final `/analyze` 樣本，統一使用 TW／TAIEX，其他市場分析不寫入台股校準 cohort。

候選池研究結果可在「盤後觀察雷達 → 驗證結果」查看次日開盤報酬、0／0.5／1 個百分點假設成本、下跌幅度與日期區塊可信度。在「模擬報酬與風險」可並列比較純價格持有到期、含現金股息總報酬與觸及防守停損對照。停損模擬使用訊號日支撐價，除息時同步下調，缺少可靠日線或股息日期時保留缺口。獨立的 validation 排程保存兩種口徑，歷史補算不會隨查看自動執行，詳見 [次日開盤候選池研究規格](docs/specs/daily-stock-radar-spec.md#124-次日開盤候選池研究)。

兩軌的歷史收盤口徑共用 feature-neutral `ai_stock_sentinel.calibration.forward_validation` 處理交易窗口、價格正規化、benchmark 完整性與 outcome 計算，各自只提供 feature adapter；月報先以 DB aggregation 選出最近六個 5／10／20 日皆成熟的月份，optimizer 只載入所選月份的 replay / validation 明細，Daily Radar 的當月 rule diagnostics 另以單月 bounded query 載入。自動修改資格要求每個窗口都有足夠 distinct signal／candidate、training 至少 20 個日期 block、holdout 至少 5 個 blocks，且整體與每個入選月份的逐窗口 validated coverage、replay coverage 均達 90%；Daily Radar 涉及排名或 counterfactual 的治理另要求每個交易日／窗口 replay ranking pool 100% 完整。每個 horizon 另有獨立 holdout 非劣性 gate。一般分析與 Daily Radar 都會在 scoring／bootstrap 前檢查整批 replay workload，超限時 fail closed；一般分析只採目前 strategy/config version，且資料庫以 strategy/config version 鎖定同一 market／symbol／日期唯一的 point-in-time sample；validation 的 `signal_date` 與 `benchmark_symbol` 必須和該 sample 完全一致，否則不得計入 watermark 或 optimizer。Daily Radar 缺少 validation result 時明確標記 missing，先決定 Top 20 再接 outcome，並只對 live-score 規則執行同輸入 counterfactual replay；context-only 群組標記為不適用。兩軌報告都只提出建議，不直接變更 live scoring。

Final `/analyze` cache 會保存去識別化的精簡 replay payload；若首次 calibration capture 暫時失敗，後續 final cache hit 會以同一 payload 冪等補寫。舊 cache 沒有正式 replay payload 時維持跳過，不會從輸出猜測輸入。

每月 6 日排程產生並分別保存上月的規則覆核與信心校準報告。登入後到「盤後觀察雷達 → 驗證結果」，展開「月度校準與規則覆核紀錄」，即可按月份查看摘要、複製或下載 Markdown。`GET /daily-radar/calibration/monthly` 只讀取已保存的報告，不會重新計算或修改權重。

GitHub Actions 另保留 30 天的 AES-256 加密備份（artifact），內含兩軌 JSON、Markdown 與 manifest，不會寫入 public issue 或 main branch。可每六個成熟月份再提交給 Codex 做一次人工調權審查。下載後用 `gpg --decrypt --output analysis-calibration.tar.gz <artifact>.tar.gz.gpg` 解密，再以 `tar -xzf analysis-calibration.tar.gz` 展開。
- `GET /daily-radar/latest`：讀取最新 Daily Radar 候選清單
- `GET /daily-radar/{run_date}`：讀取指定日期 Daily Radar 候選清單
- `GET /daily-radar/symbol/{symbol}`：讀取指定標的 Daily Radar 歷史
- `GET/POST /auth/*` — Google OAuth 登入流程

範例：

```bash
curl -X POST http://127.0.0.1:8000/analyze \
	-H "Content-Type: application/json" \
	-H "Authorization: Bearer $TOKEN" \
	-d '{"symbol":"2330.TW"}'
```

### 4) 執行測試

```bash
cd backend
make test
```

---

## 輸出格式

### POST `/analyze`

回傳 JSON 欄位：

| 欄位                       | 說明                                                                                                                                                                                               |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `snapshot`                 | 股票快照（price / volume / recent_closes 等）                                                                                                                                                      |
| `analysis`                 | 已停用的舊 LLM 相容欄位；固定為空字串                                                                                                                                                              |
| `analysis_detail`          | 已停用的舊 LLM 相容欄位；固定為 `null`                                                                                                                                                             |
| `technical_indicators`     | 技術指標顯性輸出：既有均線/量價/通道指標，加上 MA20 5 日斜率、MA60 10 日斜率、MACD 柱體 3 日斜率、ATR%/布林帶寬 60 日分位、波動 regime 與訊號衝突；新增欄位目前只作 evidence，不改分數                                                                               |
| `sentiment_label`          | 已停用的舊消息面相容欄位；固定為 `null`                                                                                                                                                            |
| `institutional_flow_label` | 籌碼面標籤（`institutional_accumulation` / `distribution` / `retail_chasing` / `neutral`）                                                                                                         |
| `cleaned_news`             | 已停用的舊新聞相容欄位；固定為 `null`                                                                                                                                                              |
| `cleaned_news_quality`     | 已停用的舊新聞品質相容欄位；固定為 `null`                                                                                                                                                          |
| `news_display_items`       | 已停用的舊新聞列表相容欄位；固定為空陣列                                                                                                                                                           |
| `action_plan_tag`          | 綜合行動燈號（`opportunity` / `overheated` / `neutral`；rule-based 計算，任一輸入為 null 時降級回 `neutral`）                                                                                      |
| `confidence_score`         | 有方向的訊號強度 0–100（`signal_confidence` 別名；50 中性、低於 50 偏空、高於 50 偏多）                                                                                                             |
| `signal_confidence`        | 有方向的訊號強度分數（多維加權計算；不代表勝率或不分方向的一致性）                                                                                                                                 |
| `data_confidence`          | 資料完整度分數（0 / 50 / 100，依技術面與籌碼面兩個啟用維度是否成功取得計算）                                                                                                                       |
| `cross_validation_note`    | 技術面與籌碼面的交叉驗證備注（rule-based 固定字串）                                                                                                                                                |
| `local_signals` | 依快照日期讀取的基本面、主動式 ETF、籌碼、AVWAP 與同業強弱。無可用證據時為 `null`。 |
| `strategy_type`            | 策略方向（`short_term` / `mid_term` / `defensive_wait`）                                                                                                                                           |
| `entry_zone`               | 建議入場區間（具體價格數值）                                                                                                                                                                       |
| `stop_loss`                | 防守底線（具體停損價位）                                                                                                                                                                           |
| `holding_period`           | 預期持股期間（具體時間窗，如「7-10 交易日」）                                                                                                                                                      |
| `action_plan`              | 戰術行動摘要（`action` / `target_zone` / `defense_line` / `momentum_expectation`；rule-based 計算，資料不足時為 `null`）                                                                           |
| `data_sources`             | 實際成功抓取的資料來源列表（如 `["google-news-rss", "yfinance", "twse-openapi"]`）                                                                                                                 |
| `errors`                   | 錯誤陣列（每項含 `code`、`message`，正常為空陣列）                                                                                                                                                 |


目前分析與研究範圍限台灣上市／上櫃個股：ETF、權證與特別股不進候選、Analyze、資料補抓或 forward validation；舊資料保留但退出目前統計。主動式 ETF 持股追蹤持續提供。next_open 缺價使用通過口徑、日期、重疊價格與企業行動驗證的官方補缺。獨立的 validation 補修涵蓋兩種口徑，未解缺口保留明確失敗與診斷 artifact。
