from __future__ import annotations

import copy
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_stock_sentinel.daily_radar.data_loader import (
    load_daily_radar_cache_records,
    load_daily_radar_fixture_records,
)
from ai_stock_sentinel.daily_radar.prefilter import (
    PrefilterConfig,
    prefilter_record,
    run_stage1_prefilter,
    run_stage1_prefilter_with_shadow,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "daily_radar"
ACCEPTED_SYMBOLS = ("2330.TW", "2454.TW", "3034.TW", "2303.TW")
EDGE_CASES = {
    "1101.TW": ("stale_data", "stale_core_data"),
    "2603.TW": ("rejected", "data_gap"),
    "3661.TW": ("rejected", "overextended"),
    "1605.TW": ("rejected", "margin_crowding"),
}


def _records_by_symbol() -> dict[str, dict[str, Any]]:
    return {record["symbol"]: record for record in load_daily_radar_fixture_records(FIXTURE_DIR)}


def _reason_codes(result: dict[str, Any]) -> set[str]:
    return {reason["code"] for reason in result["prefilter_reasons"]}


def test_constructive_medium_trend_keeps_heat_as_caveat_without_relaxing_data_or_margin() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["indicators"]["rsi14"] = 99
    record["medium_term_context"] = {"version": "medium-term-v1", "trend_status": "constructive",
        "as_of_date": record["record_date"], "relative_strength_60d": .1}
    result = prefilter_record(record)
    assert result["prefilter_status"] == "accepted"
    assert "overextended" in result["risk_labels"]
    assert result["observation_caveats"][0]["code"] == "overextended"
    record["medium_term_context"]["as_of_date"] = "2020-01-01"
    assert "overextended" in _reason_codes(prefilter_record(record))
    record["medium_term_context"]["as_of_date"] = record["record_date"]
    record["margin"]["margin_delta_pct"] = 99
    assert "margin_crowding" in _reason_codes(prefilter_record(record))
    del record["ohlcv"]["close"]
    assert "data_gap" in _reason_codes(prefilter_record(record))


def test_actual_turnover_overrides_price_volume_estimate_and_invalid_actual_fails_closed() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["ohlcv"]["avg_turnover_value_million"] = 200
    assert prefilter_record(record)["prefilter_status"] == "accepted"
    record["ohlcv"]["avg_turnover_value_million"] = 149.99
    assert "low_liquidity" in _reason_codes(prefilter_record(record))
    record["ohlcv"]["avg_turnover_value_million"] = None
    assert "data_gap" in _reason_codes(prefilter_record(record))


@pytest.mark.parametrize(("primary", "tracks", "tier", "threshold"), [
    ("market_trend", [], "standard", 150),
    ("market_bottoming_squeeze", [], "early_setup", 60),
    ("market_trend", ["market_trend", "market_support_retest"], "early_setup", 60),
    ("market_trend", ["trust_early_accumulation"], "early_setup", 60),
])
def test_turnover_tier_uses_any_early_track(primary, tracks, tier, threshold) -> None:
    record = _records_by_symbol()["2330.TW"]
    record["institutional_flow"].update(universe_primary_track=primary, institutional_universe_tracks=tracks)
    for amount in (80, threshold, threshold - 0.01):
        record["ohlcv"]["avg_turnover_value_million"] = amount
        result = prefilter_record(record)
        assert result["debug"]["liquidity"]["effective_threshold"] == threshold
        assert result["debug"]["liquidity"]["liquidity_tier"] == tier
        if amount >= threshold:
            assert result["prefilter_status"] == "accepted"
        else:
            assert _reason_codes(result) == {"low_liquidity"}
            assert result["prefilter_reasons"][0]["details"]["threshold"] == threshold
    record["ohlcv"]["avg_turnover_value_million"] = 80
    config = PrefilterConfig(min_avg_turnover_value_million=75, min_early_setup_turnover_value_million=65)
    assert prefilter_record(record, config=config)["debug"]["liquidity"]["effective_threshold"] == (
        65 if tier == "early_setup" else 75
    )


@pytest.mark.parametrize(("history", "ttm", "reason"), [
    ("complete", -2.0, "non_positive_ttm_eps"),
    ("pending", None, "negative_cumulative_eps"),
])
def test_fundamental_loss_is_a_comparable_shadow_with_eps_evidence(history, ttm, reason) -> None:
    record = _records_by_symbol()["2330.TW"]
    details = dict(loss_reason=reason, history_status=history, ttm_eps=ttm,
                   latest_cumulative_eps=-1.0, latest_quarter_eps=-0.5)
    signals = {"fundamental": {"is_loss_making": True, **details}}
    record["selection_signals"] = signals
    batch = run_stage1_prefilter_with_shadow([record])
    assert not batch["selected"] and not batch["excluded"]
    shadow, = batch["shadow"]
    assert shadow["shadow_cohort"] == "comparable"
    assert shadow["source_record"]["selection_signals"] == signals
    assert shadow["prefilter_reasons"] == [{
        "code": "fundamental_loss", "text": "近期財報處於虧損且無單季轉盈證據", "details": details,
    }]
    record["source_record"] = {"selection_signals": record.pop("selection_signals")}
    assert _reason_codes(prefilter_record(record)) == {"fundamental_loss"}


@pytest.mark.parametrize(("history", "cumulative", "quarter"), [
    ("pending", 1.5, None), ("unavailable", None, None), ("pending", -0.5, 0.2),
])
def test_partial_eps_history_or_turnaround_does_not_exclude(history, cumulative, quarter) -> None:
    record = _records_by_symbol()["2330.TW"]
    record["selection_signals"] = {"fundamental": {
        "history_status": history, "is_loss_making": False, "latest_cumulative_eps": cumulative,
        "latest_quarter_eps": quarter, "ttm_eps": None,
    }}
    result = prefilter_record(record)
    assert result["prefilter_status"] == "accepted"
    assert result["prefilter_reasons"] == []
    assert result["source_record"]["selection_signals"] == record["selection_signals"]


def test_disposal_rejected_as_comparable_shadow_but_warnings_remain_eligible():
    record = _records_by_symbol()["2330.TW"]
    risk = {"is_attention": True, "upcoming_ex_dividend": True}
    record["selection_signals"] = {"event_risk": risk}
    assert prefilter_record(record)["prefilter_status"] == "accepted"
    risk.update(is_disposal=True, disposal_status="upcoming", disposal_start_date="2026-12-16")
    batch = run_stage1_prefilter_with_shadow([record])
    assert not batch["selected"] and not batch["excluded"]
    shadow, = batch["shadow"]
    assert shadow["prefilter_status"] == "rejected" and shadow["shadow_cohort"] == "comparable"
    reason, = shadow["prefilter_reasons"]
    assert reason["code"] == "disposal_stock" and reason["text"] == "處於處置交易管制期間"
    assert reason["details"]["disposal_status"] == "upcoming"


def test_prefilter_shadow_pool_keeps_overflow_and_valid_rejections_but_excludes_bad_data() -> None:
    records = list(_records_by_symbol().values())

    batch = run_stage1_prefilter_with_shadow(records, selected_limit=2)

    assert len(batch["selected"]) == 2
    assert all(row["selection_status"] == "selected" for row in batch["selected"])
    shadow_by_symbol = {row["symbol"]: row for row in batch["shadow"]}
    assert {"2330.TW", "2454.TW", "3034.TW", "2303.TW"}.issuperset(
        {symbol for symbol, row in shadow_by_symbol.items() if row["shadow_reason"] == "candidate_limit"}
    )
    assert shadow_by_symbol["3661.TW"]["shadow_reason"] == "prefilter_rejected"
    assert shadow_by_symbol["1605.TW"]["shadow_reason"] == "prefilter_rejected"
    assert {row["symbol"] for row in batch["excluded"]} == {"1101.TW", "2603.TW"}


def test_prefilter_shadow_pool_deduplicates_symbols_before_selection() -> None:
    record = _records_by_symbol()["2330.TW"]

    batch = run_stage1_prefilter_with_shadow(
        [record, copy.deepcopy(record)],
        selected_limit=1,
    )

    assert [row["symbol"] for row in batch["selected"]] == ["2330.TW"]
    assert batch["shadow"] == []
    assert batch["duplicates"] == [{"symbol": "2330.TW"}]


@pytest.mark.parametrize("record_count", [3, 5])
def test_prefilter_shadow_pool_preserves_duplicate_record_multiplicity(record_count: int) -> None:
    record = _records_by_symbol()["2330.TW"]
    batch = run_stage1_prefilter_with_shadow([copy.deepcopy(record) for _ in range(record_count)])

    assert [row["symbol"] for row in batch["selected"]] == ["2330.TW"]
    assert batch["duplicates"] == [{"symbol": "2330.TW"}] * (record_count - 1)
    assert batch["shadow"] == []
    assert batch["excluded"] == []


def test_prefilter_shadow_pool_keeps_all_cohorts_when_accepted_overflow_is_large() -> None:
    base = _records_by_symbol()["2330.TW"]
    accepted = []
    for index in range(5):
        record = copy.deepcopy(base)
        record["symbol"] = f"A{index}.TW"
        accepted.append(record)
    rejected = copy.deepcopy(base)
    rejected["symbol"] = "RULE.TW"
    rejected["indicators"]["rsi14"] = 99
    eligibility = copy.deepcopy(base)
    eligibility["symbol"] = "ELIG.TW"
    eligibility["ohlcv"]["avg_volume_20"] = 1

    batch = run_stage1_prefilter_with_shadow(
        [*accepted, rejected, eligibility],
        selected_limit=1,
    )

    shadow = {row["symbol"]: row for row in batch["shadow"]}
    assert set(shadow) == {"A1.TW", "A2.TW", "A3.TW", "A4.TW", "RULE.TW", "ELIG.TW"}
    assert shadow["RULE.TW"]["shadow_cohort"] == "comparable"
    assert shadow["ELIG.TW"]["shadow_cohort"] == "eligibility_audit"


def test_loader_joins_daily_radar_fixture_records_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("Daily Radar prefilter must stay offline")

    monkeypatch.setattr(socket, "create_connection", fail_network)

    records = load_daily_radar_fixture_records(FIXTURE_DIR)

    assert len(records) == 8
    first = records[0]
    assert {
        "symbol",
        "name",
        "record_date",
        "ohlcv",
        "indicators",
        "institutional_flow",
        "margin",
        "data_dates",
        "fixture_case",
    } <= set(first)
    assert first["data_dates"] == {
        "ohlcv": "2026-05-29",
        "technical_indicators": "2026-05-29",
        "institutional_flow": "2026-05-29",
        "margin": "2026-05-29",
    }


def test_loader_reads_local_cache_like_rows_without_schema_or_orm_dependency() -> None:
    fixture_record = _records_by_symbol()["2330.TW"]
    cache_row = SimpleNamespace(
        symbol=fixture_record["symbol"],
        record_date=fixture_record["record_date"],
        technical={
            "name": fixture_record["name"],
            "ohlcv": fixture_record["ohlcv"],
            "indicators": fixture_record["indicators"],
            "data_dates": {
                "ohlcv": "2026-05-29",
                "technical_indicators": "2026-05-29",
            },
        },
        institutional={
            "institutional_flow": fixture_record["institutional_flow"],
            "data_dates": {"institutional_flow": "2026-05-29"},
        },
        fundamental={
            "margin": fixture_record["margin"],
            "data_dates": {"margin": "2026-05-29"},
        },
    )

    records = load_daily_radar_cache_records([cache_row])

    assert records == [fixture_record | {"expected_bucket_seed": None, "fixture_case": None}]


def test_loader_normalizes_flat_institutional_cache_payload_for_scoring() -> None:
    fixture_record = _records_by_symbol()["2330.TW"]
    cache_row = SimpleNamespace(
        symbol=fixture_record["symbol"],
        record_date=fixture_record["record_date"],
        technical={
            "name": fixture_record["name"],
            "ohlcv": fixture_record["ohlcv"],
            "indicators": fixture_record["indicators"],
        },
        institutional={
            "flow_label": "institutional_accumulation",
            "foreign_net_cumulative": 4200,
            "trust_net_cumulative": 1800,
            "investment_trust_buy": 1900,
            "foreign_buy": 4500,
            "three_party_net": 6500,
            "consecutive_buy_days": 5,
            "consecutive_sell_days": 0,
            "dominant_buyer": "foreign",
            "flow_strength": "strong",
            "source_provider": "finmind",
            "warnings": [],
            "data_dates": {"institutional_flow": "2026-05-29"},
        },
        fundamental={"margin": fixture_record["margin"]},
    )

    records = load_daily_radar_cache_records([cache_row])

    institutional_flow = records[0]["institutional_flow"]
    assert institutional_flow
    assert institutional_flow["flow_label"] == "institutional_accumulation"
    assert institutional_flow["foreign_net_shares"] == 4200
    assert institutional_flow["investment_trust_net_shares"] == 1800
    assert institutional_flow["three_party_net_shares"] == 6500
    assert institutional_flow["consecutive_positive_days"] == 5
    assert institutional_flow["consecutive_negative_days"] == 0
    assert institutional_flow["flow_state"] == "institutional_accumulation"


def test_prefilter_accepts_clean_fixture_records_with_debug_and_data_dates() -> None:
    records = _records_by_symbol()

    for symbol in ACCEPTED_SYMBOLS:
        result = prefilter_record(records[symbol])

        assert result["prefilter_status"] == "accepted"
        assert result["prefilter_reasons"] == []
        assert result["data_dates"] == records[symbol]["data_dates"]
        assert result["debug"]["liquidity"]["avg_turnover_value_million"] > 0
        assert result["debug"]["thresholds"]["min_price"] == pytest.approx(20.0)


def test_prefilter_accepts_same_day_institutional_track_without_recent_metrics() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "same_day_institutional",
        "institutional_universe_tracks": ["same_day_institutional"],
        "same_day_actor": "foreign",
        "same_day_net_buy": 24_680.0,
        "flow_state": "weak_confirmation",
    }

    result = prefilter_record(record)

    assert result["prefilter_status"] == "accepted"
    assert "data_gap" not in _reason_codes(result)


@pytest.mark.parametrize(
    ("track", "metric"),
    [
        ("foreign_same_day", "foreign_same_day_net_shares"),
        ("trust_same_day", "trust_same_day_net_shares"),
        ("foreign_recent_accumulation", "foreign_cumulative_net_shares"),
        ("trust_recent_accumulation", "trust_cumulative_net_shares"),
    ],
)
def test_prefilter_accepts_complete_segmented_institutional_track(
    track: str,
    metric: str,
) -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    institutional_flow = {
        "universe_primary_track": track,
        "institutional_universe_tracks": [track],
        "flow_state": "consistent_accumulation",
        metric: 1000.0,
    }
    if track.endswith("recent_accumulation"):
        actor = "foreign" if track.startswith("foreign") else "trust"
        institutional_flow[f"{actor}_consecutive_buy_days"] = 2
    record["institutional_flow"] = institutional_flow

    result = prefilter_record(record)

    assert result["prefilter_status"] == "accepted"
    assert "data_gap" not in _reason_codes(result)


def test_prefilter_rejects_segmented_recent_track_without_actor_streak() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "foreign_recent_accumulation",
        "institutional_universe_tracks": ["foreign_recent_accumulation"],
        "flow_state": "consistent_accumulation",
        "foreign_cumulative_net_shares": 1000.0,
    }

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert "institutional_flow.foreign_consecutive_buy_days" in next(
        reason["details"]["missing_fields"]
        for reason in result["prefilter_reasons"]
        if reason["code"] == "data_gap" and "missing_fields" in reason["details"]
    )


def test_prefilter_accepts_recent_track_when_source_cannot_supply_volume_ratio() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["institutional_flow"].update(
        {
            "universe_primary_track": "recent_accumulation",
            "institutional_universe_tracks": ["recent_accumulation"],
        }
    )
    record["institutional_flow"].pop("net_flow_to_avg_volume")

    result = prefilter_record(record)

    assert result["prefilter_status"] == "accepted"
    assert "data_gap" not in _reason_codes(result)


def test_prefilter_rejects_recent_track_without_accumulation_metrics() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["institutional_flow"].update(
        {
            "universe_primary_track": "recent_accumulation",
            "institutional_universe_tracks": ["recent_accumulation"],
        }
    )
    record["institutional_flow"].pop("three_party_net_shares")

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert "institutional_flow.three_party_net_shares" in next(
        reason["details"]["missing_fields"]
        for reason in result["prefilter_reasons"]
        if reason["code"] == "data_gap" and "missing_fields" in reason["details"]
    )


def test_prefilter_rejects_unknown_universe_track() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "recent_acumulation",
        "institutional_universe_tracks": ["recent_acumulation"],
        "flow_state": "weak_confirmation",
    }

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert "institutional_flow.universe_track" in next(
        reason["details"]["missing_fields"]
        for reason in result["prefilter_reasons"]
        if reason["code"] == "data_gap" and "missing_fields" in reason["details"]
    )


@pytest.mark.parametrize("invalid_value", ["bad", "NaN"])
def test_prefilter_rejects_malformed_required_margin_values(invalid_value: str) -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["margin"]["margin_delta_pct"] = invalid_value

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert "margin.margin_delta_pct" in next(
        reason["details"]["missing_fields"]
        for reason in result["prefilter_reasons"]
        if reason["code"] == "data_gap" and "missing_fields" in reason["details"]
    )


def test_prefilter_accepts_undefined_margin_percentage_with_zero_baseline_reason() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["margin"].pop("margin_delta_pct")
    record["margin"]["margin_delta_pct_unavailable_reason"] = "baseline_zero"

    result = prefilter_record(record)

    assert result["prefilter_status"] == "accepted"
    assert result["debug"]["margin"]["margin_delta_pct"] is None
    assert (
        result["debug"]["margin"]["margin_delta_pct_unavailable_reason"]
        == "baseline_zero"
    )


@pytest.mark.parametrize("symbol, expected", EDGE_CASES.items())
def test_prefilter_rejects_fixture_edge_cases_with_stable_chinese_reasons(
    symbol: str,
    expected: tuple[str, str],
) -> None:
    expected_status, expected_code = expected
    result = prefilter_record(_records_by_symbol()[symbol])

    assert result["prefilter_status"] == expected_status
    assert expected_code in _reason_codes(result)
    for reason in result["prefilter_reasons"]:
        assert {"code", "text", "details"} <= set(reason)
        assert reason["text"]
        assert any("\u4e00" <= char <= "\u9fff" for char in reason["text"])
        assert isinstance(reason["details"], dict)


def test_prefilter_hard_gates_low_liquidity_and_minimum_price() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["ohlcv"]["close"] = 9.5
    record["ohlcv"]["avg_volume_20"] = 10_000
    record["ohlcv"]["turnover_value_million"] = 0.2

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert {"low_liquidity", "min_price"} <= _reason_codes(result)
    assert result["debug"]["liquidity"]["avg_turnover_value_million"] == pytest.approx(0.095)


def test_prefilter_hard_gates_weak_long_term_structure() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["ohlcv"]["close"] = 820.0
    record["indicators"]["ma5"] = 825.0
    record["indicators"]["ma20"] = 850.0
    record["indicators"]["ma60"] = 900.0
    record["indicators"]["obv_trend"] = "falling"
    record["indicators"]["volume_ratio"] = 0.82

    result = prefilter_record(record)

    assert result["prefilter_status"] == "rejected"
    assert "weak_structure" in _reason_codes(result)
    assert result["debug"]["structure"]["close_below_ma60"] is True


def test_prefilter_rejects_core_data_dates_after_record_date() -> None:
    record = copy.deepcopy(_records_by_symbol()["2330.TW"])
    record["data_dates"]["ohlcv"] = "2026-05-30"

    result = prefilter_record(record)

    assert result["prefilter_status"] == "stale_data"
    assert "stale_core_data" in _reason_codes(result)
    stale_reason = next(
        reason
        for reason in result["prefilter_reasons"]
        if reason["code"] == "stale_core_data"
    )
    assert stale_reason["details"]["stale_fields"]["ohlcv"] == -1


def test_stage1_prefilter_limits_accepted_records_to_top_n_deterministically() -> None:
    results = run_stage1_prefilter(
        load_daily_radar_fixture_records(FIXTURE_DIR),
        limit=2,
        include_rejected=False,
    )

    assert [result["symbol"] for result in results] == ["2330.TW", "2454.TW"]
    assert {result["prefilter_status"] for result in results} == {"accepted"}
