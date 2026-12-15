# Specs 目錄導覽

> 目的：降低規格文件數量，讓每份文件有明確職責。新增需求前先確認是否能放入現有文件。
> 最近同步：2026-12-14。已落地的決策與資料契約由下列規格維護。

## 文件地圖

| 文件                                           | 內容                                                | 何時更新                           |
| ---------------------------------------------- | --------------------------------------------------- | ---------------------------------- |
| [技術架構](ai-stock-sentinel-architecture-spec.md) | 個股分析、雷達與主動式 ETF 共用的資料流、模組責任與排程 | 資料來源、模組邊界或排程改變時 |
| [前端架構](frontend-architecture-spec.md) | 路由、狀態管理與 API 驗證 | 前端資料流、查詢或畫面責任改變時 |
| [後端 API](backend-api-technical-spec.md) | `POST /analyze` 的 `local_signals`、雷達內部端點、Discord 通知與錯誤碼 | 請求、回應或驗證規則改變時 |
| [Daily Radar](daily-stock-radar-spec.md) | 候選池、月營收與本業品質、櫃買與廣度、晚間結算、前瞻驗證及規則治理 | 選股、發布或校準口徑改變時 |
| [主動式 ETF 區間觀察](active-etf-period-observation.md) | 持股比較與跨基金共識 | 區間觀察定義或呈現改變時 |
| [持股診斷歷史規格](ai-stock-sentinel-position-diagnosis-spec.md) | 已退役功能的資料與相容性邊界 | 審查歷史資料或相容欄位時 |
| `ai-stock-sentinel-automation-review-spec.md`  | 自動復盤、歷史紀錄、資料循環、每日分析與 cache/ledger 行為 | 自動化 review、每日紀錄或歷史資料循環改變時 |
| `ai-stock-sentinel-execution-roadmap-spec.md`  | P0/P1/P2/P3 階段需求、驗收條件、否決決策 | 階段性需求、release gate 或 roadmap 決策改變時 |

## 維護規則

- 不再新增零散的 `p0-*`、`p1-*`、`p2-*` spec；階段需求統一放進 `ai-stock-sentinel-execution-roadmap-spec.md`。
- 長期系統事實放進對應核心 spec，不要只留在計劃文件或 agent 對話。
- API 欄位的正式 contract 以 `backend-api-technical-spec.md` 為準；其他文件只描述語意、流程與邊界，避免複製完整 schema 後漂移。
- Daily Radar 的 ranking/score/bucket、shared context、forward validation 與 monthly rule governance 以 deterministic backend workflow 為準；文件不得把它描述成 LLM 選股。
- `shared_background_contexts` 是背景 evidence/cache，不是 action/ranking/verdict/classification 的決策覆寫來源。
- 被否決需求需保留決策理由，但不需要獨立成檔。
- 開放問題和執行討論可放在短期計劃或 agent 對話；只有完成決策或落地行為才更新本目錄。
