from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.daily_radar import signal_action_evidence
from ai_stock_sentinel.daily_radar.forward_validation import upsert_forward_validation_results
from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector
from ai_stock_sentinel.daily_radar.readiness import classify_window
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from ai_stock_sentinel.db.models import DailyRadarForwardValidationResult
from test_daily_radar_validation_read import add_candidate, add_run
from test_radar_jobs import db
from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider

SIGNAL, EX_DATE = date(2026, 9, 8), date(2026, 9, 9)
DAYS = [SIGNAL, EX_DATE]
SYMBOL = "3706.TW"
CANDIDATE = {"symbol": SYMBOL, "record_date": str(SIGNAL), "data_dates": {"ohlcv": str(SIGNAL)},
             "input_snapshot": {"ohlcv": {"close": 91.3}}}
CASH = "(每股配發現金股利)除息"
FREE = "A. 按普通股股東持股比例每千股無償配股"
BONUS = "B. 員工紅利轉增資"
ISSUE = "C. (有償) 現金增資"


def receipt(path, params, raw):
    return {"source_url": f"{twse.TWSE}{path}?{urlencode(params)}", "snapshot_sha256": fingerprint(raw),
            "captured_at": "2026-11-23T08:00:00+00:00"}


def collect(notice="權息", detail_changes=None, *, offline=False, basis="signal_close", reference="80.27",
            combined="11.027273", price_outage=None, provider=None):
    def capture(path, params):
        if path in {"/exchangeReport/STOCK_DAY", "/indicesReport/MI_5MINS_HIST"}:
            if path == price_outage:
                from ai_stock_sentinel.calibration.research_prices import ResearchSourceError
                raise ResearchSourceError("monthly_report_unavailable", retryable=True, http_status=503)
            index = "stockNo" not in params
            field = "指數" if index else "價"
            prices = [22000, 22050] if index else [91.3, 80.3]
            raw = {"stat": "OK", "date": "20260901", "title": "發行量加權股價指數歷史資料" if index else "115年09月 3706 神達 各日成交資訊",
                   "fields": ["日期", *[k+field for k in ("開盤", "最高", "最低", "收盤")], "成交股數", "成交金額"],
                   "data": [[f"115/09/{day.day:02d}", *([price]*4), 100, 1000] for day, price in zip(DAYS, prices)]}
        elif path == twse.RIGHTS_DETAIL:
            if offline:
                raise TimeoutError("exchange unavailable")
            row = {"股票代號": "3706", CASH: "3 元／股", FREE: "100 股", BONUS: "0 股", ISSUE: "0 股",
                   "a. 公開承銷": "0 股", "b. 員工認購": "0 股", " c. 原股東認購": "0 股",
                   "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"} | (detail_changes or {})
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料", "除權息參考價", "權值+息值"],
                           data=[["115年09月09日", "3706", "91.30", notice, "3706,20260909", reference, combined]])
        return raw, receipt(path, params, raw)

    provider = provider or RecoveringResearchPriceProvider()
    provider.capture_twse_report = capture
    return OfficialPriceCollector(provider, return_basis=basis).collect(SYMBOL, SIGNAL, EX_DATE)


def evaluate(candidate, evidence, calendar):
    row, = _collect_locked_signal_prices(
        [candidate], None, calendar=calendar, request=SimpleNamespace(windows=[1], benchmark_symbol="TAIEX"),
        collect_official=lambda *args: evidence, fetch_prices=lambda *args, **kwargs: {},
    )
    return row


def test_mixed_distribution_round_trips_without_return(db):
    saved = add_candidate(db, add_run(db, SIGNAL), SYMBOL)
    saved.input_snapshot = saved.input_snapshot | CANDIDATE["input_snapshot"]
    db.flush()
    candidate = CANDIDATE | {"candidate_id": saved.id}
    calendar = SimpleNamespace(sessions=DAYS, through=EX_DATE)
    row = evaluate(candidate, collect(), calendar)
    assert (row["status"], row["skip_reason"]) == ("skipped", "stock_distribution_in_window")
    proof = row["outcome"][signal_action_evidence.KEY]
    assert proof["action"]["cash_per_share"] == 3
    assert proof["action"]["share_ratio"] == 1.1
    assert "forward_return_pct" not in row["outcome"]
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["terminal_skipped_count"] == 1
    persisted = db.scalar(select(DailyRadarForwardValidationResult))
    assert classify_window(candidate, row | {"outcome": persisted.outcome}, basis="signal_close",
                           window=1, as_of_date=EX_DATE, calendar=calendar)[0] == "terminal"
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["records_written"] == 0

    assert signal_action_evidence.matches(proof, row["skip_reason"], SYMBOL, list(map(str, DAYS)), published_close=91.3)
    assert not signal_action_evidence.matches(proof, row["skip_reason"], SYMBOL, list(map(str, DAYS)), published_close=90)
    for key, replacement in [("stock_closes", proof["stock_closes"] | {str(EX_DATE): 1000}), ("action", proof["action"] | {"cash_per_share": 2}),
                             ("version", signal_action_evidence.VERSION), ("action_reports", {})]:
        bad = deepcopy(proof)
        bad[key] = replacement
        bad["sha256"] = fingerprint({k: v for k, v in bad.items() if k != "sha256"})
        assert not signal_action_evidence.matches(bad, row["skip_reason"], SYMBOL, list(map(str, DAYS)), published_close=91.3)


@pytest.mark.parametrize(("notice", "changes"), [
    ("權", {CASH: "3 元／股"}), ("權息", {CASH: "0 元／股"}), ("權息", {FREE: "0 股"}),
    ("權息", {BONUS: "1 股"}), ("權息", {ISSUE: "1 股"}), ("權息", {"每股認購金額": "1 元／股"}),
    ("權息", {"按股東持股比例每千股認購": "1 股"}), ("權息", {CASH: "3 股"}),
    ("權息", {CASH: "4 元／股"}), ("權息", {"股票代號": "1234"}), ("權息", {"a. 公開承銷": "1 股"}),
    ("權息", {"b. 員工認購": ""}), ("權息", {" c. 原股東認購": "1 股"}),
])
def test_contradictory_mixed_terms_remain_unresolved(notice, changes):
    assert signal_action_evidence.classify_action(CANDIDATE, DAYS, collect(notice, changes)) is None


def test_unavailable_mixed_detail_is_retryable():
    evidence = collect(offline=True)
    assert str(EX_DATE) in evidence.unavailable_terms
    row = evaluate(CANDIDATE | {"candidate_id": 1}, evidence, SimpleNamespace(sessions=DAYS, through=EX_DATE))
    assert row["skip_reason"] == "validation_price_source_unavailable"


def test_next_open_does_not_request_the_signal_close_detail():
    evidence = collect(offline=True, basis="next_open")
    assert not evidence.unavailable_terms
    assert not evidence.rights_terms


def test_pure_stock_distribution_keeps_its_replay_contract():
    reason, proof = signal_action_evidence.classify_action(CANDIDATE, DAYS, collect("權", {CASH: "0 元／股"}))
    assert reason == "stock_distribution_in_window"
    assert proof["version"] == signal_action_evidence.VERSION
    assert proof["action"]["cash_per_share"] == 0
    assert signal_action_evidence.matches(proof, reason, SYMBOL, list(map(str, DAYS)))

def test_replay_rejects_an_additional_notice_in_another_market_report():
    reason, proof = signal_action_evidence.classify_action(CANDIDATE, DAYS, collect())
    # Simulate a valid later capture of a conflicting face-value notice. Update
    # both hashes to show that scope reconciliation itself rejects the evidence.
    url, raw = next((url, raw) for url, raw in proof["action_reports"].items() if twse.FACE_VALUE in url)
    raw["data"].append(["115/09/09", "3706"])
    next(src for src in proof["sources"] if src["source_url"] == url)["snapshot_sha256"] = fingerprint(raw)
    proof["sha256"] = fingerprint({k:v for k,v in proof.items() if k != "sha256"})
    assert not signal_action_evidence.matches(proof, reason, SYMBOL, list(map(str, DAYS)), published_close=91.3)


def test_cached_mixed_detail_outage_retains_retryability(monkeypatch):
    from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider, ResearchSourceError

    provider = RecoveringResearchPriceProvider()
    attempts = []
    def fail(*args, **kwargs):
        attempts.append(1)
        raise ResearchSourceError("research_source_http_error", retryable=True, http_status=503)
    monkeypatch.setattr(provider, "_request", fail)
    for _ in range(2):
        with pytest.raises(ResearchSourceError) as exc:
            provider.capture_twse_report(twse.RIGHTS_DETAIL, {"response":"json", "STK_NO":"3706", "T1":"20260909"})
        assert exc.value.retryable and exc.value.http_status == 503
    assert attempts == [1]

def test_monthly_audit_includes_weekends_and_requires_each_market_report():
    from ai_stock_sentinel.daily_radar.mixed_distribution_evidence import MARKET_PATHS, _action_reports
    _, proof = signal_action_evidence.classify_action(CANDIDATE, DAYS, collect())
    dates = ["2026-08-28", *map(str, DAYS)]
    params = {"response":"json", "startDate":"20260828", "endDate":"20260907"}
    for path, date_field in MARKET_PATHS.items():
        raw = {"stat":"OK", "strDate":params["startDate"], "endDate":params["endDate"],
               "fields":["股票代號", date_field], "data":[]}
        proof["action_reports"][receipt(path, params, raw)["source_url"]] = raw
    assert _action_reports(proof, "3706", dates)
    url = receipt(twse.EX_RIGHTS, params, {})["source_url"]
    proof["action_reports"][url]["data"] = [["3706", "115/08/29"]]
    assert _action_reports(proof, "3706", dates) is None
    del proof["action_reports"][url]
    assert _action_reports(proof, "3706", dates) is None

@pytest.mark.parametrize(("reference", "eligible"), [("75.01", True), ("75.00", False)])
def test_reference_at_half_cent_uses_exact_published_terms(reference, eligible):
    terms = {CASH: "5.7943 元／股", FREE: "140 股"}
    evidence = collect(detail_changes=terms, reference=reference, combined="16.295000")
    assert bool(signal_action_evidence.classify_action(CANDIDATE, DAYS, evidence)) == eligible


@pytest.mark.parametrize("free", ["100.0 股", "100 股"])
@pytest.mark.parametrize(("reference", "eligible"), [("80.28", False), ("80.27", True)])
def test_mixed_distribution_requires_one_unrounded_reference(free, reference, eligible):
    evidence = collect(detail_changes={FREE: free}, reference=reference, combined="11.027273")
    assert bool(signal_action_evidence.classify_action(CANDIDATE, DAYS, evidence)) == eligible


def test_overlapping_captures_must_agree_on_the_whole_intersection():
    from ai_stock_sentinel.daily_radar.mixed_distribution_evidence import _action_reports
    _, proof = signal_action_evidence.classify_action(CANDIDATE, DAYS, collect())
    original = next(raw for url, raw in proof["action_reports"].items() if twse.EX_RIGHTS + "?" in url)
    params = {"response":"json", "startDate":"20260907", "endDate":"20260909"}
    overlapping = deepcopy(original) | {"strDate":"20260907"}
    proof["action_reports"][receipt(twse.EX_RIGHTS, params, overlapping)["source_url"]] = overlapping
    assert _action_reports(proof, "3706", list(map(str, DAYS)))
    overlapping["data"] = []
    assert _action_reports(proof, "3706", list(map(str, DAYS))) is None


@pytest.mark.parametrize("price_path", ["/exchangeReport/STOCK_DAY", "/indicesReport/MI_5MINS_HIST"])
def test_mixed_monthly_price_outage_remains_retryable_on_reuse(price_path):
    provider = RecoveringResearchPriceProvider()
    for attempt in range(2):
        evidence = collect(price_outage=price_path, provider=provider)
        row = evaluate(CANDIDATE | {"candidate_id": 1}, evidence, SimpleNamespace(sessions=DAYS, through=EX_DATE))
        assert row["skip_reason"] == "validation_price_source_unavailable", attempt


def capture_custom(code, prev, cash_text, free_text, ref, combined, *,
                   issued="0 股", price="0 元／股", shares="0 股", allocs=("0 股", "0 股", "0 股"), days=DAYS):
    def capture(path, params):
        if path in {"/exchangeReport/STOCK_DAY", "/indicesReport/MI_5MINS_HIST"}:
            index = "stockNo" not in params
            field = "指數" if index else "價"
            prices = [22000, 22050] if index else [prev, float(ref)]
            raw = {"stat": "OK", "date": "20260901",
                   "title": "發行量加權股價指數歷史資料" if index else f"115年09月 {code} 標的 各日成交資訊",
                   "fields": ["日期", *[k + field for k in ("開盤", "最高", "最低", "收盤")], "成交股數", "成交金額"],
                   "data": [[f"115/09/{day.day:02d}", *([p] * 4), 100, 1000] for day, p in zip(days, prices)]}
        elif path == twse.RIGHTS_DETAIL:
            row = {"股票代號": code, CASH: cash_text, FREE: free_text, BONUS: "0 股", ISSUE: issued,
                   "a. 公開承銷": allocs[0], "b. 員工認購": allocs[1], " c. 原股東認購": allocs[2],
                   "每股認購金額": price, "按股東持股比例每千股認購": shares}
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料", "除權息參考價", "權值+息值"],
                           data=[[f"115年{days[1]:%m月%d日}", code, f"{prev:.2f}", "權息", f"{code},{days[1]:%Y%m%d}", ref, combined]])
        return raw, receipt(path, params, raw)
    provider = RecoveringResearchPriceProvider()
    provider.capture_twse_report = capture
    return OfficialPriceCollector(provider, return_basis="signal_close").collect(f"{code}.TW", *days)


def test_mixed_distribution_accepts_bounded_fractional_free_shares_and_three_way_issue():
    # 9933.TW: displayed 19.1 shares/1000 has +/-0.05 rounding radius matching TWT49U 38.79 / 1.503161.
    cand_9933 = {"symbol": "9933.TW", "record_date": str(SIGNAL), "data_dates": {"ohlcv": str(SIGNAL)},
                 "input_snapshot": {"ohlcv": {"close": 40.3}}}
    ev_9933 = capture_custom("9933", 40.30, "0.763056 元／股", "19.1 股", "38.79", "1.503161")
    res_9933 = signal_action_evidence.classify_action(cand_9933, DAYS, ev_9933)
    assert res_9933 is not None and res_9933[0] == "stock_distribution_in_window"
    assert signal_action_evidence.matches(res_9933[1], res_9933[0], "9933.TW", list(map(str, DAYS)), published_close=40.3)

    # 2614.TW: 3-way event (cash 0.4 + free 80 + paid issue 125M @ 12.8, 305.56282065/1000).
    cand_2614 = {"symbol": "2614.TW", "record_date": str(SIGNAL), "data_dates": {"ohlcv": str(SIGNAL)},
                 "input_snapshot": {"ohlcv": {"close": 19.1}}}
    ev_2614 = capture_custom("2614", 19.10, "0.4 元／股", "80 股", "16.13", "2.964737",
                             issued="125,000,000 股", price="12.8 元／股", shares="305.56282065 股",
                             allocs=("12,500,000 股", "12,500,000 股", "100,000,000 股"))
    res_2614 = signal_action_evidence.classify_action(cand_2614, DAYS, ev_2614)
    assert res_2614 is not None and res_2614[0] == "stock_distribution_in_window"
    assert signal_action_evidence.matches(res_2614[1], res_2614[0], "2614.TW", list(map(str, DAYS)), published_close=19.1)

    for reason, proof, symbol, previous, impossible in (
        (*res_9933, "9933.TW", 40.3, ["38.78", "38.81"]),
        (*res_2614, "2614.TW", 19.1, ["16.12", "16.15"]),
    ):
        for ref in impossible:
            changed = deepcopy(proof)
            url, report = next((u, r) for u, r in changed["action_reports"].items() if twse.EX_RIGHTS + "?" in u)
            report["data"][0][report["fields"].index("除權息參考價")] = ref
            rehash_action_report(changed, url)
            assert not signal_action_evidence.matches(changed, reason, symbol, list(map(str, DAYS)), published_close=previous)


def rehash_action_report(proof, url):
    receipt = next(s for s in proof["sources"] if s["source_url"] == url)
    receipt["snapshot_sha256"] = fingerprint(proof["action_reports"][url])
    proof["sha256"] = fingerprint({k: v for k, v in proof.items() if k != "sha256"})


def tpex_mixed_distribution():
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.calibration.research_prices import TPEX

    def tpex_receipt(path, params, raw):
        return {"source_url": f"{TPEX}{path}?{urlencode(params)}", "snapshot_sha256": fingerprint(raw),
                "captured_at": "2026-12-03T19:32:16+00:00"}

    def capture_twse(path, params):
        raw = {"stat": "OK", "date": "20260901", "title": "發行量加權股價指數歷史資料",
               "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
               "data": [[f"115/09/{day.day:02d}", 22000, 22050, 21950, 22000] for day in DAYS]}
        return raw, receipt(path, params, raw)

    def capture_tpex(path, params):
        if path == "/www/zh-tw/afterTrading/tradingStock":
            raw = {"stat": "ok", "code": "1815", "date": "20260901",
                   "tables": [{"fields": ["日 期", "成交仟股", "成交仟元", "開盤", "最高", "最低", "收盤"],
                   "totalCount": 2,
                   "data": [[f"115/09/{d.day:02d}", "100", "1000", str(p), str(p), str(p), str(p)]
                            for d, p in zip(DAYS, (135.0, 128.1))]}]}
        elif path == actions.TPEX_DISTRIBUTIONS:
            raw = {"stat": "ok", "date": "20260908~20260909",
                   "tables": [{"fields": ["除權息日期", "代號", "除權息前收盤價", "權/息", "現金股利",
                   "每仟股無償配股", "現金增資股數", "現金增資認購價", "按持股比例仟股認購"],
                   "totalCount": 1,
                   "data": [["115/09/09", "1815", "135.00", "除權息", "0.50001709", "50.00171092", "0", "0.00", "0.00000000"]]}]}
        else:
            raw = {"stat": "ok", "date": "20260908~20260909",
                   "tables": [{"fields": ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資原因", "詳細資料"],
                   "totalCount": 0, "data": []}]}
        return raw, tpex_receipt(path, params, raw)

    provider = RecoveringResearchPriceProvider()
    provider.capture_twse_report = capture_twse
    provider.capture_tpex_report = capture_tpex
    return OfficialPriceCollector(provider, return_basis="signal_close").collect("1815.TWO", SIGNAL, EX_DATE)


def test_tpex_mixed_distribution_closes_signal_close_window():
    cand = {"symbol": "1815.TWO", "record_date": str(SIGNAL), "data_dates": {"ohlcv": str(SIGNAL)},
            "input_snapshot": {"ohlcv": {"close": 135.0}}}
    evidence = tpex_mixed_distribution()
    res = signal_action_evidence.classify_action(cand, DAYS, evidence)
    assert res is not None and res[0] == "stock_distribution_in_window"
    assert res[1]["version"] == signal_action_evidence.VERSION
    assert signal_action_evidence.matches(res[1], res[0], "1815.TWO", list(map(str, DAYS)), published_close=135.0)


def signal_companion_window(previous_close="80.30", *, dividend=None, later=date(2026, 9, 10)):
    days = [SIGNAL, EX_DATE]
    if later.month != SIGNAL.month:
        days.append(date(2026, 11, 26))
    days.append(later)
    def capture(path, params):
        if path in {"/exchangeReport/STOCK_DAY", "/indicesReport/MI_5MINS_HIST"}:
            index = "stockNo" not in params
            field = "指數" if index else "價"
            prices = [91.3, 80.3, 79.0] if len(days) == 3 else [91.3, 80.3, 60.1, 59.0]
            if index:
                prices = [22000 + 50 * i for i in range(len(days))]
            month = params["date"]
            raw = {"stat": "OK", "date": month,
                   "title": "發行量加權股價指數歷史資料" if index else f"115年{month[4:6]}月 3706 神達 各日成交資訊",
                   "fields": ["日期", *[k + field for k in ("開盤", "最高", "最低", "收盤")], "成交股數", "成交金額"],
                   "data": [[f"115/{d:%m/%d}", *([p] * 4), 100, 1000] for d, p in zip(days, prices, strict=True)
                            if d.strftime("%Y%m01") == month]}
        elif path == twse.RIGHTS_DETAIL and params["T1"] == "20260909":
            row = {"股票代號": "3706", CASH: "3 元／股", FREE: "100 股", BONUS: "0 股", ISSUE: "0 股",
                   "a. 公開承銷": "0 股", "b. 員工認購": "0 股", " c. 原股東認購": "0 股",
                   "每股認購金額": "0 元／股", "按股東持股比例每千股認購": "0 股"}
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        elif path == twse.RIGHTS_DETAIL and params["T1"] == later.strftime("%Y%m%d"):
            row = {"股票代號": "3706", CASH: "0 元／股", FREE: "0 股", BONUS: "0 股", ISSUE: "120,000,000 股",
                   "每股認購金額": "52 元／股", "按股東持股比例每千股認購": "65.75641004 股"}
            if dividend is not None:
                row.update({CASH: f"{dividend} 元／股", ISSUE: "0 股", "每股認購金額": "0 元／股",
                            "按股東持股比例每千股認購": "0 股"})
            raw = {"stat": "ok", "fields": list(row), "data": [list(row.values())]}
        else:
            raw = {"stat": "OK", "strDate": params["startDate"], "endDate": params["endDate"],
                   "fields": ["恢復買賣日期", "股票代號"], "data": []}
            if path == twse.EX_RIGHTS:
                raw.update(fields=["資料日期", "股票代號", "除權息前收盤價", "權/息", "詳細資料", "除權息參考價", "權值+息值"],
                           data=[
                               ["115年09月09日", "3706", "91.30", "權息", "3706,20260909", "80.27", "11.027273"],
                               [f"115年{later:%m月%d日}", "3706", previous_close, "權", f"3706,{later:%Y%m%d}", "78.55", "1.750000"],
                           ])
                if dividend is not None:
                    raw["data"][1][3:] = ["息", "3706,20260910", f"{80.3 - dividend:.2f}", f"{dividend:.6f}"]
                raw["data"] = [row for row in raw["data"] if params["startDate"] <= row[4].split(",")[1] <= params["endDate"]]
                if not raw["data"]:
                    raw = {"stat": "很抱歉，沒有符合條件的資料!"}
        return raw, receipt(path, params, raw)

    provider = RecoveringResearchPriceProvider()
    provider.capture_twse_report = capture
    evidence = OfficialPriceCollector(provider, return_basis="signal_close").collect(SYMBOL, SIGNAL, later)
    return days, evidence, capture


def test_signal_close_mixed_distribution_with_companion_cash_rights_issue_settles():
    days, evidence, capture = signal_companion_window()
    later = days[-1]
    res = signal_action_evidence.classify_action(CANDIDATE, days, evidence)
    assert res is not None and res[0] == "stock_distribution_in_window"
    reason, proof = res
    dates = list(map(str, days))
    companion_url = evidence.rights_terms[str(later)]["source"]["source_url"]
    assert proof["action_reports"][companion_url] == capture(
        twse.RIGHTS_DETAIL, {"response": "json", "STK_NO": "3706", "T1": "20260910"},
    )[0]
    assert signal_action_evidence.matches(proof, reason, SYMBOL, dates, published_close=91.3)
    incomplete = deepcopy(proof)
    del incomplete["action_reports"][companion_url]
    incomplete["sources"] = [src for src in incomplete["sources"] if src["source_url"] != companion_url]
    incomplete["sha256"] = fingerprint({k: v for k, v in incomplete.items() if k != "sha256"})
    assert not signal_action_evidence.matches(incomplete, reason, SYMBOL, dates, published_close=91.3)
    evidence.rights_terms[str(later)]["source"] = {"snapshot_sha256": "a" * 64}
    assert signal_action_evidence.classify_action(CANDIDATE, days, evidence) is None


@pytest.mark.parametrize("entry", ["classify_action", "matches"])
def test_companion_listing_close_must_match_previous_official_session(entry):
    if entry == "classify_action":
        days, evidence, _ = signal_companion_window(previous_close="97.00")
        assert signal_action_evidence.classify_action(CANDIDATE, days, evidence) is None
    else:
        days, evidence, _ = signal_companion_window()
        reason, proof = signal_action_evidence.classify_action(CANDIDATE, days, evidence)
        url, report = next((u, r) for u, r in proof["action_reports"].items() if twse.EX_RIGHTS + "?" in u)
        report["data"][1][report["fields"].index("除權息前收盤價")] = "97.00"
        rehash_action_report(proof, url)
        assert not signal_action_evidence.matches(proof, reason, SYMBOL, list(map(str, days)), published_close=91.3)


def test_signal_companion_dividend_requires_positive_cash_and_retained_detail():
    from dataclasses import replace

    days, evidence, capture = signal_companion_window(dividend=1)
    reason, proof = signal_action_evidence.classify_action(CANDIDATE, days, evidence)
    dates = list(map(str, days))
    params = {"response": "json", "STK_NO": "3706", "T1": "20260910"}
    payload, source = capture(twse.RIGHTS_DETAIL, params)
    url = source["source_url"]
    assert proof["action_reports"].get(url) == payload
    assert signal_action_evidence.matches(proof, reason, SYMBOL, dates, published_close=91.3)

    missing_payload = tuple(replace(r, payload=None) if r.source["source_url"] == url else r
                            for r in evidence.report_sources)
    assert signal_action_evidence.classify_action(CANDIDATE, days, replace(evidence, report_sources=missing_payload)) is None

    _, zero_cash, capture_zero = signal_companion_window(dividend=0)
    assert signal_action_evidence.classify_action(CANDIDATE, days, zero_cash) is None
    listing_url = next(u for u in proof["action_reports"] if twse.EX_RIGHTS + "?" in u)
    proof["action_reports"][listing_url]["data"][1][-2:] = ["80.30", "0.000000"]
    rehash_action_report(proof, listing_url)
    proof["action_reports"][url] = capture_zero(twse.RIGHTS_DETAIL, params)[0]
    rehash_action_report(proof, url)
    assert not signal_action_evidence.matches(proof, reason, SYMBOL, dates, published_close=91.3)


@pytest.mark.parametrize("defect", ["missing", "nonzero_free", "wrong_close"])
def test_signal_companion_dividend_replay_requires_pure_dividend_detail(defect):
    days, evidence, _ = signal_companion_window(dividend=1)
    reason, proof = signal_action_evidence.classify_action(CANDIDATE, days, evidence)
    url = next(r.source["source_url"] for r in evidence.report_sources if r.detail and r.start_date == str(days[-1]))
    if defect == "missing":
        proof["action_reports"].pop(url, None)
        proof["sources"] = [s for s in proof["sources"] if s["source_url"] != url]
        proof["sha256"] = fingerprint({k: v for k, v in proof.items() if k != "sha256"})
    elif defect == "nonzero_free":
        detail = proof["action_reports"][url]
        detail["data"][0][detail["fields"].index(FREE)] = "1 股"
        rehash_action_report(proof, url)
    else:
        listing_url = next(u for u in proof["action_reports"] if twse.EX_RIGHTS + "?" in u)
        listing = proof["action_reports"][listing_url]
        listing["data"][1][listing["fields"].index("除權息前收盤價")] = "97.00"
        rehash_action_report(proof, listing_url)
    assert not signal_action_evidence.matches(proof, reason, SYMBOL, list(map(str, days)), published_close=91.3)


def test_signal_companion_issue_rejects_an_overlong_receipt_date():
    days, evidence, _ = signal_companion_window()
    reason, proof = signal_action_evidence.classify_action(CANDIDATE, days, evidence)
    url = evidence.rights_terms[str(days[-1])]["source"]["source_url"]
    invalid = url.replace("T1=20260910", "T1=202609100")
    proof["action_reports"][invalid] = proof["action_reports"].pop(url)
    next(s for s in proof["sources"] if s["source_url"] == url)["source_url"] = invalid
    rehash_action_report(proof, invalid)
    assert not signal_action_evidence.matches(proof, reason, SYMBOL, list(map(str, days)), published_close=91.3)
