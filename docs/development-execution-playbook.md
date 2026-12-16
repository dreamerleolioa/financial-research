> 2026-10-02 功能範圍：產品保留個股分析、Daily Radar 與主動式 ETF。關注列表、個人持股、持股診斷與復盤已下線；舊路由導向 `/analyze`，舊 API 回傳 404。歷史資料模型、資料與 Alembic migration 保留，未執行資料刪除。AVWAP／籌碼背景採雷達標的，基本面保留 prepared universe／final raw pool，managed raw data 僅更新近期 general 分析標的。

# AI Stock Sentinel 開發執行手冊（Execution Playbook）

> 版本：v3.0
> 更新日期：2026-06-12
> 定位：本文件是開發節奏、驗證 Gate、文件同步與 release 檢查的操作手冊。功能與 API 的正式事實不放在本文件，請回寫到 `docs/specs/` 對應規格。

---

## 1) Canonical Sources

目前長期架構與功能事實集中在 `docs/specs/`。短期討論、agent 對話或臨時計劃不得取代下列文件。

| 類型 | Canonical 文件 | 更新時機 |
| ---- | -------------- | -------- |
| 架構與模組邊界 | `docs/specs/ai-stock-sentinel-architecture-spec.md` | 後端模組、資料流、DB 表、workflow、shared context 邊界改變時 |
| API contract | `docs/specs/backend-api-technical-spec.md` | request/response schema、endpoint、錯誤碼或 internal API contract 改變時 |
| Daily Radar | `docs/specs/daily-stock-radar-spec.md` | universe、scoring、request budget、shared context、forward validation、rule governance 改變時 |
| 持股診斷與 lifecycle | `docs/specs/ai-stock-sentinel-position-diagnosis-spec.md` | `/analyze/position`、portfolio review、lifecycle review 行為改變時 |
| 自動化 review 與歷史資料 | `docs/specs/ai-stock-sentinel-automation-review-spec.md` | 每日紀錄、cache、history loader、analysis log 行為改變時 |
| Roadmap / release 決策 | `docs/specs/ai-stock-sentinel-execution-roadmap-spec.md` | 階段性需求、release gate、否決決策改變時 |
| 專案入口 | `README.md` | 啟動方式、部署、環境變數、主要功能入口改變時 |
| 主動式 ETF 區間觀察 | `docs/specs/active-etf-period-observation.md` | 區間比較、持股差異與共識口徑改變時 |

維護原則：

- 長期決策回寫對應規格，臨時計畫只記錄執行進度。
- API 欄位的唯一正式 contract 是 `backend-api-technical-spec.md`；其他文件描述語意與邊界，避免複製完整 schema 後漂移。
- Daily Radar 是 deterministic backend workflow，不得在文件中描述成 LLM 選股。
- `shared_background_contexts` 是 evidence/cache，不是 action、ranking、verdict 或 classification 的覆寫來源。

---

## 2) 目前系統基線

| 表面 | 入口 | 開發時必守邊界 |
| ---- | ---- | -------------- |
| 個股分析 | `POST /analyze`、前端 `/analyze` | `local_signals` 僅讀取截至快照日的本地證據，核對畫面與客觀資料包。 |
| 主動式 ETF | `/active-etf` | 分開驗證單日及區間共識，缺少快照時保留缺口。 |
| Daily Radar | `/internal/daily-radar/*`, `GET /daily-radar/*`, frontend `/daily-radar` | 收盤後產生隔日觀察清單；`observation_score` 用於排序、校準與 trace，不是勝率或交易建議 |
| Shared Context | `shared_background_contexts` | 按用途與日期篩選。月營收缺漏不補零，雷達必要的借券與融資融券須通過發布檢查。 |

---

## 3) 開發原則

- 先確認現有 backend/frontend seam，再補功能；不要重做已存在的 entry context、lifecycle review 或 shared context flow。
- 每個變更都要定義 DoD、驗證方式與文件落點。
- 程式、測試、文件同一輪完成；不能只改行為不改 contract。
- 使用 production-like cloud path 設計正式 Daily Radar validation/report flow；本機 fixture 只作單元測試與快速驗證。
- 使用中文使用者文案時，不直接暴露 backend English enum；在 frontend display mapping 或 API readable label 層處理。
- 交通與資料來源安全是 hard boundary；不可用不可驗證 TLS 的資料流通過正式 pipeline。

---

## 4) 任務執行流程

### 4.1 開始前

1. 檢查工作樹狀態，保留使用者既有變更。
   ```bash
   git status --short
   ```
2. 找 canonical 文件與實作 seam。
   ```bash
   rg -n "keyword|endpoint|model|context_type" backend frontend docs/specs
   ```
3. 判斷是否需要同步 API spec、Daily Radar spec、position spec 或 README。

### 4.2 實作中

- 後端優先沿用既有 service/repository/provider/router pattern。
- 前端優先沿用既有 page、lib、type、formatter 與中文 label mapping。
- DB schema 變更需同時更新 SQLAlchemy model、Alembic migration、API contract 與測試。
- Data migration 若與舊版 writer 的寫入契約不相容，必須在 release 文件明列 staged rollout 或 write-quiescence gate；transaction row lock 只保護 migration 執行期間，不能宣稱涵蓋 commit 後仍存活的舊版 instance。
- Shared context 變更需同時檢查 `applicable_consumers`、freshness、replay key、point-in-time 行為與 caveat。

### 4.3 完成前

1. 跑與變更範圍相符的測試。
2. 跑文件與格式基本檢查。
3. 更新 canonical docs。
4. 在交付摘要列出：改了什麼、驗證了什麼、哪些測試未跑。

---

## 5) 驗證矩陣

### 5.1 後端

一般後端變更：

```bash
cd backend
uv run pytest -q
```

聚焦測試範例：

```bash
cd backend
uv run pytest -q tests/test_daily_radar_service.py tests/test_daily_radar_api.py
```

### 5.2 前端

```bash
cd frontend
pnpm build
pnpm lint
```

涉及 UI 行為或 responsive layout 時，還需啟動本機 dev server 並用瀏覽器檢查主要頁面。

```bash
cd frontend
pnpm dev
```

### 5.3 Release Gate

`deploy.yml` 在 PR 與 main push 執行完整後端測試、前端 lint、E2E 與 build；GitHub Pages 部署必須等待 `test-backend` 及 `test-frontend` 成功。`investment-discipline-release-gate.yml` 保留手動精簡檢查，避免 PR 重複執行。

投資紀律、Daily Radar、portfolio lifecycle 或風險語言相關變更，至少跑 release gate 覆蓋面：

```bash
cd backend
uv run pytest -q \
  tests/test_daily_radar_rule_governance.py \
  tests/test_daily_radar_forward_validation.py \
  tests/test_risk_language_copy_guard.py \
  tests/test_investment_discipline_release_gate.py \
  tests/test_compatibility_deprecation_audit.py
```

並跑前端 build：

```bash
cd frontend
pnpm build
```

### 5.4 文件檢查

```bash
git diff --check -- README.md docs/specs docs/development-execution-playbook.md
rg -n 'requirements[.]txt|Rende[r]|Python 3[.]10|Node[.]js 20|docs/plans/202[6]|monthly-rule[-]review' README.md docs/specs
```

維護規格時一併核對 README、文件地圖與相對連結，避免引用已清除的臨時計畫。

---

## 6) Gate 機制

| Gate | 條件 | 必要證據 |
| ---- | ---- | -------- |
| Contract Gate | API 欄位、錯誤碼、DB schema、frontend type 已同步 | backend API tests、frontend type/build、`backend-api-technical-spec.md` |
| Determinism Gate | Daily Radar ranking、score、bucket、risk label 不由 LLM 覆寫 | scoring/service tests、fixture/replay tests |
| Shared Context Gate | shared context 只作 evidence/caveat/data quality，不改 action/ranking/verdict/classification | shared context tests、consumer tests、spec 更新 |
| Portfolio Discipline Gate | entry record、event ledger、lifecycle plan/review 能 point-in-time 回放 | portfolio/lifecycle tests、position spec 更新 |
| Copy Guard Gate | 使用者文案採研究/風險語言，不用命令式買賣語言 | risk language copy tests、frontend build |
| Frontend UX Gate | 已驗收的登入、導覽、空狀態、copy、confirmation、overlay 與 viewport 契約不回歸 | frontend lint、Playwright E2E、frontend build |
| Release Gate | backend release gate tests + frontend lint/E2E/build 通過 | GitHub Actions 或本機等價命令輸出 |

未過 Gate 不進入部署或 PR merge。

---

## 7) Daily Radar Validation 與 Rule Governance

Daily Radar 的正式驗證與 rule review 必須使用 production DB / cloud internal API path，不以本機 fixture 報告作為正式月報。

### 7.1 Forward Validation

內部 API：

```text
POST /internal/daily-radar/forward-validation/run
```

用途：

- 找出 matured candidates。
- 從 production `stock_raw_data` 讀取候選與 benchmark price series。
- 寫入 `daily_radar_forward_validation_results`。
- 產生可回放 report JSON。

本機測試：

```bash
cd backend
uv run pytest -q tests/test_daily_radar_forward_validation.py
```

### 7.2 Monthly Analysis Calibration

內部 API：

```text
POST /internal/daily-radar/rule-review/monthly
POST /internal/analysis-calibration/monthly
```

用途：

- 分別讀取 Daily Radar 與 final `/analyze` production validation results。
- 每月 6 日排程執行時，兩軌各自將摘要、`report_json` 與 `report_markdown` 寫入正式庫 `shared_background_contexts`（#158）。Daily Radar 的 `context_type` 為 `monthly_rule_review`，一般分析為 `monthly_analysis_calibration`。同軌、同市場、同報告月份重跑會更新原紀錄。
- 登入後可透過 `GET /daily-radar/calibration/monthly` 檢視，或以正式庫唯讀角色查詢。讀取端只讀已保存的月報，不重算，也不自動修改權重。
- GitHub Actions 另由 `.github/workflows/monthly-analysis-calibration.yml` 將兩軌報告與 SHA-256 manifest 打包為 AES-256 加密 artifact，備份保留 30 天。
- Daily Radar 成熟窗口由 `.github/workflows/daily-radar.yml` 的 `run-forward-validation` 累積；一般分析由 `.github/workflows/analysis-forward-validation.yml` 累積。Validation failure 不回滾已發布結果，但對應 workflow 會失敗。
- 一般分析 calibration 第一版只收 `.TW` / `.TWO` 的 final `/analyze` 樣本；其他市場不寫入 TW / TAIEX cohort。
- `min_sample_count` 以各窗口 distinct signal / candidate 計算；另固定要求 training 至少 20 個 `run_date` / `record_date` blocks、holdout 至少 5 個 blocks。
- Validated coverage 與 replay coverage 均需整體及逐月達 90%；一般分析 replay coverage 分母只計 optimizer scope 的 `short_term` / `mid_term`，被策略範圍刻意排除的樣本只列 exclusion diagnostics。任一 scope 內月份 replay input 不完整時，candidate eligibility 回 `replay_coverage_below_threshold`。
- Final `/analyze` cache 保存精簡 replay payload；首次 calibration capture 失敗後，後續 final cache hit 會冪等重試。舊 cache 沒有正式 payload 時不得反推。

本機測試：

```bash
cd backend
uv run pytest -q tests/test_daily_radar_rule_governance.py tests/test_analysis_calibration.py
```

### 7.3 月報唯讀巡檢、下鑽驗證與調參冷卻 SOP

#### 步驟 1：檢查水位與缺口

按市場、報告月份與 `context_type` 讀取 `shared_background_contexts` 的 `payload.summary`，確認兩軌是否齊全。再查 `payload.report_json`，從 `completeness_watermarks` 逐月核對成熟度與 `validated_coverage`。逐月回放覆蓋率則查 Radar 的 `replay_coverage.coverage_by_month`、一般分析的 `coverage.coverage_by_month`。分開記錄兩種情況：

- **仍在累積**：升版後同版本樣本未滿 6 個成熟月。記下已成熟月份，繼續累積，不以舊版樣本補足。
- **有待修缺口**：查看 Radar 的 `skip_reasons`、各軌的排除原因及 `baseline_replay_mismatch`（基準回放與原結果不符），追查未完成的驗證、交易日曆、公司行動證據或 replay 欄位缺漏。即使仍在累積，也要列出可修復的缺口。

樣本數低於 `DEFAULT_MIN_SAMPLE_COUNT` 時，不可自動提出強結論。

#### 步驟 2：用唯讀 SQL 下鑽驗證

月報符合下列任一條件時，必須以正式庫唯讀角色執行 SQL 下鑽，核對底層樣本，不得只看匯總表改碼。

- 個別規則（`rule_recommendations`）的建議為 `review_for_demotion_or_context_only`。
- 反事實消融群組（`ablation_summary`）的建議為 `review_group_removal`。
- 群組內任一 bucket（`bucket_impacts`）的消融建議為 `review_group_removal_for_bucket`。
- 任一候選參數（`candidate_configs`）達到 `auto_change_eligible = true`。

Daily Radar 依月報項目決定下鑽月份。個別規則與共現統計（`rule_recommendations`、`co_occurrence_summary`）只查報告當月。反事實消融（`ablation_summary`，含 `bucket_impacts`）與權重候選回放（`candidate_configs`）只查 `cohort.selected_months` 所列月份。

在指定市場與月份內，依 `public_run_predicate()` 篩選 `daily_radar_runs`。只保留 `status IN ('completed', 'stale_data')` 的批次，且只要同市場同一 `run_date` 的任一原始紀錄為 `status = 'invalidated'`，就排除該市場整日的所有批次。篩選後才按 `run_date` 分組，依 `created_at DESC, id DESC` 取每日最新一筆公開批次。較新的 `failed` 批次不會取代當日較早的公開批次。

從選出的公開批次循 `run_id` 連到 `daily_radar_candidates`，再循 `candidate_id` 連到 `daily_radar_forward_validation_results`。按驗證版本與窗口分組，核對四個維度：

| 維度 | 核對方式 |
| ---- | -------- |
| 雙報酬口徑 | 配對同一候選、同一窗口的訊號日收盤價（`signal_close`）與次一交易日開盤價（`next_open`）報酬，檢查規則貢獻方向是否一致。缺一側時另列缺口。 |
| 突破診斷 | 只取首次觀察的 `observation_diagnostic`，比較突破確認（`confirmed`）與失效（`invalidated`）比例及等待期最大不利變動（MAE），排除重複觀察。 |
| 日期集中度 | 按 `run_date` 分區塊，對照各日貢獻的中位數與整體結果，檢查移除少數極端行情日後結論是否反轉。 |
| 漏選對照 | 將入選樣本與同日、同窗口的 `shadow_cohort = 'comparable'` 未入選樣本相比，排除只供資格稽核的 `eligibility_audit`。 |

一般分析以 `sample_id` 關聯 `analysis_calibration_samples` 與 `analysis_forward_validation_results`，按 `record_date` 區塊與窗口核對信心分數和結果的相關性。Radar 專屬維度標為不適用。

#### 步驟 3：依 6 個月冷卻紀律分類裁決

Daily Radar 候選快照的版本必須與當前 `SCORING_VERSION`、`RULE_VERSION`、`SCORING_CONFIG_VERSION` 完全一致，基準設定也須與 `ScoringConfig().to_dict()` 完全相符。一般分析樣本須符合當前 `STRATEGY_VERSION` 與 `CONFIDENCE_CONFIG_VERSION`。

上述任一版號升級，對應軌的舊樣本即失去 replay 資格，須重新累積同版本的 6 個成熟月（replay cohort）。前 5 個月用於訓練（training），最後 1 個月留作獨立驗證（holdout）。月報列滿 6 個月份仍須核對實際可回放的樣本。

- **A 類｜資料流程、覆蓋率或 replay 缺口修復**。不改評分、排名、基準設定或策略相關版號，保留既有 cohort，核准後當月即可修復。
- **B 類｜跨月顯著負貢獻規則降級**。僅限跨多月顯著負貢獻，且雙報酬口徑與突破診斷一致惡化的規則。提案須並列降為 `context_only`（只提供背景、不參與評分）可降低的風險，以及升版後重新累積 6 個成熟月的代價。經人工明確核准才可降級。
- **C 類｜常規權重與信心加分調優**。累積期內不微調。集滿 6 個成熟月、樣本數與日期區塊數符合第 7.2 節、兩種覆蓋率達標，且 Radar 排名候選池完整（`ranking_pool_complete = true`）時，逐一核對 `candidate_configs`，僅可為 `auto_change_eligible = true` 的候選參數提案。核准後依第 8 節升版。

C 類須確認 training 按日期區塊重抽樣（block bootstrap）的改善量為正，且 95% 信賴區間下限不小於 0。holdout 的 5、10、20 日窗口須逐一通過非劣門檻。Radar 檢查超額報酬與下行風險（downside），一般分析檢查信心分數與結果的相關性。

#### 步驟 4：人工核准與驗證

提案分列已驗證的 DB 證據、下鑽推論與未驗證項目、A/B/C 分類、版號變動及對 cohort 與快取失效的影響。達標只代表可提案，人工明確核准後才可修改程式並同步對應的 `docs/specs/` 規格。

調整 scoring/rule 須保留前後版本、驗證證據（validation evidence）與月報裁決理由（monthly review rationale）。維持 historical replay 的 point-in-time 語意，只使用當時可取得的資料。依第 8 節核對版號與快取失效行為，並通過第 5.3 節 Release Gate。

---

## 8) 策略版本與快取失效 SOP

### 8.1 觸發條件

| 變更類型 | 版次 | 範例 |
| -------- | ---- | ---- |
| docstring、log、非邏輯重構 | PATCH | `1.0.0 -> 1.0.1` |
| confidence 常數、risk language 模板、copy allowlist、輕量 rule threshold | MINOR | `1.0.0 -> 1.1.0` |
| scoring 核心邏輯、strategy/risk classification、Daily Radar bucket/ranking 規則 | MAJOR | `1.0.0 -> 2.0.0` |

LLM prompt 修改不屬於 strategy version；需用 prompt hash 或對應 prompt/version trace 追蹤。

### 8.2 操作步驟

1. 判斷版次。
2. 修改 `backend/src/ai_stock_sentinel/config.py` 的 `STRATEGY_VERSION`。
3. 跑相關後端測試與 release gate。
4. 確認 `StockAnalysisCache` 版本失效行為仍正確。
5. 若影響 Daily Radar，跑 forward validation / rule governance 相關測試。
6. 更新 `backend-api-technical-spec.md`、`daily-stock-radar-spec.md` 或 roadmap 決策。

---

## 9) Checkpoint 模板

- 日期：
- 本輪目標：
- 變更範圍：
- Canonical docs 更新：
- 後端驗證：
- 前端驗證：
- Release gate / skipped reason：
- DB / migration 影響：
- Shared context 影響：
- 風險與後續：

---

## 10) 文件維護規範

- 完成 API 變更時，同步 `backend-api-technical-spec.md`。
- 完成 Daily Radar scoring、validation、rule review 或 shared context 變更時，同步 `daily-stock-radar-spec.md`。
- 完成 portfolio、entry record、position event、trade review 或 lifecycle review 變更時，同步 `ai-stock-sentinel-position-diagnosis-spec.md`。
- 完成架構邊界、資料流、DB 表、workflow 變更時，同步 `ai-stock-sentinel-architecture-spec.md`。
- 完成啟動方式、環境變數、部署或主要入口變更時，同步 `README.md`。
- 文件不能只描述期望狀態；若功能尚未落地，必須標為 future / proposed，並寫清楚不影響目前 production path。
