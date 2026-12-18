from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider, TPEX
from ai_stock_sentinel.daily_radar import trading_status
from ai_stock_sentinel.daily_radar.forward_validation import _proven_termination
from ai_stock_sentinel.daily_radar.price_acceptance import OfficialPriceCollector, OfficialPriceEvidence
from ai_stock_sentinel.daily_radar.research_validation import _collect_locked_research_prices
from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore
from ai_stock_sentinel.daily_radar.terminal_integrity import terminal_evidence_matches
from ai_stock_sentinel.daily_radar.validation_execution import _collect_locked_signal_prices
from ai_stock_sentinel.db.models import RadarSourceSnapshot, RadarWorkItem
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


def cmode_snapshot(store, day, *, flag="Ｙ", db=None):
    return store.record({"provider": "tpex", "url": TPEX + CMODE, "params": {}, "parser_version": PARSER_VERSION},
                        [{"Date": day, "SecuritiesCompanyCode": "8084", "SuspensionOfTrading": flag}], db=db)


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_cmode_replays_beyond_200_newer_snapshots_and_fences_both_receipts(db, monkeypatch, basis):
    from ai_stock_sentinel.daily_radar.work_executor import fence_sources

    target = date(2026, 12, 4)
    now = datetime(2026, 12, 4, 9, tzinfo=timezone.utc)
    writer = SourceSnapshotStore(db.get_bind(), clock=lambda: now)
    archived = cmode_snapshot(writer, "1151204", db=db)
    now += timedelta(days=3)
    # Equal timestamps require the snapshot ID as the second pagination key.
    for _ in range(205):
        _, head = cmode_snapshot(writer, "1151207", flag="Ｎ", db=db)
    db.commit()
    reader = SourceSnapshotStore(db.get_bind(), clock=lambda: now)
    assert reader.lookup_archived_tpex_cmode(target) == archived
    assert reader.lookup_archived_tpex_cmode(target, limit=205, batch_size=17) is None
    assert reader.lookup_archived_tpex_cmode(target, limit=206, batch_size=17) == archived
    provider, calls = provider_for(cmode_date="1151207")
    provider.source_store = reader
    candidate, row = evaluate(provider, "8084.TWO", [target - timedelta(days=1), target], basis,
                              monkeypatch, vendor_needed=False)
    assert (CMODE, {}) not in calls
    assert (row["status"], row["skip_reason"]) == ("skipped", "target_session_suspended")
    assert terminal_evidence_matches(candidate, row, basis=basis, sessions=[target], as_of_date=target)
    selected = reader.prepare_cmode_fence()
    assert selected == archived[1] and reader.seen[head["request_hash"]] == head
    fence_sources(db, reader)
    reader.verify_cmode_archive(db, selected)
    assert reader.seen[head["request_hash"]] == selected


def test_cmode_archive_limits_and_latest_match(db):
    target = date(2026, 12, 4)
    store = SourceSnapshotStore(db.get_bind())
    latest = cmode_snapshot(store, "1151204")
    assert store.lookup_archived_tpex_cmode(target, limit=0) is None
    for size in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            store.lookup_archived_tpex_cmode(target, batch_size=size)
    assert store.lookup_archived_tpex_cmode(target, limit=1) == latest
    assert store.prepare_cmode_fence() is None


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_expired_cmode_replays_target_report_even_after_newer_capture(db, monkeypatch, basis):
    target = date(2026, 12, 4)
    now = datetime(2026, 12, 4, 9, tzinfo=timezone.utc)
    store = SourceSnapshotStore(db.get_bind(), clock=lambda: now)
    cmode_snapshot(store, "1151204", flag="Ｎ")
    report, receipt = cmode_snapshot(store, "1151204")
    now += timedelta(days=3)
    cmode_snapshot(store, "1151207", flag="Ｎ")
    reader = SourceSnapshotStore(db.get_bind(), clock=lambda: now)
    assert datetime.fromisoformat(receipt["expires_at"]) < now
    assert reader.lookup_archived_tpex_cmode(target, limit=1) is None
    assert reader.lookup_archived_tpex_cmode(target, limit=2) == (report, receipt)
    assert reader.seen == {receipt["request_hash"]: receipt}
    provider, calls = provider_for(cmode_date="1151207")
    provider.source_store = reader
    candidate, row = evaluate(provider, "8084.TWO", [target - timedelta(days=1), target], basis,
                              monkeypatch, vendor_needed=False)
    assert (CMODE, {}) not in calls
    assert (row["skip_reason"], row["target_date"]) == ("target_session_suspended", str(target))
    proof = row["outcome"][trading_status.KEY]
    assert proof["reports"] == [report] and proof["sources"] == [receipt]
    assert trading_status.matches(proof, symbol=candidate["symbol"], target=target)
    assert terminal_evidence_matches(candidate, row, basis=basis, sessions=[target], as_of_date=target)
    proof["reports"][0][0]["Date"] = "1151207"
    assert not trading_status.matches(proof, symbol=candidate["symbol"], target=target)


@pytest.mark.parametrize("basis", ["signal_close", "next_open"])
def test_newer_cmode_flag_is_a_review_gap_without_a_suspension_proof(monkeypatch, basis):
    from ai_stock_sentinel.daily_radar.readiness import recovery_action

    days = [date(2026, 12, 3), date(2026, 12, 4)]
    results = []
    for day in ("1151211", "1151217"):
        provider, _ = provider_for(cmode_date=day)
        _, row = evaluate(provider, "8084.TWO", days, basis, monkeypatch)
        assert (row["status"], row["target_date"], row["skip_reason"]) == (
            "skipped", None, "tpex_cmode_historical_snapshot_unavailable")
        assert recovery_action(row["skip_reason"]) == "needs_review"
        assert set(row["outcome"]) == {"expected_target_date", "validation_input"}
        assert row["outcome"]["expected_target_date"] == str(days[-1])
        results.append(row)
    assert results[0] == results[1]


@pytest.mark.parametrize("options", [
    {"cmode_date": "1151203"}, {"cmode_date": "1151232"}, {"cmode_date": "1151301"},
    {"cmode_date": "1151217 "}, {"cmode_date": "115121"}, {"cmode_date": 1151217},
    {"cmode_date": "1151217", "flag": "Y"}, {"cmode_date": "1151217", "flag": "Ｎ"},
    {"cmode_date": "1151217", "code": "8908"},
])
def test_cmode_unrelated_or_malformed_report_cannot_park_window(monkeypatch, options):
    from ai_stock_sentinel.daily_radar.readiness import recovery_action

    provider, _ = provider_for(**options)
    _, row = evaluate(provider, "8084.TWO", [date(2026, 12, 3), date(2026, 12, 4)], "signal_close", monkeypatch)
    assert recovery_action(row["skip_reason"]) == "waiting_provider"


def test_archived_non_halt_prevents_false_missing_archive(db, monkeypatch):
    from ai_stock_sentinel.daily_radar.readiness import recovery_action

    provider, _ = provider_for(cmode_date="1151217")
    provider.source_store = SourceSnapshotStore(db.get_bind())
    cmode_snapshot(provider.source_store, "1151204", flag="Ｎ")
    cmode_snapshot(provider.source_store, "1151217")
    _, row = evaluate(provider, "8084.TWO", [date(2026, 12, 3), date(2026, 12, 4)], "signal_close", monkeypatch)
    assert recovery_action(row["skip_reason"]) == "waiting_provider"


def test_latest_cmode_does_not_hide_a_retryable_historical_report_failure(monkeypatch):
    provider, _ = provider_for(cmode_date="1151217")
    capture = provider.capture_tpex_report

    def fail_historical(path, params):
        if path == trading_status.TPEX_HALT:
            raise TimeoutError()
        return capture(path, params)

    monkeypatch.setattr(provider, "capture_tpex_report", fail_historical)
    _, row = evaluate(provider, "8084.TWO", [date(2026, 12, 3), date(2026, 12, 4)], "signal_close", monkeypatch)
    assert row["skip_reason"] == "official_suspension_report_unavailable"
    assert row["outcome"]["suspension_lookup_error"] == "TimeoutError"


@pytest.mark.parametrize("change", ["head", "archive"])
def test_archived_cmode_rechecks_both_observed_head_and_selected_snapshot(db, change):
    from ai_stock_sentinel.daily_radar.work_executor import SourceRevisionChanged, fence_sources

    writer = SourceSnapshotStore(db.get_bind())
    _, receipt = cmode_snapshot(writer, "1151204")
    cmode_snapshot(writer, "1151207")
    reader = SourceSnapshotStore(db.get_bind())
    assert reader.lookup_archived_tpex_cmode(date(2026, 12, 4))[1] == receipt
    selected = reader.prepare_cmode_fence()
    if change == "head":
        cmode_snapshot(writer, "1151208")
        with pytest.raises(SourceRevisionChanged):
            fence_sources(db, reader)
    else:
        fence_sources(db, reader)
        archived = db.get(RadarSourceSnapshot, receipt["snapshot_id"])
        archived.payload = []
        db.flush()
        with pytest.raises(ValueError, match="snapshot_integrity_invalid"):
            reader.verify_cmode_archive(db, selected)


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("case,expected", [
    ("today", "captured"), ("error", "failed"), ("invalid", "failed"), ("empty", "failed"),
    ("backfill", "skipped"), ("previous", "skipped"), ("listed", "skipped"),
    ("stale_date", "stale_date"), ("ttl_stale", "captured"), ("reused", "reused"),
    ("archived", "reused"),
])
def test_market_bars_archives_cmode_only_for_daily_otc_and_tolerates_failure(
        db, monkeypatch, caplog, case, expected, durable):
    from ai_stock_sentinel.calibration import research_prices
    from ai_stock_sentinel.daily_radar import dependencies, market_bar_provider, official_adjusted_bars
    from ai_stock_sentinel.daily_radar.work_executor import fence_sources
    from ai_stock_sentinel.daily_radar.work_handlers import WorkHandlers
    from test_official_adjusted_bars import _bar

    today = date(2026, 12, 4)
    market = "TW" if case == "listed" else "TWO"
    day = today - timedelta(days=1) if case == "previous" else today
    scope = {"market": market}
    if case == "backfill":
        scope["trade_date"] = str(today)
    monkeypatch.setattr(dependencies, "_backend_today", lambda: today)
    monkeypatch.setattr(market_bar_provider.OfficialTaiwanMarketBarProvider, "fetch_market",
                        lambda self, market, trade_date: [_bar("1234." + market, trade_date)])
    monkeypatch.setattr(official_adjusted_bars, "load_official_corporate_actions_archives",
                        lambda *a, **kw: {market: SimpleNamespace(start_date=day, end_date=today)})
    calls = []

    def get(url, *, params, **kwargs):
        calls.append((url, params))
        if case == "error":
            raise OSError("unavailable")
        if case == "invalid":
            return {"stat": "error"}
        if case == "empty":
            return []
        return [{"Date": "1151203" if case == "stale_date" else "1151204",
                 "SecuritiesCompanyCode": "8084", "SuspensionOfTrading": "Ｙ"}]

    monkeypatch.setattr(research_prices, "official_request_get", get)
    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", str(durable).lower())
    writer = SourceSnapshotStore(db.get_bind())
    if case == "ttl_stale":
        # The durable case also seeds a ready source whose retry_at is still in the future.
        prior, _ = provider_for(cmode_date="1151203")
        prior.source_store = writer
        prior.capture_tpex_report(CMODE, {})
    elif case in {"reused", "archived"}:
        cmode_snapshot(writer, "1151204")
        if case == "archived":
            cmode_snapshot(writer, "1151203")
    handlers = WorkHandlers(db)
    collected = handlers.collect_market_bars(SimpleNamespace(scope=scope, run_date=day))
    assert calls == ([] if expected in {"skipped", "reused"} else [(TPEX + CMODE, {})])
    if expected in {"failed", "stale_date"}:
        assert "tpex_cmode" in caplog.text
    assert handlers.store.captured_count == int(expected in {"captured", "stale_date"})
    fence_sources(db, handlers.store)
    accepted = collected.apply(db)
    assert accepted["state"] == "ready" and accepted["result"]["records_written"] == 1
    assert accepted["result"]["tpex_cmode_archive"] == expected
    archived = handlers.store.lookup_archived_tpex_cmode(today)
    if expected in {"captured", "reused"}:
        assert archived[0][0]["SecuritiesCompanyCode"] == "8084"
    else:
        assert archived is None
    if expected == "failed":
        assert db.scalar(select(RadarSourceSnapshot.id)) is None


@pytest.mark.parametrize("block", ["provider-gate", "source-capture", None])
def test_forced_cmode_capture_bypasses_cache_but_respects_backoff_and_leases(db, monkeypatch, block):
    from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy

    monkeypatch.setenv("DAILY_RADAR_DURABLE_EXECUTION_ENABLED", "true")
    provider, calls = provider_for(cmode_date="1151203")
    provider.source_store = SourceSnapshotStore(db.get_bind())
    prior = provider.capture_tpex_report(CMODE, {})
    assert len(calls) == 1 and provider.capture_tpex_report(CMODE, {}) == prior
    if block:
        work = db.scalar(select(RadarWorkItem).where(RadarWorkItem.stage == block))
        future = datetime.now(timezone.utc) + timedelta(minutes=5)
        if block == "provider-gate":
            work.state, work.retry_at = "waiting_provider", future
        else:
            work.state, work.lease_token, work.lease_expires_at = "running", "other-owner", future
        db.commit()
        with pytest.raises(SourceDependencyBusy):
            provider.capture_tpex_report(CMODE, {}, reuse=False)
        assert len(calls) == 1
        db.refresh(work)
        assert work.state == ("waiting_provider" if block == "provider-gate" else "running")
    else:
        provider.official_getter = lambda *a, **kw: [{"Date": "1151204"}]
        fresh = provider.capture_tpex_report(CMODE, {}, reuse=False)
        assert fresh[0] == [{"Date": "1151204"}] and fresh[1]["snapshot_id"] != prior[1]["snapshot_id"]
        assert provider.capture_tpex_report(CMODE, {}) == fresh
