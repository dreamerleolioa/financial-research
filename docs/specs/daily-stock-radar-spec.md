# Daily Stock Radar MVP 規格

> 類型：長期產品介面規格
> 日期：2026-12-15
> 狀態：Draft v0.1
> 定位：每日收盤後產生隔日觀察清單，協助使用者找到值得追蹤的技術與籌碼 setup，而不是給出交易建議。

---

## 1. 為何需要獨立規格

`docs/specs/README.md` 原則上避免新增零散 spec。Daily Stock Radar 仍應獨立成檔，原因是它不是單一階段需求，也不是 `/analyze` 的小改版，而是一個新的長期產品表面。

| 面向 | 獨立成檔理由 |
| ---- | ------------ |
| 產品語意 | 從「單股分析」擴展為「每日市場雷達」，需要自己的輸出語言與使用情境 |
| 評分模型 | 需要 bucket 分數、內部排序分、風險扣分與可追溯規則 |
| 持久化 | 需要保存每日候選清單、歷史排名、冷卻狀態與解釋依據 |
| API | 需要批次掃描、查詢清單、查詢單股雷達紀錄等端點 |
| UI | 需要雷達頁、bucket 分類、風險標籤、重複出現提示與細節抽屜 |
| 排程與運維 | 需要 GitHub Actions 於收盤後呼叫 Cloud Run 內部端點 |

本文件是 Daily Stock Radar MVP 的單一事實來源。若後續 API 或資料庫欄位落地，相關契約可再同步到 `backend-api-technical-spec.md`。

---

## 2. 產品方向與語言邊界

### 2.1 核心方向

Daily Radar 的任務是找出「明天值得放進觀察清單的 setup」，不是推薦交易。

使用者看到的結果應回答：

1. 今天收盤後，哪些股票出現值得觀察的結構。
2. 每檔股票屬於哪一種 setup bucket。
3. 為什麼它被選出，資料證據是什麼。
4. 有哪些風險標籤，需要先觀察而不是追價。

### 2.2 文字護欄

所有前端文案、API 欄位與說明文字必須使用觀察語言。

| 不使用 | 改用 |
| ------ | ---- |
| 買進、賣出、加碼、出場建議 | 觀察、追蹤、留意、風險升高 |
| 必買、可進場、目標價 | 候選、setup、觀察價位、壓力區 |
| 強烈推薦 | 高分觀察、訊號集中 |

資料欄位可描述法人買賣超、融資增減等市場事實，但不得把結果包裝成交易命令。

### 2.3 週頻大戶持股資料

TDCC 保持每週一次更新。v3.1 只比較截至 `run_date` 可見的最近兩個不同週報日期，保留兩期日期。最新一期超過 14 天或缺前期可比數值時，不以持股增減計分。

---

## 3. MVP 資料範圍

### 3.1 納入資料

| 類別 | MVP 欄位或來源 | 用途 |
| ---- | -------------- | ---- |
| OHLCV | 官方即時還原日線，必要時使用 yfinance 日線開高低收量 | 趨勢、波動、量價結構、均線與支撐壓力 |
| 技術指標 | MA、EMA、RSI、MACD、KD、ATR、OBV、MFI、布林通道、Donchian | bucket 訊號與風險扣分 |
| 法人買賣超 | TWSE `T86` / TPEX `3itrade_hedge` archive | 外資、投信分開判斷當日買超與近期連續累積；每條軌道保留 actor、rank、淨買超、來源日期與 streak trace |
| 市場級法人日報歸檔 | TWSE `T86` / TPEX `3itrade_hedge` | 逐市場、逐交易日保存完整報表快照與外資／投信／自營商分列淨買賣超；17:37 refresh 必須先完成 TW/TWO，18:07 `prepare-universe` 才可從 archive 建立上市櫃共同 universe |
| 融資融券 | Minimal margin summary / future full margin context | 散戶追價、融資風險、軋空或籌碼壓力觀察；目前 live run 不宣稱完整融資融券已取得 |
| 大盤指數與廣度 | 加權指數、櫃買指數、全市場均線廣度與騰落比 | 指數與廣度背離濾網，相對強弱以 `TAIEX` 為基準 |
| 本地選股資料 | 官方 EPS、主動式 ETF 相鄰持股快照、TDCC、借券、日頻 AVWAP、官方行情與產業分類 | 虧損排除、交叉確認及風險扣分，見第 5、7 節 |

### 3.2 明確延後

| 延後項目 | 延後理由 |
| -------- | -------- |
| 完整產業排名 | 目前只比較本地有足夠歷史及產業分類的樣本 |
| AI/LLM 選股 | MVP 必須可重現、可測試、可回放，選股由 deterministic rule-based pipeline 完成 |

本 MVP 不呼叫 LLM 進行股票選擇、排名或 bucket 判定。若未來加入 LLM，只能用於解釋文字潤飾，且不得覆寫規則結果。

---

## 4. 掃描範圍與兩階段流程

### 4.1 掃描標的範圍

目前 live run 不從全市場靜態清單開始逐檔掃描，而是由後端自行建立 multi-track universe 後再進入資料補齊與評分。Universe 來源如下，最後以軌道優先序保留、去重後形成當日 selected symbols：

1. Same-day institutional leaders：分開讀取當日外資與投信正買超名單，形成 `foreign_same_day` 與 `trust_same_day` 兩條獨立 top-50 軌道；不先把法人角色合併，以免強勢投信訊號被外資排名稀釋。
2. Recent accumulation leaders：分開計算最近最多 5 個完整市場日的外資與投信 trailing buy streak，形成 `foreign_recent_accumulation` 與 `trust_recent_accumulation` 兩條獨立 top-50 軌道；必須截至 `run_date` 仍連買至少 2 日且窗口累計淨買超為正。
3. Daily trigger technical tracks：從當日已存在的 final `StockRawData` OHLCV/canonical `technical_profile` 與 compatibility `indicators` 建立 `price_volume`、`reversal`、`support_retake` 等日頻 trigger tracks，不對全市場逐檔呼叫外部 API。`technical_profile` 提供 canonical layer trace、data quality 與後續遷移依據；現行 bucket/cross scoring 仍讀 compatibility `indicators`。
4. `market-exploration-v2` 掃描最近最多 65 個已知交易日的 TW/TWO 官方 final 未還原行情（240 日曆日界限）。收盤至少 20 元，實際 20 日平均成交金額一般須達 1.5 億元，早期潛力軌道須達 6,000 萬元。序列缺漏、缺成交金額或相鄰收盤變動達 25% 時排除並記錄原因。詳細技術評分仍使用合格的 adjusted history。
   - 一般軌道 `market_trend`、`market_price_volume` 各取前 40 檔。趨勢要求 65 根完整日線、收盤 ≥ MA20 ≥ MA60、MA60 五日斜率及 60 日報酬為正。量價要求站上 MA20、收盤上升且量比至少 1.25。
   - 早期潛力軌道各取前 35 檔。`market_bottoming_squeeze` 找整理或量縮後回升，須有至少 60 根有效日線，且收盤價與 MA60 的正負乖離均不得超過 12%。`market_support_retest` 要求回測 MA20 或 MA60 後，收盤價不低於該條均線。`trust_early_accumulation` 要求最近 5 日投信資料完整、連買至少 2 日且近 3 日合計淨買超為正，依近 3 日淨買超股數相對於 20 日均量排序。
5. Scaled institutional accumulation：從已通過完整報表 integrity 驗證的官方 archive 與同期 final market bars 建立 `foreign_scaled_accumulation` / `trust_scaled_accumulation` 各 top-50。要求完整 60 個市場交易日、20/60 日累積淨買超均為正、最近 20 日至少 11 日正買超，依 20 日淨買超股數 ÷ 同期成交股數排序（同分比較 60 日比例，再比較 symbol），減少絕對張數對大型股的偏重。仍要求實際 20 日平均成交金額／最低價格資格、有效 volume 與無疑似未還原價格跳動；缺法人日、缺價格日與非法數值不能補零。歷史 archive integrity 失敗或不足時該新增來源不可用並保留原因；`insufficient_institutional_history` 明列 required／complete session count 與 missing session dates，不把實際窗口縮短後冒稱 60 日。原四條法人來源仍受原 readiness guard；新增 trace 只作 discovery，不新增 scoring bonus。
6. 合併去重後保留 `primary_track`、全部 `tracks` 與 `track_metrics`。`max_symbols = 250`，超額按軌道輪流取下一個未入選標的。僅為入選普通股補齊詳細資料，ETF、權證與特別股仍排除。

```mermaid
flowchart TD
    A[歸檔同日完整法人與官方行情] --> B{同日與所需歷史 archive 可用？}
    B -->|否| C[阻擋 prepare 並保留缺檔原因]
    B -->|是| D[原法人榜、全市場行情與中期法人比例探索]
    D --> E[跨來源去重並按軌道輪流分配最多 250 檔]
    E --> F[刷新 selected symbols 詳細 adjusted history 與必要核心資料]
    F --> S[批次讀取本地選股訊號並凍結評分輸入]
    S --> G{資料、流動性與基本面等資格通過？}
    G -->|否| H[完整資料的業務排除保留影子樣本；缺資料不評分]
    G -->|是| I[按 v3.1 評分並保存可回放的證據]
    I --> J[依評分分配最多 100 檔；超額保留 comparable shadow]
    J --> K[顯示入選歷史、觀察強度與短期等待整理狀態]
    K --> L[維持 5／10／20 日結果累積]
```

`9105.TW`（泰金寶-DR）在現有 MOPS 歷史 EPS 與 FinMind 財報來源均無可用資料，因此從 Daily Radar 候選池及基本面回補排除。排除規則同時套用到新回補佇列與既有 job 的執行入口，避免舊股票清單反覆查詢；保留歷史資料，不刪除使用者持股或追蹤清單。恢復納入前須驗證來源可提供足夠 EPS 歷史。

### 4.2 兩階段掃描

為控制外部請求量，Daily Radar 採兩階段流程。

| 階段 | 目的 | 動作 | 輸出 |
| ---- | ---- | ---- | ---- |
| Stage 1 broad cheap prefilter | 縮小候選池 | 合併法人、技術與市場探索軌道 | 最多 250 檔 |
| Stage 2 detailed scoring | 排除不合格標的後評分 | 讀取本地資料、套用前置濾網與 v3.1 規則 | 最多 100 檔公開候選與非公開 shadow |

原則：Stage 1 不應對全市場逐檔打昂貴外部 API。GitHub Actions 以分段 internal endpoints 準備資料；正式 scoring 階段不得再打 FinMind、yfinance、TWSE 或 market index provider，只能讀已落庫的 cache/snapshot。若未來需要新增資料源，應新增具 bounded universe、聚合審計與明確認證的獨立 refresh step，不得把單股 request path 當成批次 ingestion。

一般排程採分段流程：workflow 先用 `market-session` 對 intended `run_date` 查詢 TWSE `MI_INDEX`，休市時 scheduled pipeline 與一般手動 step skip，但 provider 錯誤或無法判斷時 fail closed；明確日期範圍的 `refresh-market-bars`、`backfill-institutional-flows` 與唯讀 `replay-institutional-universe` 是不受當日開市判斷阻擋的手動 maintenance steps。開市後 17:37 的 `refresh-institutional-flows` 先抓取並歸檔 TWSE/TPEX 完整法人日報；18:07 的 `prepare-universe` 必須確認同日 TW/TWO 都有 completed 法人 snapshot 及 final 行情歸檔，才從 archive 建立 `foreign_same_day`、`trust_same_day`、`foreign_recent_accumulation`、`trust_recent_accumulation` 四條法人軌道，加上既有技術軌道後保存 capped 250 selected symbols，並把 archive 來源與列數寫入 required step status。近期軌道最多讀最近 5 個同時具備 TW/TWO 完整 snapshot 的市場日，只有截至 `run_date` 仍連續買超至少 2 日且窗口累計淨買超為正才入選；已在當日轉賣超的舊 streak 不得入選，也不得跨越缺少 completed archive 的平日拼接 streak（週末可自然銜接）。17:52 的 `refresh-market-bars` 必須先把 TWSE/TPEX 官方整表 OHLCV 寫入 `taiwan_daily_bars`，行情歸檔缺少任一市場時以 `market_exploration_archive_incomplete` 阻擋 prepare，不用既有 raw pool 假裝完成全市場探索；prepare step 保存掃描、資格、發現與排除原因。相容單次 run 入口在歸檔可用時合併探索結果，無歸檔時維持舊有 provider universe；正式排程會核對開市狀態與資料日期。其後 `refresh-avwap`、`refresh-lending`、`refresh-full-margin`、`refresh-ohlcv`、`refresh-managed-raw-data`；晚間串接中的 optional `refresh-managed-raw-data` 取 `run_date` 前 30 日內的 general 分析 cache，去重後 capped 250 symbols；它只補同日 final raw rows，不改 selected symbols、universe tracks 或 scoring membership，失敗也不列入 required refresh steps。API 與 workflow log 只揭露 target、active、recent、overlap、reused、written、missing、deferred 等聚合數量，不輸出近期分析 symbol。21:37 結算同輪接續 `refresh-market-context` 與 `run-scoring`，沿用相同 `run_date`。`run-scoring` 只讀 DB cache/snapshot，且必須看到 institutional-flow archive、lending、full-margin、OHLCV、market context required steps 都是 `completed`，拒絕空 selected universe，並再次確認每個 selected symbol 的 final raw row 同時具備 scoring 與 replay 必要資料，才會執行 Stage 1/2 rule-based scoring，最後寫入 run log 與 candidates。AVWAP 是 optional evidence step，失敗時不阻塞 scoring，但 detail 必須保留 missing caveat。公開 Daily Radar 讀取端點與 response schema 不因這個後端流程改變。

### 4.3 外部資料 request budget

| 資料源 | 目前 live 規則 |
| ------ | -------------- |
| TWSE RWD `MI_INDEX` market session | 使用 `/rwd/zh/afterTrading/MI_INDEX` 的 `tables[*].data` payload，每次一般 workflow step 先以 intended `run_date` 查詢交易日狀態；明確無資料代表休市，scheduled pipeline 與一般手動 step skip。手動 `refresh-market-bars`、`backfill-institutional-flows` 與唯讀 `replay-institutional-universe` maintenance steps 不依賴當日 `market_open`。HTTP、payload、日期或未知 status 異常都 fail closed，不當成休市。Legacy `/exchangeReport/MI_INDEX` 的 `data1…data9` shape 不得與 RWD parser 混用。 |
| Legacy TWSE RWD institutional reports | `TWT38U` / `TWT44U` provider 與舊 `same_day_institutional` / `recent_accumulation` prepared payload 只保留相容讀取與測試，不再是 live `prepare-universe` 的資料源。 |
| TWSE/TPEX institutional flow archive | `T86` 與 `3itrade_hedge` parser 必須驗證市場、交易日、欄位位置、官方宣告列數、重複代號與數字格式，成功後才可寫入 `completed` snapshot。相同市場／日期／dataset 重抓時以同一交易更新 snapshot 並重建 flow rows，避免官方更正後殘留舊列。17:37 workflow 同時要求 TW/TWO 成功；部分成功會保留可重用 snapshot 並回報 safe per-market error，但 `prepare-universe` 仍 fail closed。Live universe 只讀 completed archive，並在 repository 邊界再次驗證 snapshot metadata、子資料市場／日期／dataset／symbol 身份、實際 flow row count，以及依完整內容重算的 payload hash。手動 archive backfill 限制最多 11 個含首尾 calendar days、拒絕未來日期、逐日 commit；完整且通過 integrity check 的日期直接重用，損壞 snapshot 重抓修復，週末與官方休市日不呼叫法人報表 provider。 |
| TWSE/TPEX official market bars | 台灣時間 17:52 以兩個 market-wide request 歸檔當日未還原 OHLCV；手動 backfill 最多 180 個 calendar days。未還原資料供 AVWAP 與基本面季末價格使用，不得直接取代 adjusted technical history。 |
| Archive-first Phase 1 Daily AVWAP | 正式 `refresh-avwap` 使用本次 prepared selected symbols 與活躍帳號的台股釘選。獨立 `DAILY_RADAR_AVWAP_PROVIDER_MODE=archive_first` 先讀官方未還原歸檔；至少 60 根有效、無重複日期且同日 final 的日 K，並檢查最近已知歸檔交易日缺口。歸檔不足時 `.TW` 使用 TWSE `STOCK_DAY`，每個 symbol 最多 2 路月份請求；明確 403 停止當次 refresh 後續 TWSE 請求，以 FinMind 取得完整窗口，`.TWO` 原有 FinMind 路徑保留。每次 refresh 重設拒絕狀態，保存實際來源與 403 trace；估算成交額仍明確標示。來源不足或錯誤維持 missing；此 optional evidence 不阻擋 scoring。 |
| DR2 官方公司行動歸檔 | `refresh-market-events` 按 TW／TWO 取得已生效事件，從基準日回溯 400 個日曆日，分市場保存到 `shared_background_contexts` 的 `official_corporate_actions_archive`。單日 `refresh-market-bars` 成功寫入且歸檔未覆蓋當日時也會補查。報表不完整時保留缺口，不能推定期間內沒有事件。 |
| adjusted selected-symbol technical OHLCV | 一般排程於 21:37 融資融券成功後執行，22:37 保留補跑。正式範本 `DAILY_RADAR_TW_OHLCV_PROVIDER_MODE = official_first`，優先以 `taiwan_daily_bars` 和完整事件歸檔即時向後還原。只調整生效日前的價格與對應股數，核對前收錨點，要求至少 60 根且最新日為 `run_date`。覆蓋不足、事件不支援或檢核失敗時，先檢查既有還原日線，仍不足才使用 yfinance adjusted OHLCV；固定窗口與一次不指定 end 的補抓仍落後時，依每次 `run_date` 自動備援。僅對有同日 final 官方行情的標的，先以一次 `auto_adjust=False, repair=False, actions=True` 原始回應驗證 Yahoo 的 `Adj Close / Close` 因子，依據不足才嘗試一次 `repair=True`；歷史缺值核對共用同次原始回應：完整舊歷史還原價格必須一致，當日開盤價格單位必須與官方一致，因子須與前一筆及當日股利事件相容，且官方 OHLCV 必須有效，才以官方 final OHLC 乘上因子，搭配官方成交量追加當日資料。Yahoo 盤中最後成交不能代替正式收盤。僅追加 `run_date`，裁切未來資料、保留原歷史值並記錄 `technical.source_provenance` 的當日行情、歷史與還原因子來源；核對、重建或資料完整性檢查失敗仍不標為 final。官方未還原資料不直接混入 adjusted history。未來若新增 adjusted archive，仍須至少 60 根且最新日等於 `run_date` 才能切換。 |
| managed final raw data | 在還原日線後補近期一般分析的 final raw rows，近 30 日去重最多 250 檔。晚間結算不以此步成功作為評分前提。 |
| 市場指數與廣度 | yfinance 取得 `TAIEX` / `^TWII` 主基準，櫃買中心 `inx` 供應 `TPEX`。廣度直接查本地 `taiwan_daily_bars`，不逐檔發送外部請求。 |
| Shared background context cache | `refresh-lending` 台灣時間 20:07 執行；`refresh-full-margin` 台灣時間 21:37 執行。`official_first` 使用 TWSE/TPEX market-wide 融資融券與 TWSE 借券資料，只有整個 dataset request/parser 失敗才退回 FinMind；合法的個股無資料不觸發 fallback。`finmind_only` 保留舊行為，`official_only` 不呼叫 FinMind。`weekly_major_holders` 維持週頻 TDCC 背景排程更新。 `finmind_only` 成功空回應另查官方當日信用資格或既有初上市／初上櫃證據；有效融資資料優先，只有可驗證不適用才記入 `not_applicable_symbols`，不將來源故障視為不適用。上市普通股仍待判定時，以同日完整 TWT92U 名單、TWT93U、全部 MI_MARGN 及 MI_INDEX 收盤行情交叉核對。只有確認上市、未列入可融資融券名單且兩張信用／餘額表均無該股時，才保存當日不適用證據；報表結構或總計不符時保留缺口。所有上市股票的不適用判定均須核對同日 MI_MARGN 全市場明細與融資、融券統計總計。有該股餘額列（含零）即排除豁免。證據記錄股票、交易日、查核時間與來源。台北時間隔日 00:10 前，證據最多重用十分鐘；跨過 00:10 後須重新查核一次。同一交易日已發布的歷史快照仍可讀取。 |
| 評分前融資融券檢查 | 00:37 補跑排程與手動工作流先查發布就緒狀態，只在有缺口時呼叫融資融券更新，逐股沿用有效資料。持久化佇列只重新排入有缺口的股票。直接呼叫 `run-scoring` 使用資料庫內相同的驗證規則，缺少有效證據時回傳 HTTP 409 與股票代號、原因。評分及輸入快照採用此次驗證的融資融券資料。背景巡檢已發布紀錄時，若完整輸入指紋與發布快照相符，舊證明到期不會觸發重算。明確指定手動評分會重新驗證。 |

目前 live 限制：raw row 回填仍只放入最小 margin `data_date`，避免技術與法人資料被誤判為 stale；技術面已保存 canonical `technical_profile` 的 layer impact、cap 後分數與 data-quality trace，raw `technical_indicators` 仍透過 Daily Radar compatibility `indicators` 支撐現行 bucket/cross scoring、modal detail 與 copy/export。Candidate raw row 的可重用契約同時要求必要 OHLCV / compatibility indicators、`technical_profile.version`、非空且日期不晚於 candidate `record_date` 的 `price_history`，以及 OHLCV、technical indicators、technical profile 三組資料日期；final flag 本身不足以證明完整。法人完整度依 canonical universe track 判定：same-day track 要求 actor / net buy，recent accumulation track 要求 cumulative net / positive days，來源無法提供的 volume ratio 不得跨 track 強制必填；未知 track 一律 fail closed。試驗版 Daily AVWAP 由 selected-symbol archive-first refresh 寫入 `phase1_avwap_snapshots`，供錨點確認與 detail trace 使用；完整融資融券與借券內容由 selected-symbol 日頻 shared context refresh 寫入 `shared_background_contexts`，再以 background labels/detail trace 呈現。只有 fresh full-margin context 會覆寫 raw row 的 margin；context refresh 降級或只回 missing/stale trace 時必須保留原本可用資料。市場背景已納入櫃買與廣度，依證據判斷背離與中小型股韌性。Phase 2B 已將 weekly major holders、lending 與 full margin context 以 background labels/detail trace 接到 Daily Radar surface，顯示標籤本身不計分。TDCC weekly major holders 使用 `holder_level_schema_version = "tdcc-holder-level-v2"`：level 15 是千張大戶比例，levels 12-15 是 400 張以上大戶比例，levels 1-9 是 100 張以下散戶比例；v3.1 依兩期持股變化判斷集中或分散。Phase 2C/2D 已讓 `/analyze`、`/analyze/position`、portfolio diagnosis 與 lifecycle review 以 read/reference 方式使用 shared context；它只作 evidence、caveat 與資料品質 trace，不覆寫 deterministic action、portfolio action、verdict、classification 或 point-in-time lifecycle replay。

---

Adjusted technical 備援若遇到 repair 歷史價格缺值，僅對受影響標的額外查詢一次未啟用 repair 的原始行情。原始回應須涵蓋所有既有歷史日期，每筆 OHLC 與 `Adj Close` 必須完整、價格範圍有效、日期唯一且有序；每筆還原價格符合既有歷史，且每筆 repair 仍有效的值不得與原始來源衝突。完整 coverage 與逐筆一致性通過後才可採用任何 fallback 列。前一日因子使用已驗證的歷史列核對，當日因子仍必須由 repair 結果提供並通過股利連續性檢查。只追加官方當日 final OHLCV，不改既有歷史；`technical.source_provenance.repair.history_validation_fallback` 保存核對來源，`data_dates` 僅列出實際需要 fallback 的日期。查詢失敗、證據不足或核對不一致維持非 final，額外查詢失敗不撤銷同批其他已驗證標的。

## 5. 嚴格前置濾網

Market archive 窗口必須先固定交易日期，再逐日驗證 TW 與 TWO 都有同 dataset 的 final、unadjusted 行情；不可用缺檔市場剩餘的 rows 重建更短日曆。探索使用最近最多 65 日，官方成交金額使用最近 20 日，中期法人探索使用最近 60 日。已觀測行情日期聯集（non-final 只能證明日期，不能滿足 coverage）與已完成的官方法人歸檔可證明所需交易日，因此一個市場、或兩市場同日完全缺行情，都保留在 required dates 中；不以平日推造休市日。`prepare-universe` 對所需窗口的缺口回傳 `market_exploration_archive_incomplete`，附上 `archive_dates`、`missing_market_dates`（date → missing markets）與聚合 `missing_markets`。相容單次 run 遇到缺口時不使用新探索來源。成交金額遇到已知市場歸檔缺口時，`turnover_context.missing_reason = market_archive_history_gap` 且 `avg_turnover_value_million = null`，讓 prefilter 以 `data_gap` 排除，不得改用 close × avg_volume_20 估值掩蓋；只有完全沒有可觀測 archive calendar 的舊資料，或市場歸檔齊全但個股 amount 窗口不足，才維持原本明示不足原因的 legacy estimate 契約。

所有標的必須通過資料、流動性、價格、弱勢結構與融資等前置資格才可進入排名。完整評分後依 `observation_score`（同分依 symbol）分配最多 100 個公開名額，資格通過但超出名額者保留為 comparable shadow，不再於評分前按成交量截斷；`prefilter_count` 表示所有通過資格的標的數。

| 濾網 | MVP 規則方向 | 淘汰原因 |
| ---- | ------------ | -------- |
| 流動性 | 20 日平均成交金額一般至少 1.5 億元，命中任一早期潛力軌道（含反轉、支撐收復或投信軌道）至少 6,000 萬元 | `low_liquidity` |
| 基本面虧損 | 最新單季 EPS 缺值或 ≤ 0 時，只要最新官方累計 EPS < 0 或連續四季 EPS 合計 ≤ 0 即排除。即使近四季合計為正，仍先檢查累計虧損。最新單季 EPS > 0 時不觸發此規則 | `fundamental_loss` 單獨命中時歸入 `comparable` shadow。僅有正累計 EPS 時，`history_status` 為 `pending`，不算 `data_gap`，不推算近四季 EPS 或本益比 |
| 最低股價 | 收盤價需高於最低價格門檻 | 避免低價股極端波動扭曲評分 |
| 資料完整度 | 近 60 個交易日 OHLCV 不可缺漏過多，法人與融資資料需有可用日期；所有 required numeric scoring fields 必須可解析且為有限數值，malformed / `NaN` / infinity 一律視為 `data_gap` | 避免用缺資料或非法數值排名 |
| 過度延伸 | 短期漲幅、乖離率、RSI、布林位置超過門檻時排除或降級 | 避免把追高型態列為高分 setup |
| 弱勢結構 | 收盤價長期低於主要均線且低點下移 | 避免下跌趨勢中的反彈雜訊 |
| 融資風險 | 融資快速增加且價格未同步轉強 | 避免散戶擁擠風險 |
| 資料時效 | 最新資料日期落後最近交易日超過容忍值 | 避免 stale data 進入雷達 |

前置濾網需回傳 `prefilter_status` 與 `prefilter_reasons`，方便除錯與前端顯示「未入選原因」。

中期觀察使用 `medium-term-v1`：同日 adjusted candidate history 必須完整覆蓋 benchmark 最近 65 個已知交易日期，收盤 ≥ MA20 ≥ MA60、MA60 五日斜率為正且 60 日相對大盤報酬為正，才標記 `constructive`。65 根不足、缺交易日或 benchmark 不在當日均為 `unknown`，數值保持 null。20/60 日相對強度只補充 trace；既有 deterministic scoring 權重與 signal-family caps 保留。僅 constructive 的同日證據允許把 `overextended` 從硬排除改為 `observation_caveats`，保留風險標籤及原有扣分，畫面顯示「中期趨勢符合 · 短期等待整理」；資料、價格、流動性與融資資格不因此放寬。`input_snapshot.selection_version = quality-selection-v2` 標記分層資格與虧損濾網，既有 5/10/20 日 forward validation 的排程與結果定義維持原樣。

`refresh-ohlcv` 同時將官方 final 行情最近 20 個交易日期的實際 amount 平均值與 source dates 存入 `ohlcv.avg_turnover_value_million` / `turnover_context`。有完整實際值時 prefilter 優先使用；明確提供的非法值不能改用估值。舊資料或官方 amount 窗口不足時沿用原 close × avg_volume_20 的估計資格，debug 明列 `close_times_avg_volume_estimate` 與不足原因，不能宣稱它是實際成交金額；全市場探索本身仍要求完整實際 amount 才能發現標的。

---

## 6. 四個 setup buckets

每檔入選股票必須有一個 primary bucket，也可有 secondary bucket。bucket 只描述觀察型態，不代表交易方向。

| Bucket | 中文名稱 | 核心訊號 | 適合文案 |
| ------ | -------- | -------- | -------- |
| `institutional_accumulation` | 法人與主力累積 | 法人連續買超、投信或外資方向一致、價格尚未過熱 | 籌碼集中觀察 |
| `price_volume_strengthening` | 量價轉強 | 放量突破整理、OBV 或 MFI 轉強、收盤站回關鍵均線 | 量價同步觀察 |
| `bottoming_reversal` | 底部反轉 | 跌勢收斂、低檔量縮後轉強、MACD 或 KD 翻正 | 低位轉折觀察 |
| `support_retest` | 支撐回測 | 回測 MA20、MA60、前高或區間支撐後止跌 | 支撐有效性觀察 |

Bucket 判定需可重現。同一標的若同時命中多個 bucket，primary bucket 取分數最高者，secondary bucket 保留在解釋欄位。

---

## 7. 評分模型

Stage 2 使用 `daily-radar-scoring-v3.2`、`daily-radar-rules-v3.2`、`daily-radar-scoring-config-v3` 與 `quality-selection-v2`。前瞻驗證依這四個版本分組，同一檔股票在 v3.0 與 v3.1 的首次入選分開統計。

- 以 ATR% 或布林帶寬的 60 日低分位配合收盤回升與放量突破，另看 MACD 柱狀體及 MA20 斜率、有效 AVWAP 支撐。分位優先取 `technical_profile.temporal_evidence`，缺值時讀 `indicators`，兩者皆缺就不加分。
- 交叉確認納入獲利成長、主動式 ETF 建倉共識，以及本地 20 日報酬相對同市場和產業的強弱。產業至少需 3 檔有效樣本，台股大盤相對強度基準仍為 `TAIEX`。高估且短線乖離擴大、ETF 同步撤出、大戶持股分散或借券壓力高且未突破壓力區會扣分。
- 主動式 ETF 逐檔基金比較截至 `run_date` 可見的最新持股快照與前一筆快照。最新快照的資料日期距 `run_date` 最多 10 個日曆日（含第 10 天），前一筆可更早。缺少前一筆或最新快照過期時，該基金不計入共識。增減持排除 `likely_fund_scale_change`，避免把申贖造成的等比例變動算成共識。
- 評分前一次載入截至 `run_date` 可見的本地 `selection_signals`，不新增外部 API 請求。啟用快照時，評分與 readiness 使用相同的 `RadarInputManifest` 輸入指紋。訊號改變就建立新版本，輸入相同且當前發布完整才重用。`input_snapshot.replay_input.record.selection_signals` 保留當次證據，回放無須查詢當前資料。

#### 月營收與本業獲利

`POST /internal/fundamentals/refresh` 取得 TWSE `t187ap05_L` 和 TPEX `mopsfin_t187ap05_O` 月營收整表。`shared_background_contexts` 以 `context_type="monthly_revenue"`、`applicable_consumers=["*"]` 儲存，`replay_key` 由 `monthly_revenue:{symbol}:{revenue_ym}:{payload_hash 前 12 碼}` 組成。`as_of_date` 採出表日與台北實際觀測日的較晚者，缺出表日就取觀測日。

只讀當時可見的 `fresh` 版本，`as_of_date`、資料月份月底與 `data_dates` 均不可晚於 `run_date`。取最新月份的最新可見修訂。優先用中文 `industry_name` 建立同業群組，沒有月營收快照或產業名稱缺漏、空白、為 `-` 或 `--` 時，改查截至 `run_date` 可見的 `StockRawData.fundamental.industry`。距月底超過 75 天的營收標成 `stale`，沒有快照為 `unavailable`。

- 當月營收年增加速（YoY > 0、MoM > 0 且 YoY > 累計 YoY），或年增率達 20% 以上且月增率不為負，才符合月營收動能條件。累計 YoY 缺值時，既有 `revenue_accelerating` 僅檢查 YoY 與 MoM 均為正。兩條路徑都需要有效的月增率。營收資料有效、無虧損標記且通過本業風險檢查時，`monthly_revenue_momentum` 可提供 3 分交叉確認。
- 最新合格官方季報的 `raw_payload` 提供「營業利益（損失）」與「營業收入」。營收為正才計算 `operating_margin_pct`。金融類 `fh`、`basi`、`ins`、`bd` 標為 `not_applicable`。單季、累計或近四季 EPS 任一為正而營業利益 ≤ 0 時標記 `non_operating_earnings_reliance`。
- 出現上述業外依賴，或可用月營收年增率 ≤ −20% 時，停用獲利成長及月營收動能加分，`risk_core_operating_loss_or_revenue_slump` 合併扣 6 分。

`POST /analyze` 也使用 `build_local_selection_signals`，以快照截止日讀取基本面、主動式 ETF、籌碼、AVWAP 與同業強弱。回應欄位是 `local_signals`，沒有可用證據時為 `null`。雷達保留的欄位則是 `input_snapshot.selection_signals`。

#### 指數與市場廣度

`market.otc_market` 的 `TPEX` 取自櫃買中心 `indexInfo/inx`，按月查詢當月與前三個月，截至 `run_date` 至少需 60 根有效日線，計算 MA20、MA60、ATR14 與市場狀態。落後標為 `stale`，無法取得或歷史不足為 `missing`，保留原因，不阻斷有效的 `TAIEX`。前瞻驗證仍使用 `benchmark_symbol="TAIEX"`。

`market.breadth` 由 `taiwan_daily_bars` 截至 `run_date` 的已定稿行情計算，不限候選池。單日漲跌家數、MA20、MA60 分別要求含當日的最近 2、20、60 個市場交易日資料齊全。各窗口獨立排除缺日、非正或非有限收盤價，以及相鄰收盤跳動達 25% 的樣本。`all`、`TW`、`TWO` 分別提供騰落比 `advance_decline_ratio` 及 `pct_above_ma20`、`pct_above_ma60`。均線比例以各自合格的股票為分母，收盤等於均線也計入。無樣本時比例為 `null`。

| 條件（只採新鮮證據） | 預設評分效果 |
| --- | --- |
| `index_breadth_divergence`。加權站上 MA20 或為 `constructive`，但櫃買為 `risk_off`，或全市場／上櫃任一 MA20 廣度低於 35%。 | `risk_market_breadth_divergence` 扣 4 分。上市股若同市場 20 日超額報酬為正且市場百分位至少 70，可豁免。 |
| `small_cap_resilient`。加權為 `neutral` 或 `risk_off`，櫃買為 `constructive` 且上櫃 MA20 廣度至少 55%。 | 上櫃股免除大盤弱勢扣分，也不套用市場支撐加分。 |

#### 單日買超長上影線與規則治理

法人當日淨買超為正、`consecutive_positive_days` 為 0 或 1，且有效日線同時滿足 `(高 − 低) / 收盤 ≥ 3.5%` 與 `(高 − max(開盤, 收盤)) / (高 − 低) ≥ 55%`，觸發 `institutional_single_day_upper_wick_risk`，法人籌碼規則原始權重為 −10。多日累計買超不能代替單日買超。

月度報告提供逐規則與消融群組的超額報酬中位數 `median_excess_return_vs_benchmark_pct` 和最大不利變動（MAE）中位數 `median_max_adverse_excursion_pct`。只計樣本達 `min_sample_count` 的窗口。若至少兩個窗口平均超額報酬為負，或至少兩個窗口同時滿足超額報酬中位數為負且命中率低於 45%，則建議 `review_for_demotion_or_context_only`。兩種條件分開計數，MAE 供檢視，報告不自動修改線上規則。

### 7.1 Bucket specific scores

每個 bucket 各自產生 0 到 100 分，使用該 bucket 專屬規則。

| Bucket | 加分項 | 扣分項 |
| ------ | ------ | ------ |
| 法人與主力累積 | 連續法人買超、投信方向穩定、價格未大幅脫離均線 | 法人買超但收黑、融資同步暴增、短線過熱 |
| 量價轉強 | 成交量高於均量、收盤突破整理區、OBV 同步上升 | 爆量留上影、突破後跌回區間、RSI 過熱 |
| 底部反轉 | 長期跌幅後低點不再破、MACD 柱狀體改善、KD 低位翻正 | 均線仍空頭發散、法人持續賣超、量能不足 |
| 支撐回測 | 接近支撐後收復、ATR 風險可控、量縮整理 | 跌破支撐、融資增加、反彈量價不足 |

### 7.2 Composite observation score

`observation_score` 為每日排序主分數，範圍 0 到 100。

建議組成：

| 組成 | 權重方向 |
| ---- | -------- |
| Primary bucket score | 主要來源 |
| Cross confirmation | 綜合法人、量價、技術、獲利成長、主動式 ETF 與同市場或產業強弱，合計上限 14 分 |
| Market context | 大盤站上關鍵均線且波動未擴大時加分 |
| Freshness | 初次出現或冷卻後再出現時加分 |
| Relative strength | 候選與 market benchmark 在可對齊交易日上的相對報酬差，資料不足時只保存 missing reason，不補中性值 |

分數用於排序、降級、回測校準與追溯。主清單與明細以「綜合評分」顯示 `observation_score`，搭配觀察等級、bucket、風險標籤與命中原因。保留排序免責說明，不得稱為勝率或推薦分數。

### 7.3 Risk penalties

風險扣分獨立計算，且需保留原因。

| 風險 | 扣分方向 | 風險標籤 |
| ---- | -------- | -------- |
| 過熱 | 乖離率過高、RSI 高檔、連續急漲 | `overextended` |
| 籌碼分歧 | 法人買賣方向不一致或由買轉賣 | `flow_conflict` |
| 融資擁擠 | 融資快速增加且價格未確認 | `margin_crowding` |
| 大盤風險 | 指數跌破關鍵均線或波動放大 | `market_weakness` |
| 資料不足 | 任一核心資料源缺漏 | `data_gap` |

### 7.4 Traceability

每個入選結果必須保存可追溯證據。

最小欄位：

| 欄位 | 說明 |
| ---- | ---- |
| `matched_rules` | 命中的規則代碼與中文說明 |
| `score_breakdown` | bucket 分、canonical `technical_profile` layer impact、cross confirmation、market context、relative strength、freshness、risk penalties、內部排序分、`scoring_version` 與 `rule_version`；作為 advanced trace / debug evidence，不是預設主畫面 |
| `input_snapshot` | OHLCV、法人、融資、canonical `technical_profile`、legacy 技術指標相容 trace、大盤狀態、relative strength trace、版本資訊、Phase 1 `phase1_avwap_context`（前端顯示為試驗版 AVWAP 脈絡）與 replayable evidence |
| `data_dates` | 各資料源最新日期；任何 core date 晚於 candidate `record_date` 都視為資料缺口，不得進入正式候選或 replay governance |
| `prefilter_reasons` | 通過或排除原因 |

已落地的 replayable evidence 使用 consumer-neutral shape，至少包含 `evidence_type`、`source`、`as_of_date`、`freshness`、`missing_reason`、`replay_key` 與 `applicable_consumers`。Phase 1 先接 Daily Radar；Phase 2C/2D 已讓其他 consumers 以 read/reference 方式引用，不得覆寫 deterministic action、score、verdict、classification 或 lifecycle replay。

YFinance 日線固定區間回應若未達 `run_date`，只對落後或空回應標的補抓一次不指定固定 `end` 的 adjusted 日線；計算前仍裁切至相同的 120 日窗口與 `run_date`，不得混入未還原價或未來 bar。補抓失敗或仍落後時保留實際日期，raw row 不標記 final，refresh 維持失敗。

`refresh-ohlcv` 與 scoring readiness 區分「來源缺資料」和「候選歷史不足」。只有同日三項技術日期、完整且對齊的 OHLCV、目前版本 profile，以及與實際 price history 一致的不足 60 根紀錄，才可標記 `insufficient_technical_history`，保留在原 universe 並交由 prefilter 的 `data_gap` 排除。此標的不能被評分，亦不補造 MA60 等數值；未知缺欄位、舊日期及不一致的歷史證據仍阻擋整批 scoring。Managed raw data 保持完整技術資料門檻。

Canonical `technical_profile` 是 Daily Radar 技術面 replay trace 與後續 scoring 遷移的正式 profile contract。`input_snapshot.technical_profile` 必須保留 `version`、`primary_score_inputs`、`risk_overheat_filters`、`secondary_evidence`、`display_only`、`score_summary`、`data_quality` 與 `formula_versions`；`score_breakdown.technical_profile` 必須能回放 layer impact、bucket cap 前後分數、`technical_profile.version`、`formula_versions` 與 `data_quality`。現行 Daily Radar bucket/cross scoring 仍讀 compatibility `indicators`，但不得把 raw/display-only 指標再疊加到 `technical_profile` trace 或把 `technical_profile` 分數與 compatibility scoring 重複計票。後續若要讓 ranking 改由 `technical_profile` 主導，必須先用 production-like replay 證明新 layer trace 足以替代既有 KD/MFI/MACD/ATR 排查用途，再更新 scoring version、tests 與本規格。

Scoring 必須避免高度相關技術指標重複加分。`primary_score_inputs` 只放主要方向與可控性證據；`risk_overheat_filters` 只放過熱/高波動懲罰；`secondary_evidence` 只作輔助，不主導 primary score；`display_only` 完全不影響 score。任何需要多個數值運算元的 bucket rule，都必須先確認該次比較使用的所有欄位存在；缺值不得以 `0` 代入後產生正向或負向 matched rule。支撐壓力 primary scoring 必須用當前 bar 之前的 20 根已完成 bar 判斷 breakdown/near-support/near-resistance；raw `technical_indicators.high_20d` / `low_20d` 可作 display 數值並包含當前 bar，但不得直接拿來判斷當前 close 是否跌破支撐。ATR 必須切成 `atr_risk` 與 `atr_state`：前者只回答支撐/停損距離是否可控，後者才處理高波動懲罰，避免同一 ATR 事實重複計票。OHLC high/low 不完整時，支撐壓力 primary signal 不計分，並在 `data_quality`/caveat 中保留原因。

Phase 1 Daily AVWAP context 可存於 `input_snapshot.phase1_avwap_context`，前端以「試驗版 AVWAP 脈絡」呈現，只作候選 detail trace 與資料品質輔助。它包含 AVWAP generic anchors、`freshness`、`missing_reason`、`source`、`data_quality` 與 `applicable_consumers`；不得包含任何使用者持股 entry date、avg cost 或 holding-specific entry anchor。missing/read failure 需保留 non-blocking missing state。v3.1 僅用 `selection_signals.avwap` 中新鮮可用的共用錨點評分，缺值不加分。

完整融資融券刷新須先確認官方當日整表可用且個股於回看期間沒有明細，再取得以下任一官方證據，才保存 `applicability=not_applicable` 與 `eligibility`：截至 `run_date` 初次掛牌未滿六個月，或同日 TWSE `TWT93U`／TPEX `margin/sbl` 明列未取得信用交易資格。證據須保留股票、判定日與官方來源；初次掛牌證據另保留上市日與原始上市類型。上市股票優先採 TWSE 新上市資料的「第一上市」或「創新板第一上市」；若備註僅列「科技事業」等不足以證明初次上市的分類，須再以 TWSE 公開申購公告的「初上市」及實際上市日期驗證，不直接擴大新上市備註白名單。上櫃股票採同一公開申購公告的「初上櫃」及實際上櫃日期。申購證據須符合股票所屬市場與公告年份，取消公告不採用，年初一併查前一年，滿六個月當日起不再適用初次掛牌豁免。上市股票如仍無融資明細，可另以同日 `TWT93U` 的 `Y`（未取得信用交易資格）判定不適用；須驗證官方報表日期等於 `run_date`、欄位與符號說明、唯一且符合股票的資料列，僅接受明確的 `Y` 註記，保存 `credit_status`、`report_date`、`evaluated_for` 及官方來源。停券 `X`、空白、未知註記或缺列均不證明不適用，亦不將此上市資料套用至上櫃股票。上櫃股票另採同日 TPEX `margin/sbl`「信用額度總量管制餘額表」的明確 `Y` 註記，嚴格驗證報表日期、唯一表格、股票代號／名稱／備註欄位、完整且唯一的股票列；保存同樣的資格證據與櫃買來源，不以融券或借券數值推定資格。櫃買 JSON 沒有符號說明，其 `Y` 定義依官方報表頁；`X`、混合或未知註記、過期或錯誤日期、缺列及來源失敗仍保留缺資料。既有融資明細優先於資格證據。這是資格證據的 `fresh` 狀態，不代表存在融資數值；`missing_reason` 留空，API 與 prepared step 以 `not_applicable_symbols` 另列。資格不明、轉上市、滿六個月且無同日明確不具資格證據，或來源故障仍維持原有缺資料判定，不推定已取得或不具資格。不適用證據須綁定股票與資料日期，raw/cache/replay/AI 匯出保留證據，僅豁免融資必填數值，不豁免其他資料門檻，也不補零或產生融資相關加分。部署此修正後，既有失敗日期須依序重跑 `refresh-full-margin`、`refresh-ohlcv`（更新 raw 投影）、`run-scoring`；不得直接修改 prepared step 為 completed。

Phase 2A 已新增 shared background context cache foundation。`shared_background_contexts` 保存 `symbol`、`context_type`、`applicable_consumers`、`source`、`as_of_date`、`freshness`、`payload`、`missing_reason` 與 `replay_key`。同一 `symbol` / `context_type` / `replay_key` 可 upsert 更新；不同 `replay_key` 會保留歷史 trace，讓 point-in-time consumer 可回放 `as_of_date <= reference_date` 的最近 context。Phase 2B 起，Daily Radar 是第一個 label/detail consumer：selected symbols 會批次讀 cache，將 raw trace 放入 `input_snapshot.background_context`，並以 `background_context_labels` 顯示大戶持股集中背景、借券空方壓力背景與完整融資融券背景。Missing/stale context 必須保留 freshness 與 missing reason；背景 labels 不改 candidate ranking、bucket、risk labels 或 `observation_score`。`weekly_major_holders` 未指定標的時，合併最新入選標的與本地 20 日平均成交金額達 3,000 萬元的合格普通股，沿用每週一次下載。shared cache payload 不得保存使用者持股數量、成本、user id 或 watchlist ownership。`/analyze` 依資料適用對象與快照日期讀取背景證據，不可引用截止日之後才取得的資料。

### 7.5 Relative strength 與 calibration

Relative strength 由 Python deterministic code 計算，不由 LLM 或文字推估。預設 lookback 為 20 個可對齊交易日，公式為：

```text
candidate_return = candidate_end_close / candidate_start_close - 1
benchmark_return = benchmark_end_close / benchmark_start_close - 1
relative_value = candidate_return - benchmark_return
```

資料不足、benchmark stale 或候選與 benchmark 無法對齊時，`score_breakdown.relative_strength` 保留 `freshness` 與 `missing_reason`，`relative_value` 為 `null`，不假裝成中性訊號。

Calibration workflow 已提供可重跑 JSON report：

```bash
cd backend
uv run python scripts/daily_radar_calibration.py --source fixture --run-date 2026-05-29
```

報表包含 sample count、bucket distribution、rank cutoff impact、bucket threshold impact、risk/overheat impact、relative strength impact、skip reasons 與 version manifest。Calibration report 只作為規則校準診斷，不宣稱勝率、不輸出價格承諾，也不自動改 live scoring 行為。

法人 universe 另提供 `archive-combined-legacy-proxy-v1` 唯讀對照報表，用同一批已驗證 archive 比較現行四條分法人軌道與「外資＋投信合併」代理基準的清單重疊、Jaccard ratio、單邊 symbols 與共同標的排名變化。這不是 `TWT38U` / `TWT44U` 舊報表及量能集中度的精確重建，因此 response 必須保留 limitations；現行 segmented 有四條各自的 top-N quota，baseline 只有兩條，所以差異同時包含 actor segmentation 與總軌道容量，不得只歸因於分開判斷。這份單一 `run_date` 報表只比較 membership/rank，不是 forward performance 證據。只有最近 5 個完整且未跨缺檔平日的市場日可用時，才可標記 `ready_for_human_review = true`；報表永遠維持 `auto_apply_scoring_change = false`，任何 live universe、limit、scoring 或 rule version 變更仍需人工審核、版本化修改與獨立測試。

---

## 8. 解釋、風險標籤與重複處理

### 8.1 Rule-based explanations

解釋文字由規則模板產生，不由 LLM 選股。每檔股票至少包含：

1. 一句 setup 摘要。
2. 三到五個證據點。
3. 一到三個風險標籤。
4. 隔日觀察重點，例如「觀察是否守住 MA20」或「觀察量能是否延續」。

範例語氣：

```text
量價轉強觀察：今日收盤站回 MA20，成交量高於 20 日均量，OBV 同步轉強。短線乖離仍在可接受範圍，隔日可觀察是否維持在突破區上方。
```

### 8.2 Cooldown 與 repeat handling

入選歷史與訊號強度分開判斷。歷史本身不改變分數、排序或候選資格；新舊標的套用相同的當日資料與策略門檻。

| 狀態 | 規則 |
| ---- | ---- |
| `new` | 可用公開歷史中未入選；不宣稱覆蓋系統建立前的歷史 |
| `repeat` | 曾入選且當前強度維持；不等於連續交易日入選 |
| `upgraded` | 同一 scoring version 相對上一筆入選分數提升至少 8 分；bucket 切換本身不代表升級 |
| `cooled_down` | 當日分數低於 60，保留當日候選並顯示強度降溫，不因歷史而移除 |

`input_snapshot.observation_history` 保存 `membership_status`（`new`／`continuing`／`returning`／`previously_selected`）、`first_seen_date`、`last_seen_date`、`appearance_count`、`consecutive_trading_days` 及獨立的 `signal_status`（`stable`／`improved`／`cooled_down`／`unknown`）。完整可用歷史按 market 與每個日期的最新公開 run 查詢，只計 selected，排除 shadow、失敗與同日重跑舊版本；先選發布版本才過濾 symbol，避免已被新版本移除的候選仍被計入。連續性只使用保存的 benchmark 交易日期；缺少可核實日曆時標記 `previously_selected`，不宣稱中斷或連續天數。跨 scoring version 或缺少版本證據不比較升級。Public latest／by-date／symbol-history 以唯讀投影修正舊標籤，不修改歷史 JSON 或要求 production 重跑；全歷史標籤計算只讀取 symbol、run date、score 與 scoring version 等摘要欄位，symbol-history 的詳細 snapshot 仍限定在使用者要求的 lookback window。前端分開呈現「可用紀錄首次列入／持續列入觀察／重新列入觀察／曾列入觀察」與強度狀態，並顯示可用紀錄首次、上次與累計次數；舊 API 缺少 metadata 時顯示歷史待確認。5／10／20 日 forward validation 與既有資料累積維持不變。

---

## 9. 持久化模型

延續現有 FastAPI 與資料庫架構，Daily Radar 可重用 `stock_raw_data` 作為原始資料快取，並與 `daily_analysis_log` 保持關聯。

### 9.1 持久化資料表關係

| 資料表 | 關係 |
| ------ | ---- |
| `stock_raw_data` | 儲存 OHLCV、法人、融資、技術指標輸入快照或來源資料 |
| `daily_analysis_log` | 可保存單股分析結果，Daily Radar 入選後可連回個股分析紀錄 |
| `taiwan_institutional_report_snapshots` | 以 market / trade date / dataset 唯一保存市場級法人報表完成狀態、來源、支援列數、payload hash 與抓取時間；失敗不得冒充 completed |
| `taiwan_institutional_flows` | 連結 report snapshot，依 symbol / trade date / dataset 唯一保存外資、投信、自營商與三大法人淨買賣超；`row_origin` 區分官方 reported 與日後只在完整報表加 final market bar 證據下建立的 zero-fill |

### 9.2 MVP 新增概念表

若實作需要，建議新增 `daily_radar_runs` 與 `daily_radar_candidates`。欄位可先保持簡單。

```text
daily_radar_runs
- id
- run_date
- market
- status
- started_at
- finished_at
- universe_count
- prefilter_count
- candidate_count
- errors

daily_radar_candidates
- id
- run_id
- name
- symbol
- primary_bucket
- secondary_buckets
- observation_score
- bucket_scores
- risk_labels
- matched_rules
- explanation
- repeat_status
- scoring_version / rule_version（由 `score_breakdown` trace 浮出，舊資料可為 null）
- data_dates
- input_snapshot
- score_breakdown

shared_background_contexts
- id
- symbol
- context_type
- applicable_consumers
- source
- as_of_date
- freshness
- payload
- missing_reason
- replay_key
- created_at / updated_at
```

`daily_radar_candidates.name` 是 run 產生或 backfill 當下寫入的顯示名稱。公開讀取端點只回傳已持久化的 `name`，不得在 `/daily-radar/latest`、`/daily-radar/{run_date}` 或 `/daily-radar/symbol/{symbol}` read path 即時呼叫股票 metadata provider；若當時解析失敗，`name` 可保留為 `symbol`，前端以代碼 fallback 顯示。既有資料若已落成 `name == symbol`，正式環境用 `POST /internal/daily-radar/name-backfill` 主動修復，本機 `backend/scripts/backfill_daily_radar_symbol_names.py` 僅作除錯輔助；修復範圍包含 `daily_radar_candidates.name` 與 `stock_raw_data.technical.name`，provider request 只允許發生在 ingestion 或這類 maintenance backfill 階段。

資料庫需支援依日期查詢榜單、依 symbol 回看歷史入選紀錄、依 bucket 查詢當日候選。

---

## 10. API surface

Daily Radar 以現有 FastAPI 為後端基礎，並與既有端點共存。

### 10.1 既有端點關係

| 端點 | 關係 |
| ---- | ---- |
| `POST /analyze` | 使用者點進單股時可執行完整單股分析 |
| `POST /analyze/position` | 持股頁仍處理既有倉位診斷，與 Daily Radar 語意分離 |

### 10.2 MVP 新增端點草案

| Method | Path | 用途 |
| ------ | ---- | ---- |
| `POST` | `/internal/daily-radar/market-session` | 由 GitHub Actions 在 scheduled pipeline 與一般手動 refresh jobs 前呼叫，以 TWSE `MI_INDEX` 判斷 intended `run_date` 是開市或休市；明確歷史日期的 maintenance exceptions 不呼叫 |
| `POST` | `/internal/daily-radar/refresh-institutional-flows` | 在建立 prepared run 前歸檔同日 TWSE/TPEX 全市場法人日報；任一市場失敗時回報 safe per-market error |
| `POST` | `/internal/daily-radar/backfill-institutional-flows` | 手動、可重跑的法人 archive 回補；明確 `start_date` / `end_date`、最多 11 個含首尾 calendar days、拒絕未來日期，重用完整日並修復 integrity check 失敗的 snapshot |
| `POST` | `/internal/daily-radar/institutional-universe-replay` | 對明確且非未來的 `run_date` 唯讀比較四條分法人軌道與 archive-combined legacy proxy；不更新 prepared universe、candidate 或 scoring config |
| `POST` | `/internal/daily-radar/prepare-universe` | 由 GitHub Actions 呼叫的 selected universe 準備端點，正式排程 capped 250 symbols |
| `POST` | `/internal/daily-radar/refresh-market-bars` | 由 GitHub Actions 歸檔 TWSE/TPEX 全市場未還原 OHLCV，亦支援明確日期範圍的手動 maintenance/backfill |
| `POST` | `/internal/daily-radar/refresh-avwap` | 由 GitHub Actions 呼叫的試驗版 Daily AVWAP refresh 端點 |
| `POST` | `/internal/daily-radar/refresh-managed-raw-data` | 補近 30 日一般分析的同日 final raw rows，只回傳彙總數量，不改候選池 |
| `POST` | `/internal/daily-radar/refresh-lending` | 由 GitHub Actions 呼叫的 lending refresh 端點 |
| `POST` | `/internal/daily-radar/refresh-full-margin` | 由 GitHub Actions 呼叫的 full margin refresh 端點 |
| `POST` | `/internal/daily-radar/refresh-ohlcv` | 由 GitHub Actions 呼叫的 selected-symbol OHLCV refresh 端點 |
| `POST` | `/internal/daily-radar/refresh-market-context` | 由 GitHub Actions 呼叫的 market context refresh 端點 |
| `POST` | `/internal/daily-radar/run-scoring` | 由 GitHub Actions 呼叫的純 scoring / persistence 端點，不打外部資料源 |
| `POST` | `/internal/daily-radar/notify-discord` | 以內部 token 觸發指定公開版本的 Discord 摘要，詳見[通知契約](backend-api-technical-spec.md#post-internaldaily-radarnotify-discord) |
| `POST` | `/internal/daily-radar/run` | 一鍵手動相容入口；正式排程不使用 |
| `POST` | `/internal/daily-radar/name-backfill` | 由正式 backend 修復既有 Daily Radar 中文名稱，需 internal token |
| `GET` | `/daily-radar/latest` | 查詢最新雷達清單 |
| `GET` | `/daily-radar/{run_date}` | 查詢指定日期雷達清單 |
| `GET` | `/daily-radar/symbol/{symbol}` | 查詢單一股票雷達歷史 |

### 10.3 Response 欄位草案

```json
{
  "run_date": "2026-06-01",
  "status": "completed",
  "candidates": [
    {
      "symbol": "2330.TW",
      "name": "台積電",
      "primary_bucket": "price_volume_strengthening",
      "secondary_buckets": ["institutional_accumulation"],
      "observation_score": 82,
      "risk_labels": ["market_weakness"],
      "repeat_status": "new",
      "explanation": "量價轉強觀察...",
      "scoring_version": "daily-radar-scoring-v3.2",
      "rule_version": "daily-radar-rules-v3.2",
      "bucket_scores": {},
      "score_breakdown": {
        "relative_strength": {
          "benchmark_symbol": "TAIEX",
          "lookback_days": 20,
          "relative_value": null,
          "freshness": "missing",
          "missing_reason": "candidate_price_history_missing"
        }
      },
      "input_snapshot": {
        "market_context": {"regime": "constructive"},
        "evidence": [
          {
            "evidence_type": "relative_strength",
            "source": {
              "domain": "daily_trigger_signal",
              "provider": "deterministic_relative_strength",
              "benchmark_symbol": "TAIEX"
            },
            "as_of_date": null,
            "freshness": "missing",
            "missing_reason": "candidate_price_history_missing",
            "replay_key": "relative_strength:2330.TW:TAIEX:missing:L20",
            "applicable_consumers": ["daily_radar"],
            "details": {"lookback_days": 20}
          }
        ]
      },
      "data_dates": {},
      "matched_rules": [],
      "background_context_labels": [
        {
          "context_type": "weekly_major_holders",
          "label": "大戶持股集中背景",
          "source": {
            "domain": "background_context",
            "provider": "shared_background_context_cache"
          },
          "as_of_date": "2026-05-31",
          "freshness": "fresh",
          "missing_reason": null,
          "replay_key": "background_context:2330.TW:weekly_major_holders:2026-05-31",
          "applicable_consumers": ["daily_radar"]
        },
        {
          "context_type": "full_margin",
          "label": "完整融資融券背景資料未更新",
          "source": {
            "domain": "background_context",
            "provider": "shared_background_context_cache"
          },
          "as_of_date": null,
          "freshness": "missing",
          "missing_reason": "context_cache_missing",
          "replay_key": "background_context:2330.TW:full_margin:missing",
          "applicable_consumers": ["daily_radar"]
        }
      ]
    }
  ]
}
```

---

## 11. 前端體驗

React 前端 Daily Radar 頁定位為投資候選池，協助尋找與排序值得研究的標的。

候選池提供完整批次的篩選摘要，區分已入池、資料待確認、資格排除、訊號未達標、名額限制與處理失敗；分類或顯示筆數不改變摘要。掃描資料列不等同全市場涵蓋率，未知歷史分類保留為未分類。完成市場探索摘要保存的批次可顯示當時掃描、符合門檻與保留探索候選數；舊批次缺摘要時標示無法判定，不套用後來重跑的 prepared 資料。

`candidate-pool-discovery-v1` 的 `track_counts` 記錄四條價量軌道的命中數。投信早期探索完成時另列 `trust_early_accumulation`，零命中記為 0，資料不足或歸檔異常時省略該鍵並保留原診斷。`discovered_symbol_count` 計算上述軌道合併後的股票數，同一檔命中多條軌道只算一次。舊批次沿用當時保存的欄位。

研究狀態分成趨勢形成、等待整理、結構觀察與趨勢資料待確認。狀態由同日中期趨勢與行情資料投影，不變更既有評分、排序或入池資格；等待整理的候選保留在池內。詳情顯示探索來源與前次入池分數變化；只有 scoring、rule、config、selection 版本全部可取得且一致時才比較分數。

驗證頁保留首次突破診斷，另比較每日入池、前三／前五檔與可比較未入選樣本的超越基準比例及超額報酬中位數。每日重複訊號會列入此比較，不能當成獨立交易樣本；不同組別不是配對實驗。資格稽核樣本不混入對照，缺漏、跳過、排名池不完整或基準不一致時保留缺資料狀態。超越基準機會的入池占比僅描述已觀察可比較樣本，非全市場召回率；報酬未扣交易成本。

### 11.1 頁面結構

| 區塊 | 內容 |
| ---- | ---- |
| Header | 最新掃描日期、資料日期、掃描狀態、候選數 |
| Market context | 大盤狀態、波動與整體風險提示 |
| Bucket tabs | 四個 setup buckets 與數量 |
| Candidate list | 股票、bucket、綜合評分、觀察順序、紅橘色風險標籤、repeat 狀態 |
| Detail drawer | 命中規則、資料日期、隔日觀察重點、shared background context labels、試驗版 AVWAP 脈絡；分數拆解僅作為 advanced trace |
| Link out | 連到 `/analyze` 做單股完整分析 |

### 11.2 互動原則

Wave 2 在候選清單及明細抽屜提供一鍵釘選與移除。每人最多 20 檔，透過 `GET /sentinel`、`POST /sentinel`、`DELETE /sentinel/{symbol}` 同步。釘選不改變雷達排序。`/sentinel` 頁合併顯示每檔命中的全部風險警報，包括收盤低於 MA20、跌破當日新鮮的 60 日低點或大量 AVWAP、三大法人淨賣超達當日成交量 5% 及 Wave 1 個股排雷紅燈。排除 `breakout_20d` 錨點和大盤共通警示。

主清單與抽屜研究卡合併 `risk_labels` 及 `score_breakdown.risk_penalties` 的已知排雷規則，按顯示文字去重。即使沒有一般風險標籤，本業虧損或營收重摔的扣分仍以紅色「本業或營收警訊」顯示。

Wave 1 的 `StockStructureChart` 位於抽屜價位座標條下方。目前 `input_snapshot.replay_input.record.price_history` 只存日期與收盤價，抽屜依既有快照顯示歷史收盤折線。資料足夠時疊加 MA20／60、`phase1_avwap_context` 中新鮮可用的 AVWAP 與 `indicators` 的支撐壓力線。少於兩筆有效日線時保留關鍵價位文字。只有快照提供完整開高低收時才畫日 K，缺量的日期不補零。使用者可前往單股完整分析查看日 K 與量能。

Wave 3 單股分析將 `STRATEGY_VERSION = "3.0.0"` 升為 `STRATEGY_VERSION = "3.1.0"`。`position_risk_plan`、`red_flags`、`technical_indicators.chart_bars` 與 `redTeamPrompt` 複製功能由 `/analyze` 提供。開啟雷達抽屜只讀此次候選快照，不另查單股分析，也不改動雷達評分版本。

1. 保留後端排序及 bucket 篩選。列表與抽屜研究卡直接顯示四捨五入的綜合評分，主列不顯示 `bucket_scores` 子分數或規則代碼。
2. 高風險標籤需在列表直接可見，不能只藏在詳情。
3. `repeat` 標的需顯示連續天數，避免使用者誤以為每日都是新訊號。
4. 空狀態需說明是「今日沒有通過濾網的高品質 setup」，不是系統失敗。
5. 試驗版 AVWAP 脈絡僅能在 detail drawer 作為 trace 顯示，不得在列表卡或排序文案暗示推薦、勝率或交易指令。

---

## 12. 排程與運維

### 12.1 GitHub Actions 到 Cloud Run

`ZEABUR_BACKEND_URL` 沿用原有 secret 名稱，正式入口指向 GCP Cloud Run。

一般排程依下列順序執行，時間均為台北時間。

1. 台股收盤且資料源更新後，GitHub Actions 以 cron 觸發。
2. Scheduled run 用 Actions run API 的原始 `created_at` 回推 `github.event.schedule` 對應的 UTC cron slot，得到不受啟動延遲或 Re-run 時間影響的 immutable `run_date`。手動執行可指定 `run_date`，未指定時則使用原始 `created_at` 對應的台北日期，保證 Re-run 不改日。
3. Workflow 一般 step 先呼叫 `/internal/daily-radar/market-session`。週末、國定假日、颱風停市等明確 closed 結果會讓 scheduled pipeline 與一般手動 step skip；provider 異常或無法判斷時 fail closed。手動 `refresh-market-bars`、`backfill-institutional-flows` 與唯讀 `replay-institutional-universe` 是 maintenance exceptions，可在目前 `run_date` 休市時依明確歷史日期執行；replay 的完整 JSON response 以 14 日 GitHub artifact 保存，即使 calibration gate 因資料不足失敗仍可下載診斷。
4. Wave 3 在開市日 16:52 嘗試初版快報，同一交易日的上市與上櫃法人、最終行情必須齊備。17:52 補位先等傳統模式的 `refresh-market-bars` 或 durable 模式的 `durable-radar` 結束，再檢查雙市場歸檔是否齊備。兩輪都保留初版快照供網頁顯示，不呼叫 `notify-early-discord`。初版不建立 `DailyRadarRun` 或 `DailyRadarPreparedRun`，不列入正式就緒檢查、歷史排名或驗證。21:37 這輪結算發布融資覆核版後，以初版前五檔對照正式入池名單並列出退榜原因與新進前五檔。
   - 16:52 由初版快報先刷新一次市場事件，21:37 由獨立工作刷新。上市、上櫃的處置及注意公告各自採用最近一次成功的 35 日區間報表。完整更新後，撤回或更正立即生效。單一來源失敗時，只有該來源沿用有效期內的舊證據。除權息預告只提供當下清單，重刷其他日期時跳過兩個預告來源，保留原日快照與成功收據。
   - 處置股由 `disposal_stock` 排除，與 `fundamental_loss` 同列候選池的 `signal_filtered`（訊號未達標），單股分析降為觀望且部位為 0%，哨兵顯示嚴重警報。注意股與近 10 個日曆日除權息預告屬警示，雷達分別以 `risk_attention_stock`、`risk_upcoming_ex_dividend` 扣 4、3 分。預告不作為已實現股息。
   - 開市時 Action 才以分段 schedule 呼叫正式後端 internal endpoints，所有 step 都明確傳入同一個 intended `run_date`。排程為 17:37 `refresh-institutional-flows`、17:52 `refresh-market-bars`、18:07 `prepare-universe`、19:07 `refresh-avwap`、20:07 `refresh-lending`。21:37 `refresh-full-margin` 成功後由 `evening-close-and-publish` 接續 `refresh-ohlcv` → `refresh-managed-raw-data`（失敗仍繼續）→ `refresh-market-context` → `run-scoring` → 發布就緒檢查。另保留 22:37 `refresh-raw-data`、23:37 `refresh-market-context` 與隔日 00:37 `run-scoring` 作為補跑。21:37 與隔日 00:37 的評分結果照常發布至網頁，兩輪排程都不通知 Discord。
5. 核心刷新步驟共用 `daily_radar_prepared_runs` 中的選股結果，不得重選。AVWAP 快照限支援的上市、上櫃股票，只保存市場證據。
   - Wave 2 的 `phase1_avwap` 在 `refresh-avwap` 與佇列的 AVWAP 工作合併所有活躍、未刪除帳號的台股釘選。額外標的缺資料不阻擋雷達發布，也不擴大借券、融資融券或評分範圍。`/analyze` 僅額外讀取本人釘選的快照。
6. `run-scoring` 只讀 DB cache/snapshot；若 institutional-flow archive、lending、full-margin、OHLCV、market context 任一步未完成，回 `409` 並拒絕發佈 candidate。AVWAP 是 optional evidence step，失敗時不阻塞 scoring，但 `phase1_avwap_context` 必須保留 `freshness = missing` 與具體 `missing_reason`。
7. 台灣時間週二至週六 07:07 對前一個 intended trading date 依序補修 `refresh-full-margin`、`refresh-ohlcv`、`refresh-avwap`；full margin 與 OHLCV 完成後才呼叫 `run-scoring`。無論前段 HTTP、payload 或 scoring 是否成功，都繼續執行獨立的 `refresh-managed-raw-data`。任一步仍不完整時 repair monitor 維持失敗，不能以後續成功覆蓋前段錯誤；public read 透過同日期最新完成 run 看到補齊後版本。
   - `DAILY_RADAR_RELIABILITY_ENABLED=true` 時改用持久化佇列。`jobs.py` 的同日門檻為 21:15 `full-margin`、21:20 `ohlcv`、21:25 `managed-raw` 與 `market-context`、21:30 `scoring`。這些時間表示最早可執行時間，仍須符合資料依賴。Radar 每小時 07 分與 37 分（`7,37 * * * *`）可續跑已登記的工作。
   - 兩種模式都只在隔日表定 07:07（`7 23 * * 1-5`）最後一輪補修結案後嘗試呼叫一次 `POST /internal/daily-radar/notify-discord`，同輪處理正式摘要與釘選哨兵警報。手動執行 `run-scoring` 或 `repair-avwap-and-rescore` 仍可觸發通知。持久化佇列在 21:37、00:37、07:07 都要求 `--require-lanes publication`，只有 07:07 排程及上述手動工作成功後才嘗試通知。
   - 一般模式的 `repair-avwap-and-rescore` 將 `stale_data` 視為評分步驟完成，只有評分回傳 `completed` 且交易日與台股市場相符時才嘗試通知。AVWAP 或 managed raw data 補修失敗時仍可通知，監控仍回報失敗。
   - Discord 僅推播指定市場、交易日的最新 `completed` 公開版本。若最新公開版本為 `stale_data`，不回退至舊版本。同日重跑即使產生新 `run_id`，摘要與上次送達的內容相同就不重發，除非指定 `force=true`。未設定 webhook 或推送失敗均不回滾發布。
   - 公開摘要已送達後，另依 `DISCORD_SENTINEL_OWNER_USER_ID` 或 `DISCORD_SENTINEL_OWNER_EMAIL` 發送單一擁有者的哨兵摘要。專用 `DISCORD_SENTINEL_WEBHOOK_URL` 未設時會送往原頻道。兩則摘要獨立去重。
   - 台股退榜且缺少當日有效技術資料時，追蹤摘要可用本地已定稿、未還原日線補算。個股必須涵蓋含當日的最近 21 個市場交易日，收盤價與成交量有效，且相鄰收盤跳動均小於 25%。MA20 取最新 20 日，前高與平均量取當日以前 20 日，均量大於零才計算量比。歷史不足時仍可依當日行情及法人資料判斷收黑與轉賣。
   - 摘要包含市場狀態、可用廣度與當日入選 Top 5。優先列出 `new`、`upgraded`，再依分數由高到低、代號由小到大排序，附類別、收盤、MA20 或前低以及風險。另取前 5 個公開交易日各日按分數排名的 Top 10，按股票去重。初篩失效、跌破 MA20、法人轉賣達成交量 5% 或退榜走弱優先於帶量突破前高（量比至少 1.2）與評分升級，轉強／轉弱各最多 5 檔。
8. 前端 `GET /daily-radar/latest` 顯示最新完成版本。
9. `.github/workflows/daily-radar-validation.yml` 在台北時間週二至週六 02:22 執行前一交易日期的 5 / 10 / 20 / 40 / 60 交易日窗口驗證，06:52 補修。durable 模式在定日排程以外的每小時 22 分與 52 分續跑驗證，平日 16:52 和 17:52 留給 Radar 初版快照與行情歸檔。續跑保留原工作 ID、來源退避和 cursor，發布與驗證各自領取到期工作。它不參與 publish transaction；失敗不回滾已發布結果，但 workflow 必須失敗以暴露資料缺口。
10. 同一市場與 `run_date` 有多次公開 run 時，forward validation 與月報只採最新 run，避免 rerun 被誤當獨立樣本。
11. `.github/workflows/monthly-analysis-calibration.yml` 每月 6 日分別保存上月兩軌報告至 `shared_background_contexts`，同市場、月份、軌道重跑會更新原紀錄。登入後以 `GET /daily-radar/calibration/monthly` 查詢摘要、JSON 與 Markdown。另輸出保留 30 天的 AES-256 加密 Actions artifact。月報只選 5 / 10 / 20 日三個窗口皆已完整評估的最近六個月份，前五個 training、最新一個 holdout，並以 `run_date` 做固定 seed block bootstrap。
12. 月報 watermark 使用 DB aggregation；cohort 決定後只載入所選六個月份的 candidate / replay / validation detail。Daily Radar 與一般分析透過各自 adapter 共用中立 forward-validation core，並由共用 planning service 統一 benchmark-first refresh 與 evaluation-readiness 排序；不得讓 feature-specific scoring 或 ORM 依賴流入 core。Forward-validation outcome 語意變更時必須升級 `validation_version`；月報預設只讀目前版本，舊版本僅供歷史稽核，不得混合聚合。
13. `min_sample_count` 以各 5 / 10 / 20 日窗口的 distinct candidate 計算；training 固定至少 20 個 `run_date` blocks、holdout 至少 5 個 blocks。同日多檔股票仍屬同一 bootstrap block。
14. Replay coverage 必須整體與逐月達 90%；eligibility 必須驗證 schema、current scoring/rule/config versions、baseline config、record identity/date、必要 scoring fields 的有限數值、data dates、accepted prefilter 與 technical profile，只有 `schema_version` 或型別正確的空容器不足以證明可回放。結構驗證通過後，baseline replay 必須逐 candidate 重現原 production 的 observation score、primary/secondary buckets、bucket scores、risk labels 與 matched rule IDs；任一不一致都以 `baseline_replay_mismatch` 排除。`replay_input_incomplete` 與 mismatch 可留在診斷報告，但 coverage 未達標時不得輸出可自動修改資格。涉及排名與 counterfactual 的治理另要求每個交易日／窗口 replay ranking pool 100% 完整；即使 coverage 已達 90%，只要缺一個候選也必須輸出 `ranking_pool_status = incomplete`、`replay_ranking_pool_incomplete` 並 fail closed；空 cohort 使用 `not_applicable`／`not_applicable_no_cohort`，不得誤報資料缺漏或假裝執行 ablation。單一交易日／窗口最多接受 250 個候選；跨 cohort 另限制 estimated scoring calls 不得超過 300,000、candidate-config bootstrap row-iterations 不得超過 220,000,000。任一超限皆使用 `capacity_exceeded`／`replay_workload_limit_exceeded`，並在 scoring 前停止 replay，避免正常形狀但累積過大的歷史資料拖垮同步月報。
15. Replay identity 必須要求 validation row 的 `signal_date`、candidate snapshot 的 `record_date` 與 replay record 的 `record_date` 三者完全一致；core `data_dates`、price history、market context 與 benchmark dates 也都不得晚於該日期。任一缺漏、不一致或未來日期都以 `replay_input_incomplete` fail closed，錯日期的 forward outcome 不得進入 candidate config 或 counterfactual governance；live prefilter/scoring 同樣把負 freshness lag 視為 data gap。
16. Actions artifact retention 為 30 天，必須每月下載並自行保存；報表本身不直接建立 PR 或修改 production scoring。
17. `daily-radar-rule-review-v6` 的 rank replay 必須為最新公開 run 的每個 candidate 建立 5 / 10 / 20 日完整池，缺少 validation result 時以 `status = missing` 保留，再先以同日完整 candidate pool 決定 Top 20，最後以 candidate ID left join validated outcome；缺少 outcome 的原 Top 20 不得被第 21 名遞補。Baseline replay 在同一份月報內只計算一次，candidate config 與 ablation 共用結果；同一 config 下每個 candidate 只執行一次 scoring，再把結果投影到三個 outcome windows。Training mean bootstrap 先將 validated selected rows 預聚合為每日期 sum／count，再重抽 block statistics 以降低 CPU／記憶體成本；每次抽樣的 before／after mean 仍各自四捨五入至四位後才計算 delta，保持既有 eligibility 邊界。Resampling block 採完整 before／after training date 交集，沒有 selected rows 的日期不得從 block universe 消失。每個 active ablation 還必須依 baseline primary bucket 固定 cohort 輸出 bucket-specific selection membership、bucket migration 與 excess-return delta，ablation 後不得改用新 bucket 重組樣本。
18. Prefilter 必須全量保留非公開 shadow pool，不得再用 candidate limit 截斷：candidate limit 之外仍具完整資料的 accepted rows，以及因 overextended／weak structure／margin crowding 等業務規則被拒絕、但資料仍完整新鮮的 rows，皆歸入可比較的 `shadow_cohort = comparable`；只有 low-liquidity／min-price 等硬 eligibility 拒絕列歸入 `shadow_cohort = eligibility_audit`，不得拿來計算漏選率；`data_gap` 與 `stale_core_data` 不得進 shadow。Public radar、cooldown、calibration ranking 與 rule governance 只讀 `selected`；forward validation 的既有 bucket／rule／risk／ablation 聚合也維持 selected-only。
19. Shadow selection diagnostics 必須逐 5 / 10 / 20 日分開呈現絕對正報酬與 benchmark outperformance，且名稱需明確限定為 observed comparable pool 內的 conditional precision／recall／shadow miss share，不得宣稱全市場 recall／false-negative rate。報表必須按 selected、comparable shadow、eligibility audit 揭露 attempted／validated／skipped counts、rates 與 skip reasons；production report 以已持久化的固定日期 cohort 聚合，due rerun 不得因本批新增窗口不同而改寫既有窗口指標。Validated rows 的 target date 不得晚於 report as-of；skipped rows 必須持久化 evaluation as-of，舊資料缺少此欄位或 evaluation as-of 晚於 report as-of 時一律 fail closed。
20. Rule-group ablation 必須使用同一份 replay input 分別執行 baseline 與「排除該 group live-score rule codes」的 counterfactual scoring；只有 `driver`、`confirming_evidence`、`risk_modifier` 可消融，context-only / deprecated 群組輸出 `not_in_live_score`，不得產生 `keep_group` 假建議。舊的命中／未命中分組只保留為 `co_occurrence_summary`，不得再稱為 causal ablation。
21. Candidate config 的 holdout gate 必須分別檢查 5 / 10 / 20 日 excess return 與 downside 非劣性；任一 horizon 缺樣本或退化即不得標記 eligible。報告仍只提供建議，production scoring/ranking 的版本變更必須人工核准。
22. 同一 bucket 內屬於相同訊號家族的正向規則必須套用 family cap，避免 MACD／KD／RSI／乖離或量能／OBV／MFI 等高度相關證據重複堆高分數；負向規則維持完整扣分。Score breakdown 與 matched rules 必須同時保留 family、raw adjustment、effective adjustment 與 capped points，讓 replay 與人工 review 可重建實際分數。

內部端點需使用 internal token 驗證。token 放在 GitHub Actions secrets 與 Cloud Run 的 Secret Manager 設定，不寫入 repo。

Phase 2A 另有獨立 workflow `.github/workflows/daily-radar-chip-context.yml`，可呼叫 `POST /internal/daily-radar/chip-context/update`。每日正式 Daily Radar pipeline 已把 `lending` / `full_margin` 拆成不同小時的 refresh endpoints，確保 FinMind 免費 token quota 不會被同一小時集中消耗；獨立 workflow 仍保留為 shared context 維護與週頻 `weekly_major_holders` 更新路徑。本機 script 只能作為除錯輔助，不是正式更新路徑。週頻 `weekly_major_holders` 在台灣時間週日 07:30 排程更新。

#### Validation 續跑與稽核

每輪 validation 續跑最多使用 300 次 advance 請求、20 分鐘。定日截止檢查最多使用 2,000 次 advance 請求、25 分鐘。先讓各到期日獲得第一次一般請求，以便盤點或恢復資料來源。當多個日期仍可執行，每四次派工優先給最新日期兩次、最舊日期一次，另一次給本輪分配次數最少的日期。某日期暫時無法執行時，其他日期可使用空出的次數。後端保留一個一般執行位置與一個驗證窗口專用位置。支援批次的後端每次請求最多處理八個窗口。開始後滿 45 秒就停止領取下一個，進行中的窗口可繼續完成。每個窗口各自領取租約、核對證據並提交，逾時後可從尚未完成的窗口接續。

初次盤點完成後，定期稽核保存自己的候選游標。跨輪稽核會保留已排入的窗口，候選輸入或交易日曆變更時才重新建立對應計畫。指定日期的 readiness 分別列出兩種報酬口徑當日到期數、其中已結案數、總缺口與最早尚未結案的目標日。交易日曆不足時，報表將當日到期數與結案數標為未知。續跑紀錄的 `settled_windows` 是該次工作收到伺服器確認的結案數。中斷時應以資料庫盤點核對剩餘量。

### 12.2 突破前觀察診斷

現有 `daily-radar-forward-validation-v2` 的訊號日收盤價、5／10／20 交易日報酬、benchmark、MFE／MAE 定義維持原契約；Daily Radar 排程另擴充 40／60 日窗口並執行獨立的次日開盤研究口徑。Daily Radar adapter 在新 validated outcome 的 JSON 內另存 `observation_diagnostic`，其獨立版本為 `daily-radar-observation-v1`；一般分析 adapter 不加入此診斷，不新增資料表或 migration。

Forward-validation 的候選查詢僅投影報告分類、固定價位、版本與 benchmark 身分所需欄位；已保存窗口排除及寫入身分核對不得重新載入完整 `input_snapshot`。Raw 價格只讀 final rows 的 symbol／technical，以每批 128 筆串流、依 symbol 與 record_date 合併；同日 OHLC 衝突證據須跨批次保留，歷史價格僅保留請求日期範圍。Prepared benchmark 僅投影 benchmark JSON。共用 planning service 保留 benchmark-first 順序，缺漏股票每批最多 32 個循序補抓，失敗直接中止，不以空值或重試吞掉錯誤；Daily Radar 全部結果仍在單次交易提交，批次補抓不產生部分提交。

Daily Radar 維護 endpoint 在候選／raw 價格／benchmark 載入、窗口判斷、已保存窗口排除、每次 provider 補抓、評估、寫入、報告重建與 commit 前後記錄同一 run ID、as-of date、耗時、資料量與程序記憶體。Linux `rss_bytes` 為當前 RSS，`peak_rss_bytes` 為程序生命週期峰值，不能解讀為單次請求專屬峰值；非 Linux 無當前 RSS 時列 null。紀錄不包含候選內容、價格 payload 或 token。HTTP completed 仍只代表本次請求完成；正式環境記憶體改善需以部署後量測確認。

1. **觀察起點**：採同一 symbol 與 scoring／rule／config／selection version 的可用公開紀錄首次 selected 日期。查詢評估區間之前的歷史時，只投影 ID、symbol、日期及版本，不讀整份歷史 snapshot。先選同日最新 `completed`／`stale_data` run，再讀候選；即使最新 run 為空，也不得回取舊 run。Shadow、failed、superseded 與未來日期不建立起點；重複入選標記 `not_first_observation`，不重算新機會。缺起點證據標記 `origin_unknown`，不得將 bounded query 第一筆當成首次。
2. **固定價位**：使用首次入選 snapshot 的 `indicators.support_level`／`resistance_level`，不以後續價格重畫區間，也不以 MA20／MA60 補缺。需為有限正數、支撐小於壓力、入選 OHLCV 日期一致；若有 technical indicators 日期，也需同日。入選收盤已高於壓力或低於支撐，分別列 `already_broken_out`／`already_invalidated`，不計提前辨識成功率。
3. **確認與失效**：在 benchmark 定義的完整 5／10／20／40／60 日窗口中，連續兩個交易日收盤嚴格高於固定壓力，第二日為 `confirmed`；確認前先收盤嚴格低於固定支撐則為 `invalidated`，之後即使突破也不改判。盤中穿越與收盤等於價位均不觸發。窗口最後一日僅首次站上壓力時，該窗口仍是 `unconfirmed`；不得借用窗口外或 as-of 之後行情確認。
4. **等待風險與提前天數**：`lead_trading_days` 為首次入選至確認日經過的 benchmark 交易日數。`waiting_max_adverse_excursion_pct` 以訊號收盤價為基準，取下一交易日至確認／失效當日（含當日）的最低價；無事件則取完整窗口，沒有下跌為 0。此欄位是等待期間價格風險，並非模擬實際交易報酬。
5. **資料完整性**：行情缺交易日、OHLC 不合理、同日行情衝突或缺固定價位，均為 `insufficient_data`，不算失敗。Raw snapshot 載入與共用價格合併在同日共有的有效正數 OHLC 值不同時，保留 `ohlc_conflict_fields`；相同數值或補齊原缺欄位不算衝突，後續一致資料、空標記或再次合併不能清除已發現的衝突。診斷也直接比對未合併的重複 OHLC 列；目前窗口內的衝突回報 `candidate_history_gap_or_invalid_ohlc`，窗口外的衝突不阻擋該窗口。此證據僅加入價格處理資料，原數值合併優先順序、一般分析及原 v2 報酬計算保持相容。原報酬窗口若 skipped，沿用原 skip reason，不產生觀察事件。既有 v2 結果若缺本診斷，報告揭露 `missing_diagnostic_count`；due 模式不因此重新評估已完成的舊結果，也不因本次衝突偵測修正自動重算已保存診斷或回填 production。
6. **研究名單比較**：報告新增 `observation_diagnostics`，按 scoring／rule／config／selection version 分組，再逐窗口列 `all_selected`、`top_3`、`remaining_after_3`、`top_5`、`remaining_after_5`。先以完整當日 selected 清單的原分數與 symbol 決定排名，再接 outcome、排除重複入選及尚未成熟的新觀察；不得用低順位遞補缺 result 的前順位。DB 載入保留 run 的 `candidate_count` 以查核名單完整性。確認率／失效率的分母僅含有效首次觀察，依下列覆蓋分級決定是否揭露。報告同時揭露未成熟、重複、已突破、缺資料數量，以及 evaluated distinct symbol／signal date 數。部分有效樣本的等待風險／提前天數平均值明確限定為 `evaluated_first_observations_only`，不宣稱完整母體成效。

```mermaid
flowchart LR
    A[首次入選：固定支撐與壓力] --> G{資料與窗口齊全？}
    G -->|齊全且成熟| B[按 benchmark 交易日評估]
    B --> C{窗口內先發生什麼？}
    C -->|連續兩日收盤高於壓力| D[confirmed]
    C -->|先收盤低於支撐| E[invalidated]
    C -->|完整窗口無事件| F[unconfirmed]
    G -->|尚未成熟| H[等待評估]
    G -->|缺價位或行情| I[insufficient_data]
```

驗收包含：單日／盤中突破不算確認、跌破支撐優先結束、窗口外行情不洩漏、等待風險停止於事件日、查詢區間前首次入選、同日空批次不復活舊候選、版本分組保留原每日排名、缺 outcome 不遞補，以及原報酬欄位逐項相等與持久化冪等。

#### 網頁查看入口

「盤後觀察雷達」預設顯示「觀察名單」，另提供「驗證結果」分頁；首次進入時以 `GET /daily-radar/validation` 讀取最近 90 個日曆天的已保存統計。樣本期間可切換 90／180／365／1095 日，預設 `lookback_days=90`。切換期間等待回應時，頁面保留前一次成功讀取的數字及其樣本日期，回應抵達後一併更新。

GET 會依市場、查詢日、樣本期間、回應版本及來源資料指紋比對程序快取與預計算快照表 `daily_radar_validation_read_snapshots`。未命中時從已保存資料計算回應，整個 GET 只讀資料庫。驗證排程收尾透過內部端點 `POST /internal/daily-radar/validation/warm-snapshots` 預熱四種期間，驗證結果提交後亦可預熱。預熱失敗會留下警告，已提交的驗證結果仍可讀取。

- 追蹤窗口預設為 **10 個交易日**，可切換 5／10／20／40／60 日與每日前 3／5 檔。頁面顯示突破確認率、突破前失效率、已突破樣本平均提前天數及有效樣本平均等待最大不利波動，並列優先、其餘與全部候選。切換窗口使用已讀取的資料。
- 每個策略的 `recent_examples` 依窗口列出完整每日公開入選池中已結案的首次觀察。按入選日由近到遠、同日依原排名與股票代號排序，第 1–3、4–5、6 名以後各最多取 10、5、5 筆。實例只讀已保存的結案診斷，同檔同窗口有通過驗證的次日開盤未還原價格研究時才附報酬與超額報酬，缺值為 `null`。
- 不同策略版本分開呈現，預設選最新公開入選訊號的策略；頁面揭露樣本範圍、策略入選期間、查詢日 `as_of_date`、統計基準日 `effective_as_of_date`、最後已保存驗證日期及可用交易日資料截止日。官方日曆涵蓋查詢日時，以查詢日為基準。日曆落後 1 至 14 個日曆天（含）時，基準日對齊最近已確認的日曆截止日，介面並列兩個日期。落後超過 14 天、日曆缺失或衝突時，基準日為 null，須有日曆證據的成熟度判定維持關閉。
- 每組揭露異常缺漏數 `data_gap_count` 與合法市場事件排除數 `excluded_event_count`。後者包含拆併股（`stock_split_in_window`）、除權配股（`stock_distribution_in_window`）、現金減資（`cash_reduction_in_window`）、目標日停牌（`target_session_suspended`）及終止交易（`trading_terminated_in_window`）等。次日開盤進場（`next_open`）若有官方證據確認進場日停牌（`entry_session_suspended`）或無成交（`entry_session_no_trade`），也計入市場事件排除數。這些已確認事件跳過比較，不列入異常缺漏或有效覆蓋率的分母。尚未滿期與重複觀察各自計數。
- `coverage_ratio` 為有效樣本數除以應可評估樣本數 `evaluable_count`，分母為零時留空。可比較且有有效樣本時，零異常缺漏標示「完整」（`complete`），有缺漏但覆蓋率 ≥85% 標示「部分樣本」（`partial`）與百分比，兩者皆顯示有效樣本的確認率及失效率。覆蓋率 <85%、排名不完整或無有效樣本等情況為 `insufficient`，比率留空；有缺漏時顯示「資料不足」，無缺漏且尚無有效樣本時顯示「尚待累積」。平均提前天數和等待風險僅描述已取得的有效樣本。
- 交易日證據不足時明確說明無法判定未計算樣本是否滿期；缺日期的 calendar 不得將已保存成熟結果誤判為尚未成熟。載入、首次失敗重試與保留上次結果的更新失敗有獨立畫面；刷新不清空既有統計。
- 桌面顯示對齊數值的比較表，窄螢幕可在表格內左右滑動，頁面本身不得水平溢出。分頁支援鍵盤切換，篩選按鈕揭露選取狀態。

### 12.3 運維要求

| 項目 | 要求 |
| ---- | ---- |
| Idempotency | 同一 `run_date` 重跑需覆寫或建立新版本，策略需明確 |
| Observability | 保存 universe count、prefilter count、candidate count、錯誤摘要 |
| Partial failure | 單一資料源失敗不得讓全流程無聲失敗，需標示 data gap |
| Request budget | TWSE `T86` / TPEX `3itrade_hedge` 各用一次 market-level 查詢歸檔法人日報，live universe 只讀 archive 並建立四條分法人 tracks；selected symbols capped 250；AVWAP / lending / full margin 拆成不同小時；正式 AVWAP refresh 使用本次 prepared selected symbols 與活躍帳號的台股釘選；先讀有效官方未還原歸檔，不足時上市 `.TW` 走 TWSE `STOCK_DAY`（每檔最多 2 路月份請求），明確 403 會停止當次 refresh 後續 TWSE 請求並切至 FinMind 完整窗口；上櫃 `.TWO` 由 FinMind 補取，非支援 symbol 只記 skipped reason；lending / full-margin 只對 selected symbols refresh 並重用同日 fresh cache；yfinance 只對缺少 final row 或 candidate/replay 必要資料的 selected symbols 做一次 batch download，並回寫 prepared universe 技術面 tracks；台股大盤使用 `TAIEX` 及官方 `TPEX`，廣度讀本地歸檔；weekly major holders 由週頻背景 endpoint 更新 cache |
| Stale guard | 若核心資料日期過舊，run status 應標示 `stale_data` |
| Required-step failure | Daily Radar 正式分段 pipeline 對 institutional-flow archive、lending、full margin、OHLCV、market context refresh step 採 fail-closed；任一步不是 `completed` 時 `run-scoring` 回 `409`，不持久化 candidates。AVWAP 是 optional evidence step，非 completed business status 會在 workflow log 顯示 missing symbols / missing reasons，candidate detail 以 missing caveat 呈現；獨立 chip-context workflow 對非 completed 業務狀態 fail job 以利監控 |
| Background labels | `background_context_labels` 只描述背景脈絡與資料完整度，不作為 score driver、交易 action 或 portfolio recommendation |

---

### 12.4 次日開盤候選池研究

驗證頁提供「次日開盤起算」及「訊號日收盤起算（歷史口徑）」切換。新 API 的研究欄位可用時預設次日開盤；舊 API 沒有研究欄位時繼續顯示歷史比較。樣本期間可選最近 90／180／365／1095 個日曆天。查看、切換與重新整理只讀已保存結果，不觸發正式環境補算。

- 新結果以 `daily-radar-next-open-price-v2` 保存；既有 candidate／window／validation_version 唯一鍵足以隔離兩種口徑，兩種 outcome 共用既有資料表，不覆寫 signal_close 的 `daily-radar-forward-validation-v2`，也不變更 scoring、選股名額、排序或月度 5／10／20 日治理 gate。
- 起點為訊號後第一個基準交易日真實開盤，終點為訊號後第 N 個交易日收盤。股票與基準使用同一起訖日，均明確請求 `auto_adjust=False` 的 OHLC；純價格報酬不使用入選 technical snapshot，也不加入現金股息。資料來源與口徑、起訖價格／日期及成本模型隨 outcome 保存。
- 已準備的 benchmark calendar 完整涵蓋時，以日期作為獨立交易日證據，缺 benchmark session 不得把終點順延；無完整 reference 時使用 provider 的 index calendar。開盤缺值、OHLC 衝突／無效、價格口徑或 corporate-action evidence 不明皆保留缺資料原因；不以收盤補開盤。期間含拆併股時暫不比較。未滿期不寫入失敗 outcome；行情年代明顯不足時保留 missing reason，不能冒充未滿期。
- 固定總成本情境為 0／0.5／1 **個百分點**：每筆股票價格報酬與超額報酬扣除相同假設成本，基準維持未扣成本的價格報酬。成本情境並非個人費率、稅率、實際滑價或成交績效。三種口徑各自統計有效樣本、覆蓋率及配對信賴區間。
- 純價格持有到期沿用 `cost_scenarios`。含現金股息總報酬 `total_return_scenarios` 將進場次日至期末已驗證的現金股息 `cash_dividend_in_window` 加到期末收盤價，再減進場價、除以進場價。所有來源一律排除進場當日股息，原欄位 `cash_dividends_excluded` 的計算維持不變。持有到期兩組都按盤中低價計算價格回撤。
- 觸及防守停損對照 `stop_loss_scenarios` 的支撐價須介於 0 與訊號日收盤價之間。必須有訊號日未還原行情或保存的未還原收盤價錨點，與候選收盤價差不得超過 0.005。缺少錨點、尺度不符，或進場日至期末有配股、除權、混合除權息等無法用現金平移的事件時，僅停損對照列為 `stop_basis_mismatch`。
- 防守位從進場日起隨純現金除息下調，從進場次日起累計股息。開盤觸及或跌破按開盤價退場，盤中觸及按平移後的防守位退場，其餘持有至期末。股息計至退場當日，退場後不累計股息或跌幅，回撤計入已取得股息。超額報酬仍與完整窗口的大盤價格報酬比較。
- 舊 `validated` 樣本缺含息結果時，優先採用 `cash_dividend_in_window` 或可核對的已鎖定股息明細。只有排除金額為零或來源全為 `official_reports` 時才直接採用 `cash_dividends_excluded`。正股息無法區分進場日與持有期時，含息組列為 `missing_total_return_dividend_dates`。
- 停損回放先核對交易日曆、訊號日與窗口內全部本地未還原定版行情，依 `validation_price_evidence.events` 逐日套用純現金除息。進場日股息只平移防守位。事件日期不在窗口交易日內，或非零排除金額與進場後股息合計不符，列為 `missing_stop_dividend_dates`。缺行情列為 `missing_stop_simulation_bars`，缺支撐列為 `reference_missing`。回放不改寫已保存結果。
- 對全部入池、每日前 3／5 檔、可比較未入選組別，按原始固定每日排名統計。顯示報酬／超額報酬中位數、超越基準比例、期間最深跌幅及跌幅中位數；跌幅相對次日開盤價，涵蓋窗口內盤中低點，最高為 0，不稱為峰值到谷值的最大回撤。最差 10% 平均報酬至少需 10 筆有效樣本，取 `ceil(n * 0.1)` 筆。缺資料不改為零，也不遞補缺結果的前順位。
- 表格上方列出全部入池的有效覆蓋率、完整度、未滿期／事件排除／異常缺漏數及可信度區塊進度。各組依第 12.2 節同一口徑計算，合法市場事件單獨排除。排名與基準可比較時，`complete` 和 `partial`（≥85%）揭露描述統計，部分樣本同時標上覆蓋率。跌幅另需足夠的風險資料覆蓋。低於 85% 或不可比較時保留空值，全部未滿期顯示「尚待滿期」，可揭露但未滿 10 筆時，最差 10% 平均報酬顯示「需至少 10 筆樣本」。
- 可信度針對「入池減可比較未入選的每日平均超額報酬差」。只用兩組皆有有效資料的同日，先對同日同股票重複觀察取平均，再股票等權、日期等權；與表格中各組不同日期組成的中位數是不同統計量。按 N 個連續基準交易日 moving blocks 同步抽樣 500 次，固定 seed 1729，以線性插值的 2.5／97.5 百分位給出 95% 估計區間。兩組皆為 `complete` 或 `partial` 且基準一致時，即顯示已配對日數、累積區塊數及可計算的每日平均超額差點估計。任一組為部分樣本時，以 `coverage_basis=partial` 標註估計基礎。發布 95% 區間另需至少 10 個完整且不重疊的配對日期區塊，且配對日期占期間交易日比例至少 80%。未達門檻時只顯示進度與已取得的點估計。相同固定成本在兩組差值中抵銷。策略版本不完整時保留描述統計，但不發布可信區間；缺交易日證據時，完整區塊數為 null，不冒充 0。
- 95% 區間反映這批已觀察樣本的區塊抽樣估計，不能保證獨立交易、因果效果或未來 alpha。沒有足夠滿期樣本時維持「樣本不足」，不調整門檻換取可發布數字。
- 研究頁交易日曆合併查詢期間內的 final 基準 raw data 與所有同市場、同基準的已保存 prepared histories；只串流讀取日期所需欄位，不以單份 120 天 payload 或最近 30 份限制歷史覆蓋。Prepared 日期不得超過其 run_date，來源與交易日期都不得超過查詢截止日。合併日期不合併價格、不呼叫 provider，也不推造休市日；訊號、已驗證終點或窗口交易日數不完整時仍顯示 `calendar_missing`。
- 新舊口徑各自檢查 calendar；研究結果的日期衝突不能改變舊版突破診斷的成熟狀態。舊結果不會因新版本自動回補；新結果需排程完成並等窗口滿期，歷史回補另行授權。

## 13. 測試需求

### 13.1 後端測試

| 類型 | 必測內容 |
| ---- | -------- |
| Unit tests | 前置濾網、bucket 判定、分數計算、風險扣分、冷卻邏輯 |
| Snapshot tests | 固定輸入資料產生穩定 candidate、內部 score breakdown 與 user-facing 觀察等級 |
| API tests | market-session fail-closed guard、法人 archive 完整/部分成功/非預期失敗、bounded/reentrant backfill、唯讀 segmented-vs-proxy replay、internal auth、prepare-universe 的 TW/TWO archive prerequisite、分段 internal endpoints、`/internal/daily-radar/run` 相容入口、`/daily-radar/latest`、日期查詢、symbol 查詢 |
| Persistence tests | run 與 candidate 寫入、重跑行為、依日期與 symbol 查詢 |
| Data freshness tests | stale data、缺法人資料、缺融資資料時的降級行為 |
| Calibration tests | 固定 fixture 重跑產出穩定 calibration report，並覆蓋 rank cutoff、bucket threshold、risk/overheat、relative strength 與 skip reasons |
| Background context tests | migration/model、repository upsert/read、internal updater endpoint、workflow request budget、分段 workflow 會在不同小時刷新日頻 selected-symbol context，且 background labels 不改 ranking |
| Workflow context tests | Scheduled Re-run 保留原始 cron-slot `run_date`；開市、休市與 provider 異常都有回歸覆蓋；scheduled pipeline 與一般手動 refresh 共用同一 run context guard，並固定驗證手動 `refresh-market-bars`、`backfill-institutional-flows`、唯讀 `replay-institutional-universe` 的休市 maintenance exceptions、明確日期輸入與不自動套用校準結果 |
| Background label tests | API/schema 可表示 labels、freshness、missing reason；移除 background context 後 score/ranking 不變 |
| Rule governance tests | rule registry coverage、context_only/deprecated 不可影響 score、同輸入 counterfactual ablation、partial v1 replay payload 不得通過、90% coverage 但 ranking pool 不完整時 fail closed、空 cohort 與 incomplete pool 狀態分離、baseline replay 共用、完整 candidate pool 先排名再接 outcome、monthly rule-review API、artifact workflow 基本檢查 |
| Weight governance tests | baseline config replay 等於 live score、舊 snapshot 標記 `replay_input_incomplete`、一次只移動一個參數與一個 step、risk / data-gap / prefilter 參數不會成為候選、5 / 10 / 20 日各自通過 holdout 非劣性 gate |
| Forward completeness tests | due mode 只處理成熟 5 / 10 / 20 日窗口、同日 rerun 去重、最新 run 缺 result 仍保留完整候選池、Daily Radar 與一般分析都以 5 / 10 / 20 日逐窗口 maturity 與 validated coverage 判斷 cohort |

### 13.2 前端測試

| 類型 | 必測內容 |
| ---- | -------- |
| Component tests | bucket tabs、candidate card、risk labels、detail drawer |
| State tests | loading、empty、error、stale data、completed |
| Copy tests | 不出現交易命令語言 |

### 13.3 手動驗收

1. 使用固定 fixture 跑出至少四個 bucket 各一筆候選。
2. 確認前端預設以觀察等級、風險標籤與命中規則呈現；分數拆解若存在，只在 advanced trace / detail 中顯示。
3. 確認重跑同一天不產生重複資料。
4. 確認缺資料時前端顯示 data gap，而不是高分推薦。
5. 確認所有文案維持觀察語言。
6. 執行 fixture calibration command，確認 report 可重跑、可 diff，且資料不足會列出 skip reason。

---

## 14. Deferred scope

MVP 不做以下事項：

1. 不在評分期間即時補抓借券資料。
2. 不做 weekly big-holder/shareholding radar。
3. 不把 `TaiwanStockHoldingSharesPer` 或 stockholder distribution 當每日訊號。
4. 不做完整產業相對強弱排名。
5. 不用 AI/LLM 做股票選擇或排名。
6. 不輸出交易命令、目標價或承諾式勝率。
7. 不改寫 `/analyze/position` 的持股診斷語意。
8. Shared evidence/context 已在 Phase 2C/2D 接入 `/analyze`、`/analyze/position`、portfolio diagnosis 與 lifecycle review；後續仍不可把它轉成交易 action、portfolio action 或 lifecycle verdict driver。
9. Monthly rule-review report 只輸出 automated recommendation；未經 human-approved versioned strategy update，不自動修改 live scoring、ranking、rule tier、scoring version 或 rule version。

---

## 15. Open decisions

| 決策 | 預設方向 | 需確認事項 |
| ---- | -------- | ---------- |
| 掃描 universe | live default 使用 multi-track selected universe | 是否後續擴展到完整上市櫃全市場掃描 |
| Top N | Stage 1 最多 250 檔，Stage 2 最多公開 100 檔 | 執行時間與外部 API 額度 |
| 流動性門檻 | 先用 20 日平均成交金額 | 實際門檻需用回測或人工抽樣校準 |
| 重跑策略 | 快照模式下，同日相同輸入重用完整發布，輸入變更時保留新舊版本 | 歷史版本保存期限 |
| 市場指數 | 先用加權指數 | 是否納入櫃買指數作上市櫃分流 |
| 通知 | MVP 先只做頁面查詢 | 是否後續加 email、LINE 或 webhook |
| Shared evidence consumers | Phase 2D 已讓 portfolio diagnosis 與 lifecycle review 以 read/reference 方式引用 shared context；lifecycle 使用 event-date point-in-time filter | Phase 2E release gate 驗證 shared context 不覆寫 action、verdict、classification 或 ranking |

---

## 16. MVP Definition of Done

1. GitHub Actions 可呼叫 Cloud Run 內部端點完成每日 run。
2. 後端可用 deterministic rule-based pipeline 產出候選清單。
3. 每筆候選都有 bucket、觀察等級或內部排序分數、風險標籤、規則解釋、market regime、relative strength trace 或缺資料原因、版本資訊與資料日期。
4. 結果可持久化並依日期、symbol 查詢。
5. React 前端可呈現最新 Daily Radar、bucket 篩選與細節抽屜。
6. 所有選股、排名與 bucket 判定不呼叫 LLM。
7. 文案符合觀察清單定位，不出現買賣命令式建議。


### 個股資格與恢復邊界（2026-10-15）

ETF、權證、特別股不納入候選、分析、raw pool 補抓或兩種 forward validation；歷史樣本保留稽核，但退出目前清單與成效統計。Analyze API／CLI 在快取及 provider 前套用相同個股資格，獨立主動式 ETF 持股追蹤保留，TAIEX 仍作比較基準。

市場法人報表完整度不採所有股票資料日期的交集；優先讀通過完整性驗證的官方 archive。個股短歷史保留 coverage／missing dates，後續 refresh 不可洗掉同日 evidence。next_open v2 要求候選 OHLC 日期等於 signal date；續跑舊版 retryable 視窗並回報剩餘 backlog，未清空不得視為 ready。缺行情時依完整保存交易日曆做有界官方 OHLC 補缺，逐日驗證企業行動證據，保留價格口徑檢查。Radar 月度規則治理亦排除歷史 ETF。06:52 validation repair 涵蓋兩種口徑；本次與累積 skip 計數分開，真正未解的來源缺口仍讓 monitor 失敗。細節見 backend API 規格的「個股研究資格與資料恢復」。


### Codex 晨間 AI 報告退役（2026-10-20）

晨間 Codex 個人分析需求已移除。`refresh-ai-evidence` API、手動入口、07:00 repair 的 AI 完整度檢查、完整 AI pool 的法人／基本面 materialization、專用匯出 CLI 與研究 skill 一併退役。歷史 raw rows、prepared step 狀態、job 與 Alembic migration 保留，不刪除資料。

22:37 `refresh-raw-data` 沿用 immutable `run_date`，依序執行 `refresh-ohlcv` → `refresh-managed-raw-data`。單段失敗仍收集下一段結果，最後以聚合失敗結束；保留 30 分鐘整體 deadline、單次 300 秒完整 HTTP deadline、同日回應及缺資料檢查與七天診斷 artifact。`prepare-universe` 不再預補 AI 報告用 EPS。07:07 repair 仍補修 full margin、OHLCV、AVWAP、scoring 與近期分析 raw data。06:52 獨立補修 signal_close／next_open validation；第一種失敗仍執行另一種，既有有界重試及失敗診斷保留。

07:15 官方基本面更新及有界歷史補查保留。新 managed job 取當日或以前最新 TW prepared selected symbols，加上最近 30 天 general 分析標的，不再查舊 AI raw pool；不納入 position cache、持股或關注列表。每批最多 10 檔、每輪最多六次請求，沿用 MOPS 優先、FinMind 備援、維護的七季 EPS／股利契約與缺資料分類。`raw_pool_date`／`radar_stage` request 參數停止接受（422），新 job 不帶 AI 日期／階段。舊 maintenance job 仍依凍結 symbols 與 server-owned cursor 有界續跑；舊 `radar_ttm_eps` job 保留但不進 maintenance queue，也不可由 maintenance API 續跑。provider I/O 不持有寫入交易，提交前重新鎖定並載入 job／cursor，資料與 cursor 原子提交。

scoring required steps、候選範圍與排名規則保留；單股分析、AVWAP、共用籌碼 context、兩種 forward validation 與主動式 ETF 持股追蹤持續運作。歷史財報版本的 first-observed 可見性不變，後續補查不回寫成歷史當時已知資料。

### 同日 OHLCV 有界恢復

OHLCV 與 managed raw-data refresh 先讀取缺漏標的及所需官方行情快照，再釋放讀取交易；外部行情與名稱補取期間不持有 DB 交易。OHLCV 寫入前重新鎖定 prepared run，核對同一 run、selected symbols 與 universe；輸入已變動則回傳 `daily_radar_prepared_run_changed`（409），不寫入舊批次結果。Raw rows、technical tracks 與 step 狀態在同一交易提交，失敗時一起回滾。Nightly runner 將 HTTP 狀態及回應解析錯誤同步寫入日誌與 artifact，保留 token 遮罩，不輸出無法解析的原始回應內容。

一般 adjusted batch 後僅對落後標的補抓一次；仍落後且有同日官方 final bar 時，先獨立驗證一次 Yahoo 原始還原依據，失敗才嘗試一次 repair。全部歷史、當日單位與因子連續性通過後只追加官方當日資料，原始歷史不變；歷史 fallback 共用同次原始回應。短歷史只在同日 final 證據完整時交給 prefilter 排除。`symbol_diagnostics` 同步保存至 refresh 回應及 prepared step，保留逐檔日期、final、缺欄位、恢復階段與拒絕原因，成功恢復亦保留診斷。未知缺口仍阻擋 scoring。

### 有官方證據的市場生命週期例外

上市股票的 `signal_close` 窗口遇到單一同日無償配股及配息時，證交所公告須列「權息」，明細須有正數現金股利與無償配股，員工紅利轉增資、有償增資及認購條款均須為零。依明細算出的除權息參考價與權息合計值須符合公告精度。逐月核對窗口內所有除權息、減資、面額變更公告，以及個股與指數行情原檔，並確認發布日及除權息前收盤價後，以 `stock_distribution_in_window` 結案，報酬留空。證據版本 `signal-close-mixed-distribution-v2` 保存實際現金、配股倍數與公告原檔，供寫入及後續查詢重驗。公告與明細矛盾時保留待覆核，明細來源暫時無法取得時可重試。

配股事件的 `bounded-distribution-decimals-v1` 精度判定保留官方每千股配股及每股現金的十進位文字。事件數值容差按雙方顯示精度的半個最小單位相加，官方股數最多容許每千股 0.05 股的捨入，Yahoo 股數倍數最多 0.00000005，雙方每股現金各最多 0.0000005；整數不放大容差，零現金必須維持零。Yahoo 股數倍數通過官方條款核對後，才可用來驗證配股前行情；官方事件值維持原值，完整窗口、來源、交易日、事件日期及逐日 OHLC 的既有檢查均保留。證據另存官方原始數值精度、Yahoo 事件值、實際容差及採用的行情比例；只有全部差異可解釋時才分類為 `stock_distribution_in_window`，不計入一般報酬樣本。

`data_sources/reviewed_market_lifecycle.py` 保存有版本與來源日期的官方事件證據，屬有界人工核實紀錄，不是完整或自動更新的證券主檔。新增事件必須保留官方來源、標的、事件日期及可見日期；未知標的或截止日尚不可見的事件維持原缺資料判定。目前保存精星（8183.TWO）的永久停止／終止上櫃公告，以及漢測（7856.TWO）於 2026-10-21 官方公司資料中的 2026-09-22 上櫃日期；後者不得提前用於 2026-10-20 或更早的查詢。

`signal_close` 只有在完整基準窗口已成熟、官方永久終止已生效，且窗口終點跨越停止交易日時，才將原本的 `missing_future_price` 分類成 `trading_terminated_in_window` terminal skip。保存公告與目標日期，不補造價格、不計入報酬樣本；已完成窗口不重寫。續跑只排除日期與事件證據均有效的 terminal 結果。這項判定不由一般停牌或 Yahoo 缺值推導。

AVWAP 只在官方上櫃證據已可見、掛牌日起至截止日的已保存基準交易日曆與官方 final 個股行情完整對齊，且所有價格檢查通過時，將不足 60 根的歷史記為 `insufficient_listed_history` skip。Snapshot 保留 `missing`、實際／所需根數、來源與事件證據，不產生 20／60 日錨點，也不以興櫃歷史補足根數。已知上櫃日期亦限制遠端 fallback 的請求與回傳範圍；若只有不足根數的遠端資料，無法證實完整官方歷史，仍記為 `daily_price_history_incomplete` 失敗。未知上櫃日期、交易日缺口或無效價格保留失敗判定。

兩種 validation 的本次 skip 與累積 skip 分開。`signal_close` 的 `current_run_gaps` 保存 candidate、標的、訊號日、窗口、目標日、缺少日期及 retryable 分類；workflow 遇舊版未提供這些欄位時顯示 `null` 並標記診斷不可用，不把缺少診斷解讀為空缺口。

### Validation 有界續跑與來源衝突

TAIEX 官方歷史補取遇到非 JSON、暫時性 HTTP 或連線失敗時，最多額外嘗試一次，仍共用單輪 64 requests／60 秒預算；保留來源 URL、HTTP 狀態、content type、嘗試次數與是否重試。有效 JSON 的日期／欄位／價格契約錯誤不以重試或寬鬆解析放行，失敗結果繼續在單輪快取，避免不同窗口反覆請求同一來源。

Workflow 對每種 return basis 各保留 15 分鐘預算，單次完整 HTTP request 最多 300 秒。`signal_close` 最多兩次；`next_open` 最多六次，依已提交結果續跑剩餘 retryable 視窗，剩餘數不再下降即停止。連續 transport 失敗最多兩次。每輪保留原始診斷 artifact、固定 `as_of_date`、剩餘數與停止原因；任一 basis 未完成仍回傳失敗，另一 basis 獨立執行。

`next_open` 即使 Yahoo 已補齊所需日期，仍比對該窗口可用的官方 final 歸檔；來源 OHLC 衝突保留原值與衝突標記，不覆寫成成功。已知窗口衝突優先回報 `conflicting_price_records`，同時保留缺少日期。`source_recovery_summary` 統計全部恢復診斷及錯誤原因，`source_recovery` 的 64 筆樣本優先保留錯誤並標明是否截斷；價格衝突提供有界的日期、欄位與兩側價格，預算耗盡另區分 request limit 與 deadline。Workflow 摘要列出錯誤樣本；舊後端缺少彙總時保留 `null`，不宣稱取得完整統計。

### 歷史驗證與交易日證據

Daily Radar production validation 以正式 TWSE 日曆固定窗口，缺少價格時不得順延目標日。prepare 保存市場開休市證明，DB-only scoring 拒絕缺少或日期不符的證明。休市日失效 run 及同日其他 revision 不進入公開候選、驗證、規則報告或首次觀察起點。

可信日曆與歷史結果一致性分開檢查；異常窗口以 `calendar_invalid_windows` 揭露並排除於有效績效，不能使其他窗口的成熟度判定整體失效。修補必須使用限定 IDs、不可覆寫的前後值 manifest、明確雜湊確認及可回復交易，診斷不足仍列缺口。操作與授權邊界見 [歷史驗證補修手冊](../daily-radar-history-repair-runbook.md)。

公開 validation 統計對 signal_close 與 next_open 均要求可信日曆及完整窗口身分。日曆缺失、證據衝突或未覆蓋該筆已保存目標日時，以唯讀投影標記 `official_calendar_unavailable`，不計入 evaluated_count 或有效績效，也不宣稱 coverage_complete。較舊但完整覆蓋已保存窗口的日曆仍可驗證歷史報酬；新增候選或其他未覆蓋窗口不取消已覆蓋窗口的資格，但它不足以判定本日缺失窗口尚未成熟。完整窗口身分可使用現行摘要或舊版保存的完整 session_dates，不從目標日或稀疏行情反推；診斷不足另列缺口，不單獨改寫有效報酬。

公開讀取一次載入截止日可見的日曆證據，再依每個信號日選擇既有完整 proof；較早候選落在 proof 起點外時，不取消其他已覆蓋窗口的資格。每份選中的 proof 仍檢查整段開休市一致性，出現衝突不退回較舊 proof，也不合併不同 proof 的 sessions 補造覆蓋。未保存結果的成熟度另外要求覆蓋本日的可信 proof，不能以舊 proof 的尾端把已成熟窗口誤判為尚未成熟。

觀察診斷先讀取已保存結果：有效診斷、診斷不足與 skipped 均保留各自分類，不被近期較窄日曆改判成未成熟。只有缺結果且信號日也在本日可信日曆內，才可依剩餘 session 數判定未成熟；日曆起點晚於信號日仍列缺口。

### 已發布窗口的本機歷史更正

歷史重驗使用發布日的交易所收盤價，沿用原到期日。原報酬與原觀察診斷均保留，更正績效另存於 `outcome.historical_repair.publication_close_correction`。原始四價可與較早交易日核對時記錄該日，只有收盤能核對時記錄此限制。無法辨識原行情來源的更正永久標示 `original_quote_source_unverified`。觀察使用當時發布的支撐與壓力。

交易所收盤與公司行動原檔決定更正後的價格序列。除權息後的行情換回發布日計價單位。整日停牌須有交易所證明；窗口內略過該日觀察，保留原到期日。到期仍停牌時，更正結果記為 `target_session_suspended`，報酬留空。次日開盤窗口若只受窗口外的減資影響，核對原始拆股事件與窗口內價格後，按當期實際成交價計算。

本機工具 `backend/scripts/replay_daily_radar_window_corrections.py` 接受指定的更正清單、SHA-256 與證據檔案。預設 `verify` 在本機還原副本的交易中重播並回復；`apply` 或 `rollback` 可套用或還原同一個清單。工具核對還原副本身分、候選版本、原結果、交易日曆與原檔內容。
