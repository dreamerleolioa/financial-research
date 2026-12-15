import { buildTechnicalIndicatorsCopyText, type TechnicalIndicatorsCopyPayload } from "./technicalIndicators";

export function buildRedTeamPromptCopyText(
  result: TechnicalIndicatorsCopyPayload,
  snapshot: Record<string, unknown>,
): string {
  return [
    "反方挑刺（Red-Team Bear Case）",
    "請扮演嚴格的風控反方審核員，僅依據下方客觀數據逐點反駁多方假設。嚴禁捏造未提供的新聞、財報或公告。每項結論須引用數據，證據不足就標明缺口。",
    "請分別檢視短波段（5–10 日）與中波段（20–60 日），各自回答以下問題。",
    "1. 多方假設最可能失敗的 3 個核心破綻是什麼？檢查乖離過熱、動能收斂、量價／法人／借券背離、本業獲利品質與估值分位。",
    "2. 關鍵結構支撐、AVWAP 與均線若接連失守，下檔風險會如何擴大？指出可驗證的價位與失守順序。",
    "3. 隔日開盤跳空過高或量能不繼時，如何辨識追高陷阱？另列資料包未涵蓋、需人工查核的法說、財報、除權息、處置股與注意股公告。",
    "4. 明確定義「無條件放棄多方看法／退場觀望」的客觀價量失效條件，說明觀察時間、價位與成交量依據。",
    "",
    buildTechnicalIndicatorsCopyText(result, snapshot),
  ].join("\n");
}
