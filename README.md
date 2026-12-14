# financial-research

AI Stock Sentinel 是一套個股研究與投資紀律輔助系統。後端以 Python / FastAPI / LangGraph / SQLAlchemy 建立可回放的確定性資料與分析流程，前端以 React / Vite / Tailwind 呈現個股分析、Daily Radar 與主動式 ETF 盤後觀察清單。線上產品不呼叫外部 LLM；需要延伸判讀時，可由使用者複製結構化摘要到自己選擇的對話工具。

## 核心分析維度 (Core Analysis Dimensions)

為了達成「理性偵察」的目標，系統將針對每一標的進行三維數據掃描：

| 維度       | 追蹤指標                                  | 系統判讀重點                                        |
| ---------- | ----------------------------------------- | -------------------------------------------------- |
| **技術面** | MA5/20/60、均線斜率、MACD 動能斜率、ATR/布林波動分位、量價與支撐壓力 | 同時判斷位階、趨勢是否加速、波動 regime 與訊號衝突 |
| **籌碼面** | 三大法人買賣超、融資餘額                  | 追蹤聰明錢流向，判斷籌碼是集中於大戶還是分散至散戶 |
| **基本面** | 本益比區間、歷史估值帶                    | 判斷當前股價相對估值位階，識別高估或低估區間       |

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
- 後端自學導覽：`docs/backend-self-study-guide.md`
- GCP 正式入口、main CI/CD、驗收與歷史補跑狀態：[切換操作](docs/gcp-cutover-runbook.md)（已切至 GCP；Zeabur 資源退役另行確認）
- Google 帳號白名單、無須發版的名單維護與基本監測：[存取操作](docs/auth-access-runbook.md)（首次發布須先 migration、初始化名單，再部署）
- GCP 測試副本驗收與重建參考：[搬遷手冊](docs/gcp-test-migration-runbook.md)（測試專用資源已清除）

## 目前架構摘要

> 2026-10-02 功能範圍：產品保留個股分析、Daily Radar 與主動式 ETF。關注列表、個人持股、持股診斷與復盤已下線；舊路由導向 `/analyze`，舊 API 回傳 404。歷史資料模型、資料與 Alembic migration 保留，未執行資料刪除。AVWAP／籌碼背景採雷達標的，基本面保留 prepared universe／final raw pool，managed raw data 僅更新近期 general 分析標的。


- `/analyze`：單股新倉研究流程，使用 LangGraph 串接 yfinance、法人籌碼與基本面 provider，由 Python rule-based code 產生技術指標、風險語言、行動 trace 與信心分數，不呼叫外部模型。
- `/daily-radar`：盤後觀察雷達，內部 workflow 產生 multi-track universe、刷新試驗版 Daily AVWAP evidence snapshot、歸檔官方未還原市場行情，並以 adjusted selected-symbol OHLCV 執行 deterministic Stage 1/2 scoring；官方 unadjusted archive 不直接取代 adjusted technical history。流程保存 run、candidate、score breakdown、replayable evidence 與 forward validation 結果。
- `/active-etf`：主動式股票 ETF 每日持股追蹤。MoneyDJ 全部持股頁是唯一持股來源，有資料就保存並發布相鄰快照變化與跨基金共識；缺少當日資料的基金明確標示未更新。既有官方驗證欄位與歷史觀測只為資料庫相容與稽核保留，不再抓取、讀取或顯示，也不進入 Daily Radar 或任何評分。
- `phase1_avwap`：試驗版 Daily AVWAP 觀察層，針對 Daily Radar selected candidates 與本次明確指定標的建立日頻市場 snapshot。Snapshot 保存 market bars、generic anchors 與 data quality；Analyze 與 Daily Radar 只讀投影，不改變 scoring。
- `shared_background_contexts`：共用背景脈絡 cache，保存 weekly major holders、lending、full margin 等背景資料。`official_first` 模式下，融資融券與借券優先使用 TWSE/TPEX 官方整表資料，只有 dataset 失敗才退回 FinMind；各 consumer 仍只以 read/reference 方式使用。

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
		monthly-analysis-calibration.yml   # 雙軌月度 calibration artifact
		investment-discipline-release-gate.yml
docs/
	backend-self-study-guide.md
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

Daily Radar 另有 GitHub Actions workflow，可手動執行或於台灣市場交易日收盤後排程執行。正式 workflow 會分段 POST 到 `${ZEABUR_BACKEND_URL}/internal/daily-radar/*`，用 `DAILY_RADAR_INTERNAL_TOKEN` 做內部 API 驗證，且每個 step 都由 workflow 明確帶入 `run_date`。Scheduled run 會用 GitHub Actions run API 讀取該次 workflow run 不變的原始 `created_at`，再回推 `github.event.schedule` 對應的 UTC cron slot；因此 runner 延遲、跨過台灣午夜或對舊 run 按 Re-run 都會保留原本 intended trading date。手動執行可指定 `run_date`，未指定時則固定使用該 workflow run 首次建立當下的台北日期，Re-run 不會改日。一般下游 job 啟動前，workflow 先呼叫 `POST /internal/daily-radar/market-session`，以 TWSE `MI_INDEX` 確認該 `run_date` 是否開市；週末、國定假日或颱風停市會讓 scheduled pipeline 正常 skip，provider 失敗或回應無法判斷則 fail closed，不會被誤當成休市。明確日期範圍的 `refresh-market-bars`、`backfill-institutional-flows` 與唯讀 `replay-institutional-universe` 是手動 maintenance exceptions，不依賴目前 `run_date` 的 `market_open`。台灣時間 17:30 `refresh-institutional-flows` 歸檔 TWSE/TPEX 全市場法人日報；17:45 `refresh-market-bars` 寫入 TWSE/TPEX 官方整表 OHLCV；18:00 `prepare-universe` 從 archive 分開建立外資當日、投信當日、外資近期累積、投信近期累積四條軌道並保存 capped 250 selected symbols；19:00 `refresh-avwap`；20:00 `refresh-lending`；21:30 `refresh-full-margin`；22:30 `refresh-ohlcv`；接續 `refresh-managed-raw-data` 補齊 近期 general 分析標的的 final raw rows；23:30 `refresh-market-context`；隔日 00:30 `run-scoring` 仍對同一個 intended trading date 做 scoring，只讀 DB cache/snapshot 並持久化 Daily Radar candidates。`refresh-managed-raw-data`不改 prepared selected symbols、universe tracks 或 canonical candidates，也不屬於 scoring required steps；`run-scoring` 要求 `refresh-institutional-flows`、`refresh-lending`、`refresh-full-margin`、`refresh-ohlcv`、`refresh-market-context` 完成。`refresh-avwap` 是 optional evidence step，失敗時 candidate detail 仍保留 `phase1_avwap_context.freshness` 與 `missing_reason`，不阻塞雷達發佈。另有台灣時間週二至週六 07:00 的補修排程，會對前一個 intended trading date 依序補修 `refresh-full-margin`、`refresh-ohlcv` 與 `refresh-avwap`，full margin 與 OHLCV 完成後才重跑 `run-scoring`；無論前段是否成功都繼續補齊 `refresh-managed-raw-data`，再彙整補修結果。任何補修仍不完整都會讓 repair monitor 失敗，避免近期分析的缺口被靜默忽略。

2026-10-20：Codex 晨間 AI 報告資料準備流程已退役。22:30 改由 `refresh-raw-data` 依序執行 OHLCV → managed raw data；不再執行 AI pool 基本面預補與 evidence 完整度檢查。Daily Radar scoring、07:00 repair 及兩種 forward validation 保留；歷史資料與 migration 不刪除。10/15 當時的原始結果仍見 [事後說明](docs/daily-radar-2026-10-15-posthoc-fundamentals.md)。

基本面另由 `.github/workflows/fundamental-data.yml` 於台灣時間週一至週五 07:15 刷新官方快照，再以 bounded backfill 補查目前雷達與最近 30 天 general 分析標的。TWSE/TPEX 財報與股利以 payload hash 版本化保存；歷史 EPS 缺漏時每批最多 10 檔，先查 MOPS 官方歷史季 EPS，失敗或歷史仍不足才降級 FinMind 財報，股利歷史仍由 FinMind 回補。每輪最多六次請求，跨 workflow 只依 server-owned `backfill_after_symbol` 與 `backfill_job_id` 有界續跑。舊 maintenance 工作可完成凍結的股票快照；不再由舊 AI 資料池建立新工作。

Daily Radar 的 live 資料載入有 request budget：法人 universe 只讀已歸檔的 TWSE `T86` / TPEX `3itrade_hedge` 市場級報表，分成外資／投信當日與近期累積四條軌道，不做逐檔法人 request；舊 `TWT38U` / `TWT44U` 只保留相容用途。Phase 1 AVWAP 以獨立 `DAILY_RADAR_AVWAP_PROVIDER_MODE=archive_first` 優先讀官方未還原歸檔；需要至少 60 根有效日 K、同日 final 行情，並拒絕已知歸檔交易日缺口。歸檔不足時，上市 `.TW` 使用 TWSE `STOCK_DAY`，明確 HTTP 403 會停止當次 refresh 的後續 TWSE 請求，改以 FinMind `TaiwanStockPrice` 取得完整所需窗口；上櫃 `.TWO` 仍由 FinMind 補取。每次 refresh 重設拒絕狀態，fallback 保存實際來源及原始 403，不混接不同來源月份。融資主來源即使為 `finmind_only`，成功空回應仍會批次查官方同日信用資格，或既有初上市／初上櫃證據；有效資料優先，來源錯誤或無法證明不適用時仍保留缺口。FinMind `TaiwanStockSecuritiesLending`、`TaiwanStockMarginPurchaseShortSale` 分成不同小時刷新，每段都讀同一批 selected symbols，其中 lending / full-margin 會先重用同日 fresh `shared_background_contexts`；yfinance 對 selected universe 中缺少 final raw row，或 final row 缺少必要且為有限數值的 OHLCV / compatibility indicators、canonical `technical_profile`、`price_history`、資料日期的 symbols 做 batch download；若實際日期落後，僅對落後標的補抓一次不指定固定 end 的 adjusted 日線，計算前仍裁切至原日期窗口。只有通過 candidate/replay 完整度與同日日期檢查的既有 `StockRawData` 才會重用，並在 refresh 後回寫 prepared universe 的技術面 tracks；market index 只抓固定 benchmark（TW: `TAIEX` / `^TWII`，US: `SPX` / `^GSPC`）。Analyze AVWAP read path 可使用 requested date 當日或以前最新 fresh snapshot，但最多回看 7 個 calendar days，超過時回 `phase1_snapshot_stale`。`run-scoring` 不打外部資料源，只讀 `daily_radar_prepared_runs`、`phase1_avwap_snapshots`、`shared_background_contexts`、`stock_raw_data` 與 prepared market context，並在評分前拒絕空 selected universe、再次確認每個 selected symbol 都有完整 raw row，或有同日且可驗證的歷史不足證據可交由 prefilter 排除；未知缺資料仍阻擋評分；`weekly_major_holders` 維持週頻 GitHub Actions workflow 呼叫 `/internal/daily-radar/chip-context/update` 更新 cache。Phase 2B 起，Daily Radar detail 可顯示 shared background context labels，但 labels 不參與分數或排序。Phase 2C/2D 起，`/analyze` 以 read/reference 方式讀取 shared context；它只作 evidence、caveat 與資料品質 trace，不覆寫 deterministic action 或 Daily Radar ranking。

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
DAILY_RADAR_BACKGROUND_PROVIDER_MODE="finmind_only" # finmind_only | official_first | official_only
DAILY_RADAR_LENDING_PROVIDER_MODE="official_first" # 借券單獨覆寫；未設定時沿用背景來源模式
DAILY_RADAR_TW_OHLCV_PROVIDER_MODE="yfinance_only"  # yfinance_only | official_first | official_only
DAILY_RADAR_AVWAP_PROVIDER_MODE="archive_first"    # archive_first | remote_only | official_only
FUNDAMENTAL_PROVIDER_MODE="finmind_only"             # finmind_only | official_cache_first | official_cache_only
```

> `.env` 不進版控。換電腦時複製 `backend/.env.example` 建立：`cp backend/.env.example backend/.env`

### CI/CD（GitHub Actions）

| 類型     | 名稱                         | 用途                                              |
| -------- | ---------------------------- | ------------------------------------------------- |
| Secret   | `ZEABUR_BACKEND_URL`         | Daily Radar／ETF／基本面 workflow 呼叫的 GCP 後端 URL（保留既有名稱） |
| Secret   | `DAILY_RADAR_API_BASE_URL`   | 一般分析 forward validation 與月度 calibration workflow 呼叫的後端 URL |
| Secret   | `DAILY_RADAR_INTERNAL_TOKEN` | Daily Radar workflow 呼叫內部 API 的 Bearer token |
| Secret   | `CALIBRATION_REPORT_PASSPHRASE` | 月度 production calibration artifact 的 AES-256 對稱加密密碼 |
| Secret   | `DISCORD_WEBHOOK_URL`        | 可選。月度 calibration workflow 成功或失敗時發送 Discord 純文字提醒，未設定時略過推播 |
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
| `DAILY_RADAR_BACKGROUND_PROVIDER_MODE` | 籌碼背景來源模式；部署初始值 `finmind_only` |
| `DAILY_RADAR_LENDING_PROVIDER_MODE` | 借券來源覆寫；正式部署範本為 `official_first`，融資融券仍沿用背景模式 |
| `DAILY_RADAR_TW_OHLCV_PROVIDER_MODE` | 台股日線來源模式；部署初始值 `yfinance_only` |
| `DAILY_RADAR_AVWAP_PROVIDER_MODE` | AVWAP 未還原行情來源；預設 `archive_first`，獨立於 scoring 日線；`remote_only` 可跳過本地歸檔 |
| `FUNDAMENTAL_PROVIDER_MODE` | 基本面來源模式；部署初始值 `finmind_only` |

借券只有在官方市場報表成功解析且包含資料日證據時，才將未出現的個股記為零成交；
解析不完整或報表取得失敗會保留缺口／退回 FinMind，不以零代替來源失敗。
AVWAP 官方日 K 使用驗證 TLS 的既有 HTTP 工具，每次月份請求最多兩次嘗試、預設兩個月份併發；
失敗會記錄股票、月份、階段、例外類別與 HTTP 狀態，不記錄回應本文。
同一 provider 與資料截止日可重用成功月份，空回應及新截止日會重新抓取；此快取不跨程序重啟。
EPS 歷史回補仍保存實際觀測時間，後取得的值不會回填為較早 Radar 日期已知。

#### Data migration 部署門檻

`1b2c3d4e5f6a_repair_synthetic_split_ledger_quantity` 會修正既有 portfolio/event facts；`2c3d4e5f6a7b_align_calibration_sample_identity` 會鎖定並 canonicalize calibration samples/results。這一版不可讓任何舊版 backend、`/analyze` capture、forward-validation 或 portfolio writer 與 migration 做 rolling overlap。

以下保留該版 Zeabur 的部署門檻；目前 GCP 正式環境使用獨立 owner migration，不在 API startup 執行 upgrade，操作順序以 [正式 schema 與 migration 流程](docs/gcp-schema-migration-runbook.md) 為準。

該版 Zeabur 部署時必須依序執行：

1. 進入 maintenance mode 並停止所有舊版 backend instances；只封鎖 portfolio writes 不足以保護 calibration migration。
2. 建立可還原的 migration 前資料庫備份，先盤點 calibration tables 的 row count、duplicate identity 數量與可接受維護窗口，確認後暫時設定 `CALIBRATION_MIGRATION_BACKUP_CONFIRMED=2c3d4e5f6a7b`。`2c3d4e5f6a7b` 會刪除非 canonical 的歷史 calibration duplicates，缺少此精確確認值時 migration 會中止；它也刻意禁止 Alembic downgrade，需要回退時必須還原備份。
3. 部署新版；`backend/zbpack.json` 的 production start command 會先執行 `uv run alembic upgrade head`，再以 `uv run alembic current --check-heads` 確認目前 DB 已套用所有 head。Calibration migration 的 exclusive lock 最多等待 10 秒，整個 migration statement 最多執行 5 分鐘，任一逾時都會 fail closed；應先找出並結束阻塞 transaction 或重新評估資料規模，再重新部署，不得移除 timeout 或繞過 migration。任一步驟失敗都不得啟動 Uvicorn；本次輸出應為 `2c3d4e5f6a7b (head)`。確認 migration 完成後即可移除一次性 confirmation variable，後續啟動不會再次執行已套用的 revision。
4. 啟動新版 backend，確認所有舊版 instances 已退出後，再重新開放 API traffic 與背景 calibration workflows。

Portfolio migration 的 compare-and-lock 與 calibration migration 的 exclusive table lock 只保護各自 DB transaction 內的競態，不能取代上述跨版本 write quiescence。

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
- 戰術行動 Action Plan（策略方向 / 入場區間 / 停損 / 持股期間；含 `action_plan_tag` 燈號 badge：🟢 機會 / 🔴 過熱 / 🔵 中性）
- 錯誤 banner + loading 狀態

**Daily Radar（`/daily-radar`）**

- 每日觀察候選清單
- bucket、觀察等級、風險標籤與規則命中原因；`observation_score` 只作內部排序、校準與 advanced trace，不代表勝率或交易建議
- candidate trace 包含 market regime、relative strength 或缺資料原因、scoring/rule version、score breakdown、data dates、replayable evidence、shared background context cache trace 與 background context labels

**主動式 ETF（`/active-etf`）**

- 每日公開持股、相鄰快照差異與跨基金共同變化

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
- `POST /analyze/position` — 持股操作建議
- `POST /internal/daily-radar/market-session`：以 TWSE `MI_INDEX` 判斷指定 `run_date` 是開市或休市，供正式 workflow 在 scheduled pipeline 與一般手動 step 前做 fail-closed guard；三個明確歷史日期的 maintenance steps 不依賴當日 `market_open`，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-institutional-flows`：歸檔指定交易日 TWSE/TPEX 全市場法人日報；`prepare-universe` 只讀完整 archive，分開建立外資／投信當日與近期累積四條軌道，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/backfill-institutional-flows`：以最多 11 個含首尾 calendar days 的明確範圍回補法人 archive，重用完整日期並修復損壞 snapshot，拒絕未來日期，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/institutional-universe-replay`：唯讀比較四條分法人軌道與 archive-combined legacy proxy；至少 5 個完整市場日才標記可供人工審閱，永不自動修改 live universe 或 scoring，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/prepare-universe`：保存當日 selected universe，正式排程 capped 250 symbols，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-market-bars`：以 TWSE/TPEX 官方整表行情刷新 unadjusted `taiwan_daily_bars`，支援最多 180 個 calendar days 的 bounded backfill；此 archive 供 AVWAP 與基本面季末價格使用，不直接取代 adjusted technical history，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/refresh-avwap` / `refresh-lending` / `refresh-full-margin` / `refresh-ohlcv` / `refresh-managed-raw-data` / `refresh-market-context`：分段刷新 Daily Radar 與近期 general 分析標的所需資料；managed refresh 只輸出聚合計數且不阻擋 scoring，皆需 `DAILY_RADAR_INTERNAL_TOKEN`。
- `POST /internal/fundamentals/refresh`：刷新 TWSE/TPEX 官方財報與股利版本庫，允許 dataset-level partial success，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/fundamentals/backfill`：對 managed/specified symbols 做歷史基本面回填；EPS 依序使用 MOPS 官方歷史季資料與 FinMind fallback，股利由 FinMind 回補。每次最多 10 檔；GitHub workflow 每次最多六批，未完成時須用回傳 cursor 續跑，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/run-scoring`：只讀已準備資料並持久化 Daily Radar run/candidates；會要求 lending、full-margin、OHLCV、market context refresh step 完成，AVWAP 缺漏只保留為 optional evidence caveat，需 `DAILY_RADAR_INTERNAL_TOKEN`
- `POST /internal/daily-radar/run`：保留一鍵手動相容入口；正式排程使用上述分段 workflow
- `POST /internal/daily-radar/chip-context/update`：更新 shared background context cache，背景資料包含 weekly major holders、lending 與 full margin
- `POST /internal/daily-radar/forward-validation/run`：執行 Daily Radar 成熟 5／10／20／40／60 日候選驗證；`return_basis` 可選 `signal_close`（預設）或 `next_open`，結果依版本分開保存
- `POST /internal/analysis-calibration/forward-validation/run`：執行 final `/analyze` 樣本的成熟 5 / 10 / 20 日驗證
- `POST /internal/daily-radar/rule-review/monthly`：產生 Daily Radar 六個成熟月份 training / holdout 調權報表
- `POST /internal/analysis-calibration/monthly`：產生一般分析 confidence 六個成熟月份 training / holdout 調權報表

Daily Radar due validation 由 `.github/workflows/daily-radar-validation.yml` 在台北時間週二至週六 02:15 驗證、06:45 補修，沿用前一個交易日的排程日期。durable 模式下，Radar 每小時整點與半點續跑發布及輔助工作，validation 在 15 分與 45 分續跑歷史窗口，平日 17:45 留給行情歸檔。確認當日開市且上市、上櫃行情均已歸檔後，下一次 validation 續跑就會登記當日到期窗口。凌晨排程沿用同一份工作與進度。到期的舊混合待辦會把原工作與進度交給各自的排程；一般分析由 `.github/workflows/analysis-forward-validation.yml` 每日執行，月報則由 `.github/workflows/monthly-analysis-calibration.yml` 每月執行。一般分析第一版 calibration 只收 `.TW`／`.TWO` 的 final `/analyze` 樣本，統一使用 TW／TAIEX，其他市場分析不寫入台股校準 cohort。

候選池研究結果可在「盤後觀察雷達 → 驗證結果」查看次日開盤報酬、0／0.5／1 個百分點假設成本、下跌幅度與日期區塊可信度。新口徑不含股息，僅供候選研究；舊結果保留。獨立的 validation 排程保存兩種口徑，歷史補算不會隨查看自動執行，詳見 [次日開盤候選池研究規格](docs/specs/daily-stock-radar-spec.md#124-次日開盤候選池研究)。

兩軌的歷史收盤口徑共用 feature-neutral `ai_stock_sentinel.calibration.forward_validation` 處理交易窗口、價格正規化、benchmark 完整性與 outcome 計算，各自只提供 feature adapter；月報先以 DB aggregation 選出最近六個 5／10／20 日皆成熟的月份，optimizer 只載入所選月份的 replay / validation 明細，Daily Radar 的當月 rule diagnostics 另以單月 bounded query 載入。自動修改資格要求每個窗口都有足夠 distinct signal／candidate、training 至少 20 個日期 block、holdout 至少 5 個 blocks，且整體與每個入選月份的逐窗口 validated coverage、replay coverage 均達 90%；Daily Radar 涉及排名或 counterfactual 的治理另要求每個交易日／窗口 replay ranking pool 100% 完整。每個 horizon 另有獨立 holdout 非劣性 gate。一般分析與 Daily Radar 都會在 scoring／bootstrap 前檢查整批 replay workload，超限時 fail closed；一般分析只採目前 strategy/config version，且資料庫以 strategy/config version 鎖定同一 market／symbol／日期唯一的 point-in-time sample；validation 的 `signal_date` 與 `benchmark_symbol` 必須和該 sample 完全一致，否則不得計入 watermark 或 optimizer。Daily Radar 缺少 validation result 時明確標記 missing，先決定 Top 20 再接 outcome，並只對 live-score 規則執行同輸入 counterfactual replay；context-only 群組標記為不適用。兩軌報告都只提出建議，不直接變更 live scoring。

Final `/analyze` cache 會保存去識別化的精簡 replay payload；若首次 calibration capture 暫時失敗，後續 final cache hit 會以同一 payload 冪等補寫。舊 cache 沒有正式 replay payload 時維持跳過，不會從輸出猜測輸入。

月報只上傳 AES-256 加密的 Actions artifact，內含兩軌 JSON、Markdown Actions 與 manifest；不會寫入 public issue 或 main branch，也不會直接修改權重。Artifact 只保留 30 天，因此每月產生後需在到期前下載並自行保存；可每六個成熟月份再提交給 Codex 做一次人工調權審查。下載後用 `gpg --decrypt --output analysis-calibration.tar.gz <artifact>.tar.gz.gpg` 解密，再以 `tar -xzf analysis-calibration.tar.gz` 展開。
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
| `strategy_type`            | 策略方向（`short_term` / `mid_term` / `defensive_wait`）                                                                                                                                           |
| `entry_zone`               | 建議入場區間（具體價格數值）                                                                                                                                                                       |
| `stop_loss`                | 防守底線（具體停損價位）                                                                                                                                                                           |
| `holding_period`           | 預期持股期間（具體時間窗，如「7-10 交易日」）                                                                                                                                                      |
| `action_plan`              | 戰術行動摘要（`action` / `target_zone` / `defense_line` / `momentum_expectation`；rule-based 計算，資料不足時為 `null`）                                                                           |
| `data_sources`             | 實際成功抓取的資料來源列表（如 `["google-news-rss", "yfinance", "twse-openapi"]`）                                                                                                                 |
| `errors`                   | 錯誤陣列（每項含 `code`、`message`，正常為空陣列）                                                                                                                                                 |


目前分析與研究範圍限台灣上市／上櫃個股：ETF、權證與特別股不進候選、Analyze、資料補抓或 forward validation；舊資料保留但退出目前統計。主動式 ETF 持股追蹤持續提供。next_open 缺價使用通過口徑、日期、重疊價格與企業行動驗證的官方補缺。獨立的 validation 補修涵蓋兩種口徑，未解缺口保留明確失敗與診斷 artifact。
