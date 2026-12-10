import json
import sqlite3

import pytest

from scripts import export_ai_packet_ab_samples as exporter

FORBIDDEN = (
    "v1_legacy",
    "v2_6d_pure_data",
    "technical_score",
    "confidence_score",
    "observation_score",
    "action_plan",
    "primary_score_inputs",
    "score_summary",
    "recommended_action",
    "discipline_triggers",
    "realized_outcomes",
    "買進",
    "推薦",
    "必買",
)


def sample(n=0):
    return {
        "symbol": f"{2300 + n}.TW",
        "symbol_name": "測試公司",
        "signal_date": "2026-01-15",
        "is_final": False,
        "snapshot": {
            "current_price": 100,
            "volume": 0,
            "market_current_price": 103,
            "market_current_price_source": "twse_mis",
            "market_quote_time": "2026-01-14T18:00:00Z",
        },
        "technical_indicators": {
            "indicator_data_date": "2026-01-14",
            "rsi14": 61.4,
            "bias20": 3.75,
            "macd_hist_previous": -0.25,
            "input_context": {"indicator_close_confirmed": True},
            "recent_ohlcv": [
                {
                    "date": f"2026-01-{d:02d}",
                    "open": 91,
                    "high": 94,
                    "low": 90,
                    "close": 92,
                    "change_pct": 1.1,
                    "volume": 10,
                    "volume_ratio_20": 0.89,
                }
                for d in range(1, 15)
            ],
        },
        "institutional_flow": {"foreign_net_1d": 0, "unit": "lots"},
        "market_context": {"relative_strength_20d_pct": -1.25},
        "fundamental_data": {"ttm_eps": 8.25, "ex_dividend_date": "2026-06-15"},
        "chip_stability_context": {"thousand_lot_holder_ratio": 58.5},
        "realized_outcomes": {"secret_future_return": 123456, "evaluation_date": "2026-06-15"},
    }


def run(tmp_path, rows, *args):
    file = tmp_path / "source.json"
    file.write_text(json.dumps(rows))
    out = tmp_path / "out"
    exporter.main(["--input-json", str(file), "--output-dir", str(out), *args])
    return out


def read(out, name):
    return json.loads((out / name).read_text())


def test_repeatable_sampling_and_independent_blind_assignment(tmp_path, capsys):
    rows = [sample(i) for i in range(45)]
    out = run(tmp_path, rows)
    first = {p.name: p.read_bytes() for p in out.iterdir()}
    assert first.keys() == {"blind_packets.json", "answer_key.json", "rubric.md"}
    run(tmp_path, rows, "--seed", "42")
    assert all((out / name).read_bytes() == data for name, data in first.items())
    key = read(out, "answer_key.json")
    assert (key["sample_count"], key["seed"]) == (30, 42)

    def assignment():
        return {
            b["symbol"]: k["packet_a_version"]
            for b, k in zip(read(out, "blind_packets.json"), read(out, "answer_key.json")["samples"], strict=True)
        }

    old = assignment()
    assert len(old) == 30 and len(set(old.values())) == 2
    run(tmp_path, rows, "--seed", "43")
    new = assignment()
    assert old.keys() != new.keys()
    assert any(old[s] != new[s] for s in old.keys() & new.keys())
    run(tmp_path, rows[:2])
    assert "2 / 30" in capsys.readouterr().out
    assert read(out, "answer_key.json")["sample_count"] == 2


def test_blind_contract_and_packet_content(tmp_path):
    row = sample()
    poison = dict.fromkeys(FORBIDDEN, "買進 推薦 必買")
    for obj in (row, row["snapshot"], row["technical_indicators"], row["institutional_flow"]):
        obj.update({k: v for k, v in poison.items() if k != "realized_outcomes"})
    out = run(tmp_path, [row], "--include-neutral-prompt")
    raw = (out / "blind_packets.json").read_text()
    assert not any(s in raw for s in (*FORBIDDEN, "secret_future_return", "123456"))
    (packet,) = json.loads(raw)
    assert set(packet) == {
        "sample_id",
        "symbol",
        "symbol_name",
        "signal_date",
        "packet_a",
        "packet_b",
        "packet_a_with_prompt",
        "packet_b_with_prompt",
    }
    (key,) = read(out, "answer_key.json")["samples"]
    assert key["sample_id"] == packet["sample_id"]
    assert key["realized_outcomes"] == row["realized_outcomes"]
    versions = {key[f"packet_{side}_version"]: packet[f"packet_{side}"] for side in "ab"}
    legacy, modern = versions["v1_legacy"], versions["v2_6d_pure_data"]
    assert key["line_counts"] == {"v1": len(legacy.splitlines()), "v2": len(modern.splitlines())}
    assert len(modern.splitlines()) < 0.70 * len(legacy.splitlines())
    for word in ("前一交易日柱體", "-0.250", "MA20 5日斜率公式", "OBV 比較起日累積值"):
        assert word in legacy
    for word in ("RSI14", "BIAS20", "近 10 交易日", "三大法人", "大盤環境"):
        assert word not in legacy and word in modern
    for word in (
        "盤中快照",
        "已收盤確認",
        "指標日K截至 2026-01-14",
        "行情日 2026-01-15",
        "未納入日K重算",
        "區間漲跌",
        "價位結構與波段位階",
        "動能與波動",
        "量能與籌碼",
        "基本面估值",
        "本資料包不含新聞",
        "外資 0 / —",
        "61.40",
        "+3.75%",
        "-1.25%",
        "8.25",
        "58.50%",
        "| 2026-01-05 |",
        "0.89x",
    ):
        assert word in modern
    assert "| 2026-01-04 |" not in modern
    assert "融資" in " ".join(key["missing_dimensions"])
    for side in "ab":
        prompt = packet[f"packet_{side}_with_prompt"]
        assert "短波段" in prompt and prompt.endswith(packet[f"packet_{side}"])
    rubric = (out / "rubric.md").read_text()
    assert all(w in rubric for w in ("資料誤讀", "幻覺率", "結論一致性", "失效條件", "解盲"))


def test_missing_values_and_rebuild_from_snapshot(tmp_path):
    thin = sample()
    thin.update(snapshot={}, technical_indicators=None)
    full = sample(1)
    dates = [f"2025-12-{day:02d}" for day in range(1, 32)]
    full.update(
        is_final=True,
        technical_indicators=None,
        snapshot={
            "recent_closes": list(range(80, 111)),
            "recent_close_dates": dates,
            "fetched_at": "2025-12-31T08:00:00Z",
        },
    )
    out = run(tmp_path, [thin, full])
    for row, key in zip(read(out, "blind_packets.json"), read(out, "answer_key.json")["samples"], strict=True):
        assert "packet_a_with_prompt" not in row
        packet = row["packet_a" if key["packet_a_version"] == "v2_6d_pure_data" else "packet_b"]
        if row["symbol"] == thin["symbol"]:
            assert "資料不足" in packet and "RSI14：0" not in packet
        else:
            assert "RSI14：100.00" in packet and "| 2025-12-31 |" in packet
            assert "ATR14：—" in packet


def test_sqlite_completed_only_uri_readonly_and_no_new_database(tmp_path, monkeypatch):
    path = tmp_path / "快照 ?#.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE stock_analysis_cache(symbol, record_date, full_result, analysis_is_final, validation_status)"
        )
        for i, status in enumerate(("validated", "pending", "skipped")):
            row = sample(i)
            conn.execute(
                "INSERT INTO stock_analysis_cache VALUES(?,?,?,?,?)",
                (row["symbol"], row["signal_date"], json.dumps(row), i != 0, status),
            )
    original = path.read_bytes()
    connect = sqlite3.connect
    uris = []

    def observed(database, **kwargs):
        uris.append((database, kwargs))
        db = connect(database, **kwargs)
        db.set_authorizer(
            lambda action, *_: (
                sqlite3.SQLITE_OK
                if action
                in (
                    sqlite3.SQLITE_SELECT,
                    sqlite3.SQLITE_READ,
                    sqlite3.SQLITE_FUNCTION,
                    sqlite3.SQLITE_PRAGMA,
                    sqlite3.SQLITE_TRANSACTION,
                )
                else sqlite3.SQLITE_DENY
            )
        )
        return db

    monkeypatch.setattr(sqlite3, "connect", observed)
    out = tmp_path / "out"
    exporter.main(["--sqlite-db", str(path), "--output-dir", str(out)])
    assert uris == [(path.as_uri() + "?mode=ro", {"uri": True})]
    assert path.read_bytes() == original
    (blind,) = read(out, "blind_packets.json")
    assert blind["symbol"] == sample()["symbol"]
    missing = tmp_path / "missing.db"
    with pytest.raises(SystemExit):
        exporter.main(["--sqlite-db", str(missing), "--output-dir", str(out)])
    assert not missing.exists()


def test_radar_native_snapshot_pairs_outcomes_by_candidate_id(tmp_path):
    path = tmp_path / "radar.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE daily_radar_candidates(id, symbol, name, input_snapshot, data_dates)")
        db.execute(
            "CREATE TABLE daily_radar_forward_validation_results(candidate_id, status, signal_date, window_days, outcome, validation_version)"
        )
        for i in (1, 2):
            db.execute(
                "INSERT INTO daily_radar_candidates VALUES(?,?,?,?,?)",
                (
                    i,
                    f"{i}.TW",
                    "測試",
                    json.dumps({"ohlcv": {"close": 107}, "indicators": {"rsi14": 65}}),
                    '{"ohlcv":"2026-01-15","technical_indicators":"2026-01-15"}',
                ),
            )
        for window, status in ((5, "validated"), (10, "validated"), (20, "pending")):
            db.execute(
                "INSERT INTO daily_radar_forward_validation_results VALUES(?,?,?,?,?,?)",
                (1, status, "2026-01-15", window, '{"next_return":2}', "current"),
            )
    out = tmp_path / "out"
    exporter.main(["--sqlite-db", str(path), "--output-dir", str(out)])
    (blind,) = read(out, "blind_packets.json")
    assert blind["symbol"] == "1.TW" and "next_return" not in str(blind)
    assert "RSI14：65.00" in (blind["packet_a"] + blind["packet_b"])
    (key,) = read(out, "answer_key.json")["samples"]
    assert [w["window_days"] for w in key["realized_outcomes"]] == [5, 10]


def test_output_cannot_replace_input(tmp_path):
    source = tmp_path / "blind_packets.json"
    contents = json.dumps([sample()])
    source.write_text(contents)
    with pytest.raises(SystemExit):
        exporter.main(["--input-json", str(source), "--output-dir", str(tmp_path)])
    assert source.read_text() == contents


def test_analysis_cache_requires_matching_validated_replay(tmp_path):
    db_path = tmp_path / "cache.sqlite"
    row = sample()
    row.update(_calibration_replay_input={"base_score": 80}, is_final=True)
    del row["realized_outcomes"]
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE stock_analysis_cache(id, symbol, record_date, analysis_type, strategy_version, analysis_is_final, full_result)"
        )
        db.execute(
            "CREATE TABLE analysis_calibration_samples(id, symbol, record_date, analysis_type, strategy_version, replay_input)"
        )
        db.execute(
            "CREATE TABLE analysis_forward_validation_results(sample_id, signal_date, status, window_days, validation_version, outcome)"
        )
        for i, replay, status in ((1, 80, "validated"), (2, 79, "validated"), (3, 80, "pending")):
            identity = (f"{i}.TW", row["signal_date"], "general", "strategy")
            current = {**row, "symbol": identity[0]}
            db.execute("INSERT INTO stock_analysis_cache VALUES(?,?,?,?,?,?,?)", (i, *identity, 1, json.dumps(current)))
            db.execute(
                "INSERT INTO analysis_calibration_samples VALUES(?,?,?,?,?,?)",
                (i, *identity, json.dumps({"base_score": replay})),
            )
            db.execute(
                "INSERT INTO analysis_forward_validation_results VALUES(?,?,?,?,?,?)",
                (i, row["signal_date"], status, 20, "current", '{"forward_return":5}'),
            )
    out = tmp_path / "out"
    exporter.main(["--sqlite-db", str(db_path), "--output-dir", str(out)])
    (packet,) = read(out, "blind_packets.json")
    assert packet["symbol"] == "1.TW"
    assert all(x not in str(packet) for x in ("base_score", "forward_return"))
    (key,) = read(out, "answer_key.json")["samples"]
    assert key["realized_outcomes"][0]["outcome"] == {"forward_return": 5}


def test_explicitly_pending_or_unvalidated_records_are_never_exported(tmp_path):
    pending = dict(sample(1), validation_status="pending", is_final=True)
    out = run(tmp_path, [sample(), pending])
    assert [p["symbol"] for p in read(out, "blind_packets.json")] == [sample()["symbol"]]
    path = tmp_path / "unvalidated.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE stock_analysis_cache(symbol, record_date, analysis_is_final, full_result)")
        db.execute(
            "INSERT INTO stock_analysis_cache VALUES(?,?,1,?)",
            (pending["symbol"], pending["signal_date"], json.dumps(pending)),
        )
    with pytest.raises(SystemExit):
        exporter.main(["--sqlite-db", str(path), "--output-dir", str(tmp_path / "unknown")])


def test_corrupted_metadata_cannot_leak_into_blind_packet(tmp_path):
    row = sample()
    row["symbol_name"] = "買進"
    with pytest.raises(SystemExit):
        run(tmp_path, [row])
    assert not (tmp_path / "out" / "blind_packets.json").exists()


def test_old_indicator_cache_extends_only_matching_dates_and_preserves_nulls():
    row = sample()
    row["technical_indicators"] = {"indicator_data_date": "2026-01-14", "bias20": None}
    row["snapshot"].update(
        recent_close_dates=["2026-01-13", "2026-01-14"],
        recent_closes=[100, 103],
    )
    packet = exporter.render_v2_6d_packet(row)
    assert "| 2026-01-14 |" in packet and "BIAS20 —" in packet
    row["technical_indicators"]["indicator_data_date"] = "2026-01-12"
    assert "| 2026-01-14 |" not in exporter.render_v2_6d_packet(row)


def test_blind_packets_exclude_future_dated_facts(tmp_path):
    row = sample()
    row["market_context"]["data_date"] = "2026-01-16"
    with pytest.raises(SystemExit):
        run(tmp_path, [row])
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(("section", "payload", "path"), [
    ("technical_indicators", {"macd_trend_data_date": "2026-05-15"}, "technical_indicators.macd_trend_data_date"),
    ("chip_stability_context", {"weekly_history": [{"as_of_date": "2026-05-15"}]},
     "chip_stability_context.weekly_history[0].as_of_date"),
    ("phase1_observation", {"anchors": {"breakout_20d": {"anchor_date": "2026-05-15"}}},
     "phase1_observation.anchors.breakout_20d.anchor_date"),
    ("snapshot", {"quote_time": "2026-05-04T16:05:00Z"}, "snapshot.quote_time"),
    ("snapshot", {"recent_close_dates": ["2026-05-15"]}, "snapshot.recent_close_dates[0]"),
    ("institutional_flow", {"daily_flows": [{"date": "2026-05-15"}]}, "institutional_flow.daily_flows[0].date"),
])
def test_future_dated_sample_is_identified_and_skipped_before_sampling(tmp_path, section, payload, path):
    bad = dict(sample(1), signal_date="2026-05-04", sample_id="bad-row")
    bad.setdefault(section, {}).update(payload)
    out = run(tmp_path, [bad, sample()], "--sample-size", "1")
    assert [p["symbol"] for p in read(out, "blind_packets.json")] == [sample()["symbol"]]
    (reject,) = read(out, "answer_key.json")["rejected_samples"]
    assert reject["sample_id"] == "bad-row" and path in reject["fields"]


@pytest.mark.parametrize("source", ["realtime", "unavailable"])
def test_bar_date_is_not_quote_date_and_volume_respects_source(tmp_path, source):
    row = dict(sample(), signal_date="2026-05-04", snapshot={
        "daily_bar_date": "2026-05-04", "volume_source": source, "volume": 0,
    })
    row["technical_indicators"].update(indicator_data_date="2026-05-04", avg_volume_20=50000)
    out = run(tmp_path, [row])
    (key,) = read(out, "answer_key.json")["samples"]
    (blind,) = read(out, "blind_packets.json")
    versions = {key[f"packet_{side}_version"]: blind[f"packet_{side}"] for side in "ab"}
    assert "行情交易日：未提供" in versions["v1_legacy"]
    modern = versions["v2_6d_pure_data"]
    assert "指標日K截至 2026-05-04" in modern and "行情日 2026-05-04" not in modern
    assert "行情交易日" in key["missing_dimensions"]
    assert ("成交量" in key["missing_dimensions"]) == (source == "unavailable")
    if source == "unavailable":
        assert "成交量：0 股" not in modern and "量／全日均量 — / —" in modern
    else:
        assert "成交量：0 股" in modern and "量／全日均量 0.00x / —" in modern


def test_guard_reports_every_future_field_in_an_all_rejected_batch():
    row = dict(sample(), signal_date="2026-05-04")
    future = "2026-05-15"
    row["snapshot"].update(daily_bar_date=future, recent_high_dates=[future])
    indicators = row["technical_indicators"]
    metrics = ("indicator_data_date", "indicator_previous_date", "macd_trend_previous_date",
               "obv_window_previous_date", "obv_start_date")
    context = ("history_completed_through", "breakout_baseline_through", "volume_data_date")
    indicators.update(dict.fromkeys(metrics, future))
    indicators["input_context"].update(dict.fromkeys(context, future))
    indicators["recent_ohlcv"][-1]["date"] = future
    row["institutional_flow"]["data_date"] = future
    row["market_context"].update(data_date=future, aligned_window_end=future)
    row["chip_stability_context"].update(as_of_date=future, previous_as_of_date=future,
                                         history=[{"as_of_date": future}])
    row["phase1_observation"] = {"data_date": future}

    blind, key = exporter.export([row], 30, 42, False)
    assert blind == [] and key["sample_count"] == 0
    (rejected,) = key["rejected_samples"]
    assert rejected["symbol"] == row["symbol"] and rejected["signal_date"] == row["signal_date"]
    assert set(rejected["fields"]) == {
        "snapshot.daily_bar_date", "snapshot.recent_high_dates[0]",
        *(f"technical_indicators.{k}" for k in metrics),
        *(f"technical_indicators.input_context.{k}" for k in context),
        "technical_indicators.recent_ohlcv[13].date", "institutional_flow.data_date",
        "market_context.data_date", "market_context.aligned_window_end",
        "chip_stability_context.as_of_date", "chip_stability_context.previous_as_of_date",
        "chip_stability_context.history[0].as_of_date", "phase1_observation.data_date",
    }


def test_mis_trade_date_fallback_uses_each_packet_versions_price_requirement():
    row = sample()
    row["snapshot"].update(market_current_price=None, market_quote_time=None,
                           market_trade_date="2026-01-15", daily_bar_date="2026-01-14")
    assert "行情交易日：2026-01-15" in exporter.render_v1_legacy_packet(row)
    status = exporter.render_v2_6d_packet(row).splitlines()[1]
    assert "行情日 2026-01-15" not in status and "行情交易日" in status.split("缺口：")[1]
