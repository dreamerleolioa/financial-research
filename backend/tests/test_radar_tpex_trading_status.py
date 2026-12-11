from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
from ai_stock_sentinel.daily_radar import trading_status
from ai_stock_sentinel.daily_radar.forward_validation import _proven_termination
from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector, OfficialPriceEvidence
from ai_stock_sentinel.daily_radar.research_validation import _collect_locked_research_prices
from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from test_radar_jobs import db
from test_radar_price_acceptance import CANDIDATE, bar

DELISTED = "/www/zh-tw/company/deListed"
CMODE = "/openapi/v1/tpex_cmode"


def provider_for(*, cmode_date="1151210", flag="Ｙ", code="8084"):
    calls = []

    def get(url, *, params, **kwargs):
        path = urlsplit(url).path
        calls.append((path, params))
        if path == CMODE:
            assert params == {}
            return [{"Date": cmode_date, "SecuritiesCompanyCode": code, "SuspensionOfTrading": flag}]
        if path == DELISTED:
            assert params.keys() == {"date", "response"} and params["response"] == "json"
            rows = [["8908", "欣雄天然氣股份有限公司", "115-10-16", "依業務規則終止上櫃", ""]] if params["date"] == "2026" else []
            return {"stat": "ok", "date": params["date"], "tables": [{"totalCount": len(rows), "data": rows,
                    "fields": ["股票代號", "公司名稱", "終止上櫃日期", "終止上櫃原因", "公司資料網址"]}]}
        # An unavailable historical report cannot itself prove a suspension.
        return {"stat": "error"}

    return RecoveringResearchPriceProvider(official_getter=get), calls


def evaluate(provider, symbol, days, basis, monkeypatch, *, vendor_needed=True):
    signal, target = days[0], days[-1]
    evidence = OfficialPriceEvidence({str(signal): bar(signal, 100)}, {str(d): bar(d, 101) for d in days}, [])
    collector = OfficialPriceCollector(provider)
    monkeypatch.setattr(collector, "_collect_range", lambda *args: evidence)
    candidate = CANDIDATE | {"symbol": symbol, "record_date": str(signal), "data_dates": {"ohlcv": str(signal)}}
    calendar = SimpleNamespace(sessions=days, through=target)
    def fetch(*args, **kwargs):
        assert vendor_needed, "the verified missing target requires no vendor prices"
        return {}
    request = SimpleNamespace(windows=[len(days) - 1], benchmark_symbol="TAIEX")
    if basis == "signal_close":
        row, = _collect_locked_signal_prices([candidate], None, calendar=calendar,
            request=request, collect_official=collector.collect, fetch_prices=fetch)
    else:
        monkeypatch.setattr(provider, "fetch", fetch)
        row, = _collect_locked_research_prices([candidate], {f"id:{candidate['candidate_id']}": request.windows},
            calendar=calendar, request=request, as_of_date=target, collector=collector, provider=provider, durable_window=True)
    return candidate, row


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_delisted_fixed_window_and_offline_replay(basis, monkeypatch):
    provider, calls = provider_for()
    signal, end, target = date(2025, 12, 31), date(2026, 10, 16), date(2026, 10, 19)
    candidate, row = evaluate(provider, "8908.TWO", [signal, end, target], basis, monkeypatch, vendor_needed=False)
    assert (row["status"], row["skip_reason"], row["target_date"]) == ("skipped", "trading_terminated_in_window", str(target))
    payload = row["outcome"]
    assert payload["expected_target_date"] == str(target)
    proof = payload["official_tpex_delisting"]
    assert (proof["version"], proof["symbol"], proof["termination_date"], proof["reason"]) == (
        "official-tpex-delisted-v1", "8908.TWO", str(end), "依業務規則終止上櫃")
    assert [params["date"] for path, params in calls if path == DELISTED] == ["2025", "2026"]
    assert terminal_evidence_matches(candidate, row, basis=basis, sessions=[end, target], as_of_date=target)
    def proven(value, start=signal, finish=target):
        return _proven_termination(symbol="8908.TWO", signal_date=start, target_date=finish,
                                   evaluation_date=target, payload={"expected_target_date": str(finish),
                                                                  "official_tpex_delisting": value})
    assert proven(proof) and proven(proof, finish=end)
    assert not proven(proof, start=end) and not proven(proof, finish=end-timedelta(days=1))
    for change in ("date", "report", "hash", "query", "symbol"):
        forged = deepcopy(proof)
        if change == "date":
            forged["termination_date"] = str(target)
        elif change == "report":
            forged["reports"][-1]["tables"][0]["data"][0][3] = "changed"
        elif change == "hash":
            forged["sources"][-1]["snapshot_sha256"] = "0" * 64
        elif change == "query":
            forged["sources"][-1]["source_url"] += "&date=2027"
        else:
            forged["symbol"] = "8084.TWO"
        assert not proven(forged)


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_cmode_proves_only_its_report_session(basis, monkeypatch):
    provider, _ = provider_for(flag="Ｙ")
    target = date(2026, 12, 10)
    days = [target-timedelta(days=1), target]
    candidate, row = evaluate(provider, "8084.TWO", days, basis, monkeypatch)
    assert (row["status"], row["skip_reason"], row["target_date"]) == ("skipped", "target_session_suspended", str(target))
    proof = row["outcome"][trading_status.KEY]
    assert proof["event_type"] == "tpex_cmode_suspension"
    assert terminal_evidence_matches(candidate, row, basis=basis, sessions=[target], as_of_date=target)
    assert not trading_status.matches(proof, symbol="8084.TWO", target=days[0])
    assert not trading_status.matches(proof, symbol="8084.TW", target=target)
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    for flag in ("Y", " Y ", " Ｙ "):
        forged = deepcopy(proof)
        forged["reports"][0][0]["SuspensionOfTrading"] = flag
        forged["sources"][0]["snapshot_sha256"] = fingerprint(forged["reports"][0])
        assert not trading_status.matches(forged, symbol="8084.TWO", target=target)
    forged = deepcopy(proof)
    forged["reports"][0][0]["Date"] = "1151209"
    assert not trading_status.matches(forged, symbol="8084.TWO", target=target)


@pytest.mark.parametrize("options", [{"cmode_date": "1151211"}, {"cmode_date": "1151209"}, {"flag": "N"},
                                      {"flag": "Y"}, {"flag": " Y "}, {"flag": " Ｙ "}, {"code": "8908"}])
def test_cmode_other_sessions_companies_and_flags_stay_unresolved(options, monkeypatch):
    provider, _ = provider_for(**options)
    _, row = evaluate(provider, "8084.TWO", [date(2026, 12, 9), date(2026, 12, 10)], "signal_close", monkeypatch)
    assert row["skip_reason"] not in {"target_session_suspended", "trading_terminated_in_window"}


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_delisting_survives_late_price_gap_and_rejects_wrong_calendar(db, basis, monkeypatch):
    from ai_stock_sentinel.daily_radar.forward_validation import exclude_persisted_daily_radar_windows, upsert_forward_validation_results
    from test_daily_radar_forward_validation import _add_candidate, _add_run

    days = [date(2026, 10, 15), date(2026, 10, 16)]
    provider, _ = provider_for()
    candidate, row = evaluate(provider, "8908.TWO", days, basis, monkeypatch)
    record = _add_candidate(db, _add_run(db, run_date=days[0]), symbol=candidate["symbol"])
    row["candidate_id"] = record.id
    calendar = SimpleNamespace(sessions=days, through=days[-1])
    wrong = row | {"window_days": 2}
    with pytest.raises(ValueError, match="invalid_target_delisting_evidence"):
        upsert_forward_validation_results(db, [wrong], calendar=calendar)
    assert upsert_forward_validation_results(db, [row], calendar=calendar)["records_written"] == 1
    db.commit()
    late = row | {"skip_reason": "official_validation_price_missing", "target_date": None, "outcome": {}}
    assert upsert_forward_validation_results(db, [late], calendar=calendar)["records_written"] == 0
    assert not exclude_persisted_daily_radar_windows(db, {f"id:{record.id}": [1]}, as_of_date=days[-1],
        benchmark_symbol="TAIEX", validation_version=row["validation_version"], calendar=calendar)


def test_cmode_cached_list_and_other_report_shape(db):
    from ai_stock_sentinel.daily_radar.source_snapshots import SourceSnapshotStore

    provider, calls = provider_for()
    store = SourceSnapshotStore(db.get_bind())
    provider.source_store = store
    first = provider.capture_tpex_report(CMODE, {})
    second = RecoveringResearchPriceProvider(source_store=store, official_getter=lambda *a, **k: pytest.fail("cache miss"))
    assert second.capture_tpex_report(CMODE, {}) == first
    assert first[0][0]["SecuritiesCompanyCode"] == "8084" and len(calls) == 1
    for snapshots in (None, store):
        invalid = RecoveringResearchPriceProvider(official_getter=lambda *a, **k: [], source_store=snapshots)
        with pytest.raises(ValueError, match="invalid_report"):
            invalid.capture_tpex_report(DELISTED, {"date": "2026", "response": "json"})
