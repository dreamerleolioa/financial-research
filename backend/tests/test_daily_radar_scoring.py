from __future__ import annotations

import json
import socket
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from ai_stock_sentinel.daily_radar.constants import DAILY_RADAR_BUCKETS, DAILY_RADAR_RISK_LABELS
from ai_stock_sentinel.daily_radar.data_loader import load_daily_radar_fixture_records
from ai_stock_sentinel.daily_radar.prefilter import prefilter_record
from ai_stock_sentinel.daily_radar.scoring import (
    RULE_BUCKETS,
    RULE_SCORE_ADJUSTMENTS,
    RULE_SIGNAL_FAMILIES,
    ScoringConfig,
    score_daily_radar_record,
    score_daily_radar_records,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "daily_radar"
FIXTURE_FILES = (
    "ohlcv.json",
    "institutional_flow.json",
    "margin.json",
    "market_context.json",
    "history_candidates.json",
)
EXPECTED_BUCKET_SYMBOLS = {
    "institutional_accumulation": "2330.TW",
    "price_volume_strengthening": "2454.TW",
    "bottoming_reversal": "3034.TW",
    "support_retest": "2303.TW",
}
EDGE_CASE_SYMBOLS = {
    "stale_data": "1101.TW",
    "data_gap": "2603.TW",
    "overextended": "3661.TW",
    "margin_crowding": "1605.TW",
}
REQUIRED_OHLCV_FIELDS = {
    "open",
    "high",
    "low",
    "close",
    "previous_close",
    "volume",
    "avg_volume_20",
    "turnover_value_million",
}
REQUIRED_INDICATOR_FIELDS = {
    "ma5",
    "ma20",
    "ma60",
    "rsi14",
    "bias20",
    "macd_histogram",
    "kd_k",
    "kd_d",
    "obv_trend",
    "mfi14",
    "atr14",
    "support_level",
    "resistance_level",
    "volume_ratio",
    "missing_trading_days_60",
}
REQUIRED_INSTITUTIONAL_FIELDS = {
    "foreign_net_shares",
    "investment_trust_net_shares",
    "dealer_net_shares",
    "three_party_net_shares",
    "consecutive_positive_days",
    "consecutive_negative_days",
    "dominant_participant",
    "flow_state",
    "net_flow_to_avg_volume",
    "risk_flags",
}
REQUIRED_MARGIN_FIELDS = {
    "margin_balance",
    "margin_delta",
    "margin_delta_pct",
    "short_balance",
    "short_delta",
    "short_delta_pct",
    "margin_to_volume",
    "risk_flags",
}
PROHIBITED_FIXTURE_COPY = (
    "recommendation",
    "recommended",
    "buy",
    "sell",
    "target_price",
    "win_rate",
    "買進",
    "賣出",
    "加碼",
    "出場建議",
    "目標價",
    "勝率",
    "推薦",
)


def _load_fixture(file_name: str) -> dict[str, Any]:
    path = FIXTURE_DIR / file_name
    assert path.is_file(), f"Missing Daily Radar fixture: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _load_all_fixtures() -> dict[str, dict[str, Any]]:
    return {file_name: _load_fixture(file_name) for file_name in FIXTURE_FILES}


def _records_by_symbol(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {record["symbol"]: record for record in payload["records"]}


def _joined_records_by_symbol() -> dict[str, dict[str, Any]]:
    return {record["symbol"]: record for record in load_daily_radar_fixture_records(FIXTURE_DIR)}


def _market_context() -> dict[str, Any]:
    return _load_fixture("market_context.json")


def _weak_market_context() -> dict[str, Any]:
    market_context = deepcopy(_market_context())
    market_context["market"] |= {
        "above_ma20": False,
        "above_ma60": False,
        "volatility_state": "elevated",
        "market_risk_flags": ["market_weakness"],
    }
    return market_context


def _price_history(start: date, closes: list[float]) -> list[dict[str, Any]]:
    return [
        {"date": (start + timedelta(days=index)).isoformat(), "close": close}
        for index, close in enumerate(closes)
    ]


def _market_context_with_benchmark(closes: list[float]) -> dict[str, Any]:
    market_context = deepcopy(_market_context())
    market_context["market"]["data_date"] = "2026-05-29"
    market_context["benchmark"] = {
        "symbol": "TAIEX",
        "yfinance_symbol": "^TWII",
        "price_history": _price_history(date(2026, 5, 9), closes),
        "data_dates": {"market_index": "2026-05-29"},
    }
    return market_context


def _scaled_price_record(record: dict[str, Any], factor: float) -> dict[str, Any]:
    scaled = deepcopy(record)
    for key in ("open", "high", "low", "close", "previous_close"):
        scaled["ohlcv"][key] *= factor
    for key in (
        "ma5",
        "ma20",
        "ma60",
        "macd_histogram",
        "atr14",
        "support_level",
        "resistance_level",
    ):
        scaled["indicators"][key] *= factor
    return scaled


def _assert_score_contract(result: dict[str, Any]) -> None:
    assert set(result["bucket_scores"]) == set(DAILY_RADAR_BUCKETS)
    assert 0 <= result["observation_score"] <= 100
    assert result["primary_bucket"] in DAILY_RADAR_BUCKETS
    assert all(bucket in DAILY_RADAR_BUCKETS for bucket in result["secondary_buckets"])
    assert all(label in DAILY_RADAR_RISK_LABELS for label in result["risk_labels"])
    assert result["score_breakdown"]["bucket_scores"] == result["bucket_scores"]
    assert {
        "primary_bucket_score",
        "cross_confirmation",
        "market_context",
        "freshness",
        "risk_penalties",
        "risk_adjustment",
        "observation_score",
    } <= set(result["score_breakdown"])


def test_macd_threshold_rules_are_invariant_to_stock_price_scale() -> None:
    base = deepcopy(_joined_records_by_symbol()["3034.TW"])
    base["indicators"].pop("macd_hist_pct", None)
    scaled = _scaled_price_record(base, 10.0)

    base_result = score_daily_radar_record(base, market_context=_market_context())
    scaled_result = score_daily_radar_record(scaled, market_context=_market_context())

    assert scaled_result["bucket_scores"]["bottoming_reversal"] == base_result["bucket_scores"]["bottoming_reversal"]
    assert scaled_result["bucket_scores"]["support_retest"] == base_result["bucket_scores"]["support_retest"]
    expected_pct = base["indicators"]["macd_histogram"] / base["ohlcv"]["close"] * 100
    for rule_id in ("bottoming_macd_improving", "support_retest_macd_stable"):
        base_rule = next(rule for rule in base_result["matched_rules"] if rule["rule_id"] == rule_id)
        scaled_rule = next(rule for rule in scaled_result["matched_rules"] if rule["rule_id"] == rule_id)
        assert base_rule["details"]["macd_hist_pct"] == pytest.approx(expected_pct)
        assert scaled_rule["details"]["macd_hist_pct"] == pytest.approx(
            base_rule["details"]["macd_hist_pct"]
        )


def test_daily_radar_fixtures_load_from_local_json_files_without_network(monkeypatch) -> None:
    def fail_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("Daily Radar fixture tests must not open network connections")

    monkeypatch.setattr(socket, "create_connection", fail_network)

    payloads = _load_all_fixtures()

    assert set(payloads) == set(FIXTURE_FILES)
    for file_name, payload in payloads.items():
        assert (FIXTURE_DIR / file_name).is_relative_to(Path(__file__).parent)
        assert payload["fixture_version"] == "daily-radar-contract-v1"


def test_daily_radar_core_fixture_records_are_joinable_and_complete() -> None:
    payloads = _load_all_fixtures()
    ohlcv_records = _records_by_symbol(payloads["ohlcv.json"])
    flow_records = _records_by_symbol(payloads["institutional_flow.json"])
    margin_records = _records_by_symbol(payloads["margin.json"])

    expected_symbols = set(EXPECTED_BUCKET_SYMBOLS.values()) | set(EDGE_CASE_SYMBOLS.values())
    assert set(ohlcv_records) == expected_symbols
    assert set(flow_records) == expected_symbols
    assert set(margin_records) == expected_symbols

    for symbol in expected_symbols:
        ohlcv_record = ohlcv_records[symbol]
        flow_record = flow_records[symbol]
        margin_record = margin_records[symbol]

        assert ohlcv_record["record_date"] == "2026-05-29"
        assert flow_record["record_date"] == "2026-05-29"
        assert margin_record["record_date"] == "2026-05-29"
        assert ohlcv_record["data_dates"]
        assert flow_record["data_dates"]
        assert margin_record["data_dates"]
        assert REQUIRED_OHLCV_FIELDS <= set(ohlcv_record["ohlcv"])
        assert REQUIRED_INDICATOR_FIELDS <= set(ohlcv_record["indicators"])
        assert REQUIRED_INSTITUTIONAL_FIELDS <= set(flow_record["institutional_flow"])
        assert REQUIRED_MARGIN_FIELDS <= set(margin_record["margin"])
        assert ohlcv_record["ohlcv"]["volume"] > 0


def test_daily_radar_fixtures_seed_all_four_observation_buckets() -> None:
    payloads = _load_all_fixtures()
    ohlcv_records = _records_by_symbol(payloads["ohlcv.json"])
    flow_records = _records_by_symbol(payloads["institutional_flow.json"])
    margin_records = _records_by_symbol(payloads["margin.json"])

    for bucket, symbol in EXPECTED_BUCKET_SYMBOLS.items():
        assert ohlcv_records[symbol]["expected_bucket_seed"] == bucket
        assert flow_records[symbol]["expected_bucket_seed"] == bucket
        assert margin_records[symbol]["expected_bucket_seed"] == bucket


def test_daily_radar_fixtures_include_prefilter_edge_cases() -> None:
    payloads = _load_all_fixtures()
    ohlcv_records = _records_by_symbol(payloads["ohlcv.json"])
    flow_records = _records_by_symbol(payloads["institutional_flow.json"])
    margin_records = _records_by_symbol(payloads["margin.json"])

    for fixture_case, symbol in EDGE_CASE_SYMBOLS.items():
        assert ohlcv_records[symbol]["fixture_case"] == fixture_case
        assert flow_records[symbol]["fixture_case"] == fixture_case
        assert margin_records[symbol]["fixture_case"] == fixture_case

    stale_symbol = EDGE_CASE_SYMBOLS["stale_data"]
    assert ohlcv_records[stale_symbol]["data_dates"]["ohlcv"] < ohlcv_records[stale_symbol]["record_date"]
    assert "stale_data" in flow_records[stale_symbol]["institutional_flow"]["risk_flags"]

    gap_symbol = EDGE_CASE_SYMBOLS["data_gap"]
    assert ohlcv_records[gap_symbol]["indicators"]["missing_trading_days_60"] > 0
    assert "data_gap" in margin_records[gap_symbol]["margin"]["risk_flags"]

    overextended_symbol = EDGE_CASE_SYMBOLS["overextended"]
    assert ohlcv_records[overextended_symbol]["indicators"]["rsi14"] >= 80
    assert ohlcv_records[overextended_symbol]["indicators"]["bias20"] >= 20
    assert "overextended" in margin_records[overextended_symbol]["margin"]["risk_flags"]

    crowded_symbol = EDGE_CASE_SYMBOLS["margin_crowding"]
    assert margin_records[crowded_symbol]["margin"]["margin_delta_pct"] >= 10
    assert margin_records[crowded_symbol]["margin"]["margin_to_volume"] >= 4
    assert "margin_crowding" in margin_records[crowded_symbol]["margin"]["risk_flags"]


def test_daily_radar_auxiliary_fixtures_cover_market_context_and_history() -> None:
    payloads = _load_all_fixtures()
    market_context = payloads["market_context.json"]
    history_records = payloads["history_candidates.json"]["records"]

    assert market_context["record_date"] == "2026-05-29"
    assert market_context["data_dates"]
    assert market_context["data_dates"]["market_index"] == "2026-05-29"
    assert market_context["market"]["index_symbol"] == "TAIEX"
    assert market_context["market"]["regime"] == "constructive"
    assert market_context["market"]["freshness"] == "fresh"
    assert market_context["market"]["volatility_state"] == "normal"
    assert {override["fixture_case"] for override in market_context["symbol_overrides"]} == {
        "stale_data",
        "data_gap",
    }
    assert {record["repeat_status"] for record in history_records} >= {"repeat", "cooled_down"}
    assert {record["primary_bucket"] for record in history_records} >= {
        "institutional_accumulation",
        "support_retest",
    }


def test_daily_radar_fixture_text_uses_observation_risk_language_only() -> None:
    fixture_text = "\n".join(
        (FIXTURE_DIR / file_name).read_text(encoding="utf-8").lower()
        for file_name in FIXTURE_FILES
    )

    for prohibited in PROHIBITED_FIXTURE_COPY:
        assert prohibited.lower() not in fixture_text


def test_daily_radar_scoring_assigns_each_seed_fixture_primary_bucket() -> None:
    records = _joined_records_by_symbol()
    scored = score_daily_radar_records(
        records.values(),
        market_context=_market_context(),
        prefilter_results=[prefilter_record(record) for record in records.values()],
    )
    scored_by_symbol = {result["symbol"]: result for result in scored}

    for bucket, symbol in EXPECTED_BUCKET_SYMBOLS.items():
        result = scored_by_symbol[symbol]

        _assert_score_contract(result)
        assert result["primary_bucket"] == bucket
        assert result["bucket_scores"][bucket] == max(result["bucket_scores"].values())
        assert result["score_breakdown"]["primary_bucket_score"] == result["bucket_scores"][bucket]
        assert result["score_breakdown"]["cross_confirmation"]["score"] > 0
        assert result["score_breakdown"]["market_context"]["score"] > 0
        assert result["score_breakdown"]["freshness"]["score"] > 0


def test_daily_radar_scoring_caps_correlated_signal_families_with_trace() -> None:
    result = score_daily_radar_record(
        _joined_records_by_symbol()["3034.TW"],
        market_context=_market_context(),
    )
    bucket = result["score_breakdown"]["bucket_signal_families"]["bottoming_reversal"]
    momentum = bucket["families"]["momentum"]
    momentum_rules = [
        rule
        for rule in result["matched_rules"]
        if rule.get("signal_family") == "momentum"
        and rule["rule_id"].startswith("bottoming_")
    ]

    assert momentum["raw_positive_score"] > momentum["cap"]
    assert momentum["effective_score"] == momentum["cap"]
    assert bucket["raw_score"] > bucket["effective_score"]
    assert bucket["capped_points"] > 0
    assert sum(rule["raw_score_adjustment"] for rule in momentum_rules) == momentum[
        "raw_positive_score"
    ]
    assert sum(rule["effective_score_adjustment"] for rule in momentum_rules) == pytest.approx(
        momentum["effective_score"]
    )
    assert sum(rule["capped_points"] for rule in momentum_rules) == pytest.approx(
        momentum["capped_points"]
    )


def test_daily_radar_family_caps_never_reduce_negative_rule_penalties() -> None:
    record = deepcopy(_joined_records_by_symbol()["2303.TW"])
    support = record["indicators"]["support_level"]
    record["ohlcv"]["close"] = support * 0.99

    result = score_daily_radar_record(record, market_context=_market_context())
    price_structure = result["score_breakdown"]["bucket_signal_families"]["support_retest"][
        "families"
    ]["price_structure"]
    negative_rule = next(
        rule
        for rule in result["matched_rules"]
        if rule["rule_id"] == "support_retest_close_below_support"
    )

    assert price_structure["negative_score"] == -20
    assert negative_rule["raw_score_adjustment"] == -20
    assert negative_rule["effective_score_adjustment"] == -20
    assert negative_rule["capped_points"] == 0


def test_daily_radar_family_cap_exact_boundary_has_no_capped_points() -> None:
    result = score_daily_radar_record(
        _joined_records_by_symbol()["2303.TW"],
        market_context=_market_context(),
    )
    momentum = result["score_breakdown"]["bucket_signal_families"]["support_retest"][
        "families"
    ]["momentum"]
    macd_rule = next(
        rule
        for rule in result["matched_rules"]
        if rule["rule_id"] == "support_retest_macd_stable"
    )

    assert momentum["raw_positive_score"] == momentum["cap"]
    assert momentum["capped_points"] == 0
    assert macd_rule["capped_points"] == 0


def test_daily_radar_missing_scoring_inputs_are_rejected_and_never_add_positive_points() -> None:
    record = {
        "symbol": "2330.TW",
        "name": "台積電",
        "record_date": "2026-05-29",
        "ohlcv": {
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "previous_close": 100.0,
            "volume": 2_000_000,
            "avg_volume_20": 2_000_000,
            "turnover_value_million": 202.0,
        },
        "indicators": {},
        "institutional_flow": {},
        "margin": {},
        "data_dates": {
            "ohlcv": "2026-05-29",
            "technical_indicators": "2026-05-29",
            "institutional_flow": "2026-05-29",
            "margin": "2026-05-29",
        },
    }

    prefilter = prefilter_record(record)
    result = score_daily_radar_record(record, prefilter_result=prefilter)

    assert prefilter["prefilter_status"] == "rejected"
    assert any(reason["code"] == "data_gap" for reason in prefilter["prefilter_reasons"])
    assert result["bucket_scores"] == {
        "institutional_accumulation": 0,
        "price_volume_strengthening": 6,
        "bottoming_reversal": 10,
        "support_retest": 0,
    }
    assert result["matched_rules"] == []
    assert "data_gap" in result["risk_labels"]
    assert result["observation_score"] == 0


@pytest.mark.parametrize("prices, flow, penalty", [
    ({}, {}, 10),
    ({}, {"consecutive_positive_days": 0, "same_day_net_buy": 100}, 10),
    ({"high": 101.925, "low": 98.425}, {}, 10),  # 3.5% range, 55% upper wick
    ({"high": 102, "low": 99}, {}, 0),
    ({"high": 102, "low": 98}, {}, 0),
    ({"open": 102}, {}, 0),
    ({"high": None}, {}, 0),
    ({"low": float("nan")}, {}, 0),
    ({"close": 0}, {}, 0),
    ({}, {"consecutive_positive_days": 2}, 0),
    ({}, {"consecutive_positive_days": None}, 0),
    ({}, {"consecutive_positive_days": float("inf")}, 0),
    ({}, {"three_party_net_shares": None}, 0),
    ({}, {"three_party_net_shares": -1}, 0),
    ({}, {"same_day_net_buy": 0}, 0),
    ({}, {"cumulative_net_buy": 6350}, 0),
])
def test_single_day_upper_wick_penalty_is_ablated_only_with_complete_evidence(prices, flow, penalty):
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["ohlcv"].update({"open": 100, "close": 100, "low": 98, "high": 103, **prices})
    record["institutional_flow"].update({"consecutive_positive_days": 1, **flow})
    code = "institutional_single_day_upper_wick_risk"
    scored = score_daily_radar_record(record)
    excluded = score_daily_radar_record(record, excluded_rule_codes={code})
    bucket = "institutional_accumulation"
    assert excluded["bucket_scores"][bucket] - scored["bucket_scores"][bucket] == penalty
    assert (code in scored["score_breakdown"]["selection_rule_codes"]) == bool(penalty)


def test_daily_radar_scores_same_day_only_institutional_net_buy_signal() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "same_day_institutional",
        "institutional_universe_tracks": ["same_day_institutional"],
        "same_day_actor": "foreign",
        "same_day_net_buy": 24_680.0,
        "foreign_net_shares": 24_680.0,
        "flow_state": "same_day_net_buy",
    }
    prefilter = prefilter_record(record)

    result = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter,
    )
    ablated = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter,
        excluded_rule_codes={"institutional_same_day_net_buy"},
    )

    assert prefilter["prefilter_status"] == "accepted"
    assert result["bucket_scores"]["institutional_accumulation"] == (
        ablated["bucket_scores"]["institutional_accumulation"] + 8
    )


def test_daily_radar_scores_segmented_same_day_net_buy_signal() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "foreign_same_day",
        "institutional_universe_tracks": ["foreign_same_day"],
        "foreign_same_day_net_shares": 24_680.0,
        "same_day_actor": "foreign",
        "same_day_net_buy": 24_680.0,
        "foreign_net_shares": 24_680.0,
        "flow_state": "same_day_net_buy",
    }
    prefilter = prefilter_record(record)

    result = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter,
    )
    ablated = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter,
        excluded_rule_codes={"institutional_same_day_net_buy"},
    )

    assert prefilter["prefilter_status"] == "accepted"
    assert result["bucket_scores"]["institutional_accumulation"] == (
        ablated["bucket_scores"]["institutional_accumulation"] + 8
    )


def test_daily_radar_scores_actor_specific_recent_net_positive() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["institutional_flow"] = {
        "universe_primary_track": "foreign_recent_accumulation",
        "institutional_universe_tracks": ["foreign_recent_accumulation"],
        "foreign_cumulative_net_shares": 12_000.0,
        "foreign_consecutive_buy_days": 2,
        "consecutive_positive_days": 2,
        "foreign_net_shares": 4_000.0,
        "flow_state": "consistent_accumulation",
    }
    prefilter = prefilter_record(record)

    result = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter,
    )

    assert prefilter["prefilter_status"] == "accepted"
    net_rule = next(
        rule
        for rule in result["matched_rules"]
        if rule["rule_id"] == "institutional_net_positive"
    )
    assert net_rule["details"]["three_party_net"] == 0.0
    assert net_rule["details"]["foreign_cumulative_net"] == 12_000.0
    assert net_rule["details"]["trust_cumulative_net"] == 0.0


def test_daily_radar_same_day_signal_does_not_double_count_existing_flow_rule() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["institutional_flow"].update(
        {
            "institutional_universe_tracks": [
                "same_day_institutional",
                "recent_accumulation",
            ],
            "same_day_actor": "foreign",
            "same_day_net_buy": 24_680.0,
        }
    )

    result = score_daily_radar_record(record, market_context=_market_context())
    ablated = score_daily_radar_record(
        record,
        market_context=_market_context(),
        excluded_rule_codes={"institutional_same_day_net_buy"},
    )

    assert result["bucket_scores"]["institutional_accumulation"] == ablated["bucket_scores"][
        "institutional_accumulation"
    ]


def test_daily_radar_scoring_fails_closed_on_future_core_data_date() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["data_dates"]["institutional_flow"] = "2026-05-30"

    result = score_daily_radar_record(
        record,
        prefilter_result={
            "prefilter_status": "accepted",
            "prefilter_reasons": [],
        },
    )

    assert "data_gap" in result["risk_labels"]
    assert any(
        penalty["label"] == "data_gap"
        for penalty in result["score_breakdown"]["risk_penalties"]
    )


@pytest.mark.parametrize(
    ("symbol", "section", "field", "forbidden_rule"),
    [
        ("2454.TW", "indicators", "ma20", "price_volume_ma20_reclaim"),
        ("2454.TW", "ohlcv", "previous_close", "price_volume_close_above_previous"),
        ("3034.TW", "ohlcv", "previous_close", "bottoming_close_recovers"),
        ("3034.TW", "indicators", "kd_d", "bottoming_kd_low_turn"),
        ("2303.TW", "indicators", "atr14", "support_retest_near_key_level"),
        ("2303.TW", "ohlcv", "previous_close", "support_retest_reclaimed_area"),
    ],
)
def test_daily_radar_missing_rule_operand_never_emits_positive_rule(
    symbol: str,
    section: str,
    field: str,
    forbidden_rule: str,
) -> None:
    record = deepcopy(_joined_records_by_symbol()[symbol])
    record[section][field] = None

    result = score_daily_radar_record(record, market_context=_market_context())

    assert forbidden_rule not in {rule["rule_id"] for rule in result["matched_rules"]}


def test_daily_radar_scoring_keeps_secondary_buckets_for_other_matched_setups() -> None:
    records = _joined_records_by_symbol()

    price_volume = score_daily_radar_record(records["2454.TW"], market_context=_market_context())
    bottoming = score_daily_radar_record(records["3034.TW"], market_context=_market_context())

    assert price_volume["primary_bucket"] == "price_volume_strengthening"
    assert "institutional_accumulation" in price_volume["secondary_buckets"]
    assert price_volume["bucket_scores"]["institutional_accumulation"] >= 55

    assert bottoming["primary_bucket"] == "bottoming_reversal"
    assert "support_retest" in bottoming["secondary_buckets"]
    assert bottoming["bucket_scores"]["support_retest"] >= 55


def test_daily_radar_scoring_preserves_traceable_bucket_rules_and_breakdown() -> None:
    result = score_daily_radar_record(_joined_records_by_symbol()["2303.TW"], market_context=_market_context())
    rule_ids = {rule["rule_id"] for rule in result["matched_rules"]}
    breakdown = result["score_breakdown"]

    assert result["primary_bucket"] == "support_retest"
    assert "support_retest_near_key_level" in rule_ids
    assert "support_retest_reclaimed_area" in rule_ids
    assert breakdown["bucket_scores"] == result["bucket_scores"]
    assert breakdown["cross_confirmation"]["components"]
    assert breakdown["market_context"]["label"] == "supportive"
    assert breakdown["market_context"]["details"]["regime"] == "constructive"
    assert breakdown["freshness"]["label"] == "fresh"
    assert breakdown["risk_penalties"] == []
    assert result["data_dates"]["market_index"] == "2026-05-29"
    assert result["input_snapshot"]["market_context"]["regime"] == "constructive"
    assert result["scoring_version"] == "daily-radar-scoring-v3.2"
    assert result["rule_version"] == "daily-radar-rules-v3.2"
    assert breakdown["scoring_version"] == "daily-radar-scoring-v3.2"
    assert breakdown["rule_version"] == "daily-radar-rules-v3.2"


def test_daily_radar_counterfactual_exclusion_uses_same_input_without_mutating_default_score() -> None:
    record = _joined_records_by_symbol()["2454.TW"]
    market_context = _market_context()
    baseline = score_daily_radar_record(record, market_context=market_context)
    ablated = score_daily_radar_record(
        record,
        market_context=market_context,
        excluded_rule_codes={
            "price_volume_expanded_participation",
            "price_volume_obv_rising",
            "cross_confirmation_price_volume",
        },
    )
    repeated = score_daily_radar_record(record, market_context=market_context)

    assert repeated == baseline
    assert ablated["observation_score"] < baseline["observation_score"]
    assert {
        "price_volume_expanded_participation",
        "price_volume_obv_rising",
    }.isdisjoint({rule["rule_id"] for rule in ablated["matched_rules"]})
    assert "price_volume" not in ablated["score_breakdown"]["cross_confirmation"]["components"]


def test_daily_radar_scoring_records_technical_profile_layer_trace_without_changing_scores() -> None:
    record = deepcopy(_joined_records_by_symbol()["2303.TW"])
    baseline = score_daily_radar_record(record, market_context=_market_context())
    record["technical_profile"] = {
        "version": "technical-layer-v1",
        "primary_score_inputs": {
            "ma_structure": {"state": "above_ma20", "impact": 1, "reason": "close is above MA20."},
            "support_resistance": {"state": "near_support", "impact": 1, "reason": "close is within support zone."},
        },
        "risk_overheat_filters": {
            "rsi_state": {"state": "not_overheated", "impact": 0, "reason": "RSI does not add positive score."},
            "atr_state": {"state": "normal", "impact": 0, "reason": "ATR volatility does not add positive score."},
        },
        "secondary_evidence": {
            "mfi": {"state": "neutral", "impact": 0, "reason": "MFI is secondary evidence only."},
        },
        "score_summary": {
            "primary_score": 2,
            "risk_filter_score": 0,
            "secondary_score": 0,
            "capped_total": 2,
            "technical_score": 57,
        },
        "data_quality": {
            "data_date": "2026-05-29",
            "is_final": True,
            "lookback_days_available": 80,
            "required_lookback_days": 60,
            "ohlcv_aligned": True,
            "volume_aligned": True,
            "missing_fields": [],
        },
        "formula_versions": {
            "metrics": "technical-metrics-v1",
            "layering": "technical-layer-v1",
        },
    }

    result = score_daily_radar_record(record, market_context=_market_context())
    trace = result["score_breakdown"]["technical_profile"]

    assert result["observation_score"] == baseline["observation_score"]
    assert result["bucket_scores"] == baseline["bucket_scores"]
    assert result["input_snapshot"]["technical_profile"] == record["technical_profile"]
    assert trace["version"] == "technical-layer-v1"
    assert trace["formula_versions"]["metrics"] == "technical-metrics-v1"
    assert trace["data_quality"]["lookback_days_available"] == 80
    assert trace["score_summary"]["capped_total"] == 2
    assert trace["primary_score_inputs"]["ma_structure"]["impact"] == 1
    assert trace["risk_overheat_filters"]["rsi_state"]["impact"] == 0
    assert trace["secondary_evidence"]["mfi"]["state"] == "neutral"


def test_daily_radar_scoring_applies_relative_strength_component_and_replayable_trace() -> None:
    record = deepcopy(_joined_records_by_symbol()["2303.TW"])
    record["price_history"] = _price_history(date(2026, 5, 9), [100.0 + index for index in range(21)])

    result = score_daily_radar_record(
        record,
        market_context=_market_context_with_benchmark([100.0 + index * 0.25 for index in range(21)]),
    )

    relative_strength = result["score_breakdown"]["relative_strength"]
    evidence = result["input_snapshot"]["evidence"][0]

    assert relative_strength["freshness"] == "fresh"
    assert relative_strength["benchmark_symbol"] == "TAIEX"
    assert relative_strength["lookback_days"] == 20
    assert relative_strength["relative_value"] > 0
    assert relative_strength["score"] == 6
    assert result["data_dates"]["relative_strength"] == "2026-05-29"
    assert result["input_snapshot"]["relative_strength"] == relative_strength
    assert result["input_snapshot"]["versions"] == {
        "scoring_version": "daily-radar-scoring-v3.2",
        "rule_version": "daily-radar-rules-v3.2",
        "config_version": "daily-radar-scoring-config-v3",
    }
    assert result["input_snapshot"]["replay_input"]["schema_version"] == "daily-radar-replay-input-v2"
    assert result["input_snapshot"]["replay_input"]["baseline_config"]["primary_bucket_weight"] == 0.8
    assert evidence["evidence_type"] == "relative_strength"
    assert evidence["source"]["domain"] == "daily_trigger_signal"
    assert evidence["source"]["provider"] == "deterministic_relative_strength"
    assert evidence["as_of_date"] == "2026-05-29"
    assert evidence["freshness"] == "fresh"
    assert evidence["missing_reason"] is None
    assert evidence["replay_key"] == "relative_strength:2303.TW:TAIEX:2026-05-29:L20"
    assert evidence["applicable_consumers"] == ["daily_radar"]


def test_daily_radar_scoring_penalizes_relative_underperformance_without_risk_label() -> None:
    record = deepcopy(_joined_records_by_symbol()["2303.TW"])
    record["price_history"] = _price_history(date(2026, 5, 9), [100.0 + index * 0.1 for index in range(21)])
    missing_baseline = score_daily_radar_record(record, market_context=_market_context())

    result = score_daily_radar_record(
        record,
        market_context=_market_context_with_benchmark([100.0 + index for index in range(21)]),
    )

    assert result["score_breakdown"]["relative_strength"]["score"] == -6
    assert result["score_breakdown"]["relative_strength"]["relative_value"] < 0
    assert result["observation_score"] < missing_baseline["observation_score"]
    assert "data_gap" not in result["risk_labels"]


@pytest.mark.parametrize(
    "fixture_case, symbol, expected_label, clean_symbol",
    [
        ("data_gap", "2603.TW", "data_gap", "3034.TW"),
        ("overextended", "3661.TW", "overextended", "2454.TW"),
        ("margin_crowding", "1605.TW", "margin_crowding", "2303.TW"),
        ("stale_data", "1101.TW", "data_gap", "2330.TW"),
    ],
)
def test_daily_radar_scoring_applies_fixture_risk_penalties_and_labels(
    fixture_case: str,
    symbol: str,
    expected_label: str,
    clean_symbol: str,
) -> None:
    records = _joined_records_by_symbol()
    risky = score_daily_radar_record(
        records[symbol],
        market_context=_market_context(),
        prefilter_result=prefilter_record(records[symbol]),
    )
    clean = score_daily_radar_record(records[clean_symbol], market_context=_market_context())

    assert records[symbol]["fixture_case"] == fixture_case
    assert expected_label in risky["risk_labels"]
    assert risky["observation_score"] < clean["observation_score"]
    assert risky["score_breakdown"]["risk_adjustment"] < 0
    assert any(penalty["label"] == expected_label for penalty in risky["score_breakdown"]["risk_penalties"])


def test_zero_baseline_margin_does_not_invent_percentage_in_scoring_trace() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    record["margin"].pop("margin_delta_pct")
    record["margin"]["margin_delta_pct_unavailable_reason"] = "baseline_zero"
    record["margin"]["margin_to_volume"] = 4.5

    result = score_daily_radar_record(
        record,
        market_context=_market_context(),
        prefilter_result=prefilter_record(record),
    )

    penalty = next(
        item
        for item in result["score_breakdown"]["risk_penalties"]
        if item["label"] == "margin_crowding"
    )
    assert "margin_delta_pct" not in penalty["details"]
    assert penalty["details"]["margin_delta_pct_unavailable_reason"] == "baseline_zero"
    replay_margin_debug = result["input_snapshot"]["replay_input"]["prefilter_result"]["debug"][
        "margin"
    ]
    assert replay_margin_debug["margin_delta_pct"] is None
    assert replay_margin_debug["margin_delta_pct_unavailable_reason"] == "baseline_zero"
    assert not {
        "institutional_margin_contained",
        "bottoming_margin_easing",
        "support_retest_margin_not_expanding",
    }.intersection(rule["rule_id"] for rule in result["matched_rules"])


def test_daily_radar_scoring_applies_flow_conflict_and_market_weakness_penalties() -> None:
    record = deepcopy(_joined_records_by_symbol()["2330.TW"])
    clean = score_daily_radar_record(record, market_context=_market_context())

    record["institutional_flow"] |= {
        "flow_state": "conflict",
        "foreign_net_shares": 1800,
        "investment_trust_net_shares": -1600,
        "three_party_net_shares": -120,
        "consecutive_negative_days": 3,
    }
    conflict = score_daily_radar_record(record, market_context=_market_context())
    weak_market = score_daily_radar_record(_joined_records_by_symbol()["2330.TW"], market_context=_weak_market_context())

    assert "flow_conflict" in conflict["risk_labels"]
    assert conflict["observation_score"] < clean["observation_score"]
    assert any(penalty["label"] == "flow_conflict" for penalty in conflict["score_breakdown"]["risk_penalties"])

    assert "market_weakness" in weak_market["risk_labels"]
    assert weak_market["observation_score"] < clean["observation_score"]
    assert weak_market["score_breakdown"]["market_context"]["label"] == "weak"
    assert any(
        penalty["label"] == "market_weakness"
        and penalty["details"]["market"]["market_risk_flags"] == ["market_weakness"]
        for penalty in weak_market["score_breakdown"]["risk_penalties"]
    )


@pytest.mark.parametrize(("symbol", "peer", "penalized"), [
    ("2330.TW", {}, True),
    ("2330.TW", {"industry_rank_percentile": 90, "industry_excess_return_20d": 0.05}, True),
    ("2330.TW", {"market_excess_return_20d": 0.05, "market_return_percentile": 80}, False),
    ("6488.TWO", {"market_excess_return_20d": 0.05, "market_return_percentile": 80}, True),
])
def test_divergence_removes_tailwind_and_penalizes_unconfirmed_or_otc_stocks(symbol, peer, penalized):
    record = _joined_records_by_symbol()["2330.TW"] | {
        "symbol": symbol, "selection_signals": {"peer_strength": peer},
    }
    context = _market_context()
    baseline = score_daily_radar_record(record, market_context=context)
    context["market"].update(index_breadth_divergence=True, market_risk_flags=["index_breadth_divergence"])
    result = score_daily_radar_record(record, market_context=context)
    breakdown = result["score_breakdown"]
    rule = "risk_market_breadth_divergence"
    assert (rule in breakdown["selection_rule_codes"]) is penalized
    assert breakdown["market_context"]["score"] == (0 if penalized else 4)
    assert result["observation_score"] == baseline["observation_score"] - (8 if penalized else 0)
    excluded = score_daily_radar_record(record, market_context=context, excluded_rule_codes={rule})
    assert excluded["observation_score"] == baseline["observation_score"]


@pytest.mark.parametrize("symbol", ["2330.TW", "6488.TWO"])
def test_resilient_otc_only_neutralizes_weak_market_for_otc_candidates(symbol):
    record = _joined_records_by_symbol()["2330.TW"] | {"symbol": symbol}
    context = _weak_market_context()
    context["market"].update(regime="risk_off", small_cap_resilient=True)
    result = score_daily_radar_record(record, market_context=context)
    assert ("market_weakness" in result["risk_labels"]) is symbol.endswith(".TW")
    assert result["score_breakdown"]["market_context"]["score"] == (0 if symbol.endswith(".TWO") else -4)
    assert result["score_breakdown"]["risk_adjustment"] == (0 if symbol.endswith(".TWO") else -12)


def test_legacy_market_fixture_preserves_all_scores_without_breadth():
    scores = score_daily_radar_records(_joined_records_by_symbol().values(), market_context=_market_context())
    assert {item["symbol"]: item["observation_score"] for item in scores} == {
        "2330.TW": 82, "2454.TW": 85, "3034.TW": 96, "2303.TW": 92,
        "1101.TW": 39, "2603.TW": 0, "3661.TW": 40, "1605.TW": 7,
    }


def test_daily_radar_scoring_keeps_missing_market_context_neutral_without_faking_signal() -> None:
    missing_context = {
        "record_date": "2026-05-29",
        "data_dates": {},
        "market": {
            "index_symbol": "TAIEX",
            "regime": "unknown",
            "freshness": "missing",
            "missing_reason": "market_index_ohlcv_missing",
            "market_risk_flags": ["market_context_missing"],
        },
    }

    result = score_daily_radar_record(_joined_records_by_symbol()["2330.TW"], market_context=missing_context)

    assert "market_weakness" not in result["risk_labels"]
    assert result["score_breakdown"]["market_context"]["label"] == "neutral"
    assert result["score_breakdown"]["market_context"]["score"] == 0
    assert result["input_snapshot"]["market_context"]["missing_reason"] == "market_index_ohlcv_missing"


def test_daily_radar_scoring_output_uses_observation_risk_language_only() -> None:
    results = score_daily_radar_records(_joined_records_by_symbol().values(), market_context=_market_context())
    output_text = json.dumps(results, ensure_ascii=False).lower()

    for prohibited in PROHIBITED_FIXTURE_COPY:
        assert prohibited.lower() not in output_text


def _selection_record() -> dict[str, Any]:
    record = _joined_records_by_symbol()["2330.TW"]
    record["technical_profile"] = {"temporal_evidence": {
        "bollinger_bandwidth_percentile_60d": 35, "atr_pct_percentile_60d": 65,
        "ma20_slope_pct_5d": 0.3, "macd_hist_slope_pct_3d": 0.2,
    }}
    record["selection_signals"] = {
        "fundamental": {"eps_growth_signal": True, "is_loss_making": False, "pe_band": "fair"},
        "avwap": {"freshness": "fresh", "anchors": {
            "high_volume_60d": {"available": True, "distance_to_avwap_pct": 6},
            "swing_low_60d": {"available": True, "distance_to_avwap_pct": 0},
        }},
        "active_etf": {"freshness": "fresh", "direction": "increase", "active_buy_fund_count": 2,
                       "active_sell_fund_count": 0, "added_fund_count": 1},
        "chip": {"major_holders_freshness": "fresh", "thousand_lot_delta_pct_pts": 0.5},
        "peer_strength": {"market_excess_return_20d": 0.01, "market_return_percentile": 70,
                          "industry_rank_percentile": 60},
    }
    return record


def _bucket_codes(result: dict[str, Any]) -> set[str]:
    return {
        code
        for bucket in result["score_breakdown"]["bucket_signal_families"].values()
        for family in bucket["families"].values()
        for code in family["rule_codes"]
    }


def test_v3_bucket_rules_are_capped_once_and_individually_removable() -> None:
    record = _selection_record()
    result = score_daily_radar_record(record)
    families = result["score_breakdown"]["bucket_signal_families"]
    expected = {
        "price_volume_volatility_squeeze_breakout": ("volatility", 12, 12),
        "price_volume_slope_aligned": ("momentum", 8, 18),
        "bottoming_volatility_squeeze": ("volatility", 12, 12),
        "bottoming_momentum_slope_turning": ("momentum", 8, 50),
        "support_retest_avwap_support": ("avwap", 10, 10),
        "price_volume_avwap_reclaim": ("avwap", 10, 10),
        "institutional_active_etf_consensus": ("institutional_flow", 8, 65),
        "institutional_major_holders_rising": ("major_holders", 6, 6),
    }
    assert "institutional_active_etf_new_entry" not in _bucket_codes(result)
    for code, (family, points, cap) in expected.items():
        assert RULE_SIGNAL_FAMILIES[code] == family
        assert RULE_SCORE_ADJUSTMENTS[code] == points
        bucket = RULE_BUCKETS[code]
        trace = families[bucket]["families"][family]
        assert trace["rule_codes"].count(code) == 1
        assert trace["cap"] == cap
        ablated = score_daily_radar_record(record, excluded_rule_codes={code})
        assert _bucket_codes(ablated) == _bucket_codes(result) - {code}
        assert families[bucket]["raw_score"] - ablated["score_breakdown"]["bucket_signal_families"][bucket]["raw_score"] == points
    assert families["price_volume_strengthening"]["families"]["momentum"]["effective_score"] == 18
    disabled = score_daily_radar_record(record, excluded_rule_codes=set(result["score_breakdown"]["selection_rule_codes"]))
    assert result["observation_score"] > disabled["observation_score"]
    assert {"institutional_active_etf_consensus", "institutional_major_holders_rising",
            "price_volume_volatility_squeeze_breakout", "price_volume_slope_aligned",
            "support_retest_avwap_support"} <= {rule["rule_id"] for rule in result["matched_rules"]}


def test_v3_temporal_alternatives_and_breakout_require_all_operands() -> None:
    record = _selection_record()
    record["technical_profile"]["temporal_evidence"] = {
        "atr_pct_percentile_60d": 0, "ma20_slope": {"value": 0.4}, "macd_hist_trend": {"value": 0.1},
    }
    record["indicators"]["volume_ratio"] = 1.25
    codes = _bucket_codes(score_daily_radar_record(record))
    assert {"bottoming_volatility_squeeze", "price_volume_volatility_squeeze_breakout",
            "price_volume_slope_aligned", "bottoming_momentum_slope_turning"} <= codes
    for section, key, value in [
        ("ohlcv", "previous_close", None), ("ohlcv", "previous_close", record["ohlcv"]["close"]),
        ("indicators", "ma20", record["ohlcv"]["close"]), ("indicators", "ma20", None),
        ("indicators", "volume_ratio", 1.249), ("indicators", "volume_ratio", float("inf")),
    ]:
        modified = deepcopy(record)
        modified[section][key] = value
        codes = _bucket_codes(score_daily_radar_record(modified))
        assert "price_volume_volatility_squeeze_breakout" not in codes
        assert ("bottoming_volatility_squeeze" in codes) == (key != "previous_close")


@pytest.mark.parametrize("bad", [None, False, float("nan"), float("inf"), -float("inf"), "invalid"])
def test_v3_invalid_or_missing_operands_are_neutral(bad) -> None:
    record = _selection_record()
    signals = record["selection_signals"]
    signals["active_etf"].update(active_sell_fund_count=bad, active_buy_fund_count=bad, added_fund_count=bad)
    signals["chip"].update(thousand_lot_delta_pct_pts=bad, retail_delta_pct_pts=bad, large_holder_400_lot_plus_ratio=65)
    signals["fundamental"] = {"eps_growth_signal": True, "pe_percentile": bad}
    signals["peer_strength"]["industry_rank_percentile"] = bad if bad is not None else 50
    record["indicators"]["bias20"] = 10
    record["technical_profile"]["temporal_evidence"] = {
        "bollinger_bandwidth_percentile_60d": bad, "macd_hist_slope_pct_3d": bad, "ma20_slope_pct_5d": 1,
    }
    signals["avwap"]["anchors"] = {"swing_low_60d": {"available": True, "distance_to_avwap_pct": bad}}
    result = score_daily_radar_record(record)
    record.pop("selection_signals")
    record.pop("technical_profile")
    baseline = score_daily_radar_record(record)
    for key in ("risk_labels", "bucket_scores", "observation_score", "matched_rules"):
        assert result[key] == baseline[key]
    assert result["score_breakdown"]["cross_confirmation"] == baseline["score_breakdown"]["cross_confirmation"]


@pytest.mark.parametrize(("freshness", "available", "distance", "expected"), [
    ("fresh", True, 0, True), ("fresh", True, 6, True), ("fresh", True, -0.01, False),
    ("fresh", True, 6.01, False), ("fresh", False, 4, False), ("stale", True, 4, False),
])
def test_avwap_fresh_support_window(freshness, available, distance, expected) -> None:
    record = _selection_record()
    record["selection_signals"]["avwap"] = {"freshness": freshness, "anchors": {
        "breakout_20d": {"available": True, "distance_to_avwap_pct": 1},
        "swing_low_60d": {"available": available, "distance_to_avwap_pct": distance},
    }}
    codes = _bucket_codes(score_daily_radar_record(record))
    assert ("support_retest_avwap_support" in codes) == expected
    assert ("price_volume_avwap_reclaim" in codes) == expected


def test_etf_new_entry_and_holder_alternatives_need_fresh_evidence() -> None:
    record = _selection_record()
    signals = record["selection_signals"]
    signals["active_etf"]["active_buy_fund_count"] = 1
    for holder in ({"large_holder_400_delta_pct_pts": 0.5},
                   {"large_holder_400_lot_plus_ratio": 65, "retail_delta_pct_pts": -0.1}):
        signals["chip"] = {"major_holders_freshness": "fresh", **holder}
        result = score_daily_radar_record(record)
        codes = _bucket_codes(result)
        assert "institutional_active_etf_new_entry" in codes
        assert RULE_SCORE_ADJUSTMENTS["institutional_active_etf_new_entry"] == 4
        ablated = score_daily_radar_record(record, excluded_rule_codes={"institutional_active_etf_new_entry"})
        assert _bucket_codes(ablated) == codes - {"institutional_active_etf_new_entry"}
        assert "institutional_active_etf_consensus" not in codes
        assert "institutional_major_holders_rising" in codes
        assert "active_etf" in result["score_breakdown"]["cross_confirmation"]["components"]
    signals["active_etf"]["freshness"] = "stale"
    signals["chip"]["major_holders_freshness"] = "stale"
    stale = score_daily_radar_record(record)
    assert not {"institutional_active_etf_new_entry", "institutional_major_holders_rising"} & _bucket_codes(stale)
    assert "active_etf" not in stale["score_breakdown"]["cross_confirmation"]["components"]


def test_v3_cross_confirmation_cap_and_independent_ablation() -> None:
    record = _selection_record()
    cross = score_daily_radar_record(record)["score_breakdown"]["cross_confirmation"]
    assert cross["score"] == 14
    assert set(cross["components"]) == {
        "institutional_flow", "price_volume", "technical", "fundamental_growth", "active_etf", "peer_strength",
    }
    old = {"cross_confirmation_institutional_flow", "cross_confirmation_price_volume", "cross_confirmation_technical"}
    for component, points in (("fundamental_growth", 4), ("active_etf", 2), ("peer_strength", 4)):
        result = score_daily_radar_record(record, excluded_rule_codes=old | {f"cross_confirmation_{component}"})
        actual = result["score_breakdown"]["cross_confirmation"]
        assert actual["score"] == 10 - points
        assert set(actual["components"]) == {"fundamental_growth", "active_etf", "peer_strength"} - {component}
    for field, value in (("is_loss_making", True), ("pe_band", "expensive"), ("eps_growth_signal", False)):
        changed = deepcopy(record)
        changed["selection_signals"]["fundamental"][field] = value
        assert "fundamental_growth" not in score_daily_radar_record(changed)["score_breakdown"]["cross_confirmation"]["components"]


@pytest.mark.parametrize(("fields", "points"), [
    ({"revenue_accelerating": True, "revenue_yoy_pct": 9}, 3),
    ({"revenue_yoy_pct": 20, "revenue_mom_pct": None}, 0),
    ({"revenue_yoy_pct": 30}, 0),
    ({"revenue_yoy_pct": 30, "revenue_mom_pct": float("nan")}, 0),
    ({"revenue_yoy_pct": 20, "revenue_mom_pct": 0}, 3),
    ({"revenue_yoy_pct": 20, "revenue_mom_pct": -0.1}, 0),
    ({"revenue_yoy_pct": 19.99}, 0),
    ({"revenue_yoy_pct": float("inf")}, 0),
    ({"revenue_yoy_pct": 30, "revenue_status": "stale"}, 0),
    ({"revenue_accelerating": True, "is_loss_making": True}, 0),
])
def test_monthly_revenue_confirmation_is_bounded_and_independently_ablated(fields, points):
    record = _selection_record()
    f = {"is_loss_making": False, "revenue_status": "available", **fields}
    record["selection_signals"] = {"fundamental": f}
    code = "cross_confirmation_monthly_revenue_momentum"
    result = score_daily_radar_record(record)
    baseline = score_daily_radar_record(record, excluded_rule_codes={code})
    assert result["observation_score"] == baseline["observation_score"] + points
    assert (code in result["score_breakdown"]["selection_rule_codes"]) == bool(points)
    assert code not in baseline["score_breakdown"]["selection_rule_codes"]
    if points:
        capped = _selection_record()
        capped["selection_signals"]["fundamental"].update(f)
        cross = score_daily_radar_record(capped)["score_breakdown"]["cross_confirmation"]
        assert "monthly_revenue_momentum" in cross["components"] and cross["score"] == 14


@pytest.mark.parametrize(("reliance", "slump"), [(True, False), (False, True), (True, True)])
def test_core_operating_loss_or_revenue_slump_withdraws_growth_and_penalizes_once(reliance, slump):
    record = _selection_record()
    f = record["selection_signals"]["fundamental"]
    f.update(non_operating_earnings_reliance=reliance, operating_income=-5 if reliance else 15,
             revenue_status="available", revenue_contracting=slump, revenue_accelerating=not slump,
             revenue_yoy_pct=-20 if slump else 30, revenue_mom_pct=4)
    code = "risk_core_operating_loss_or_revenue_slump"
    result = score_daily_radar_record(record)
    _assert_score_contract(result)
    breakdown = result["score_breakdown"]
    assert not {"fundamental_growth", "monthly_revenue_momentum"} & set(breakdown["cross_confirmation"]["components"])
    assert code in breakdown["selection_rule_codes"]
    penalty, = breakdown["risk_penalties"]
    assert penalty["rule_code"] == code and penalty["score_adjustment"] == -6
    if reliance:
        assert "本業" in penalty["reason"]
    if slump:
        assert "營收" in penalty["reason"]
    ablated = score_daily_radar_record(record, excluded_rule_codes={code})
    assert ablated["observation_score"] == result["observation_score"] + 6
    assert ablated["score_breakdown"]["risk_penalties"] == []


@pytest.mark.parametrize("with_selection", [False, True])
def test_legacy_replay_ranking_and_scores_are_unchanged_without_new_evidence(with_selection):
    records = _joined_records_by_symbol()
    if with_selection:
        records["2330.TW"] = _selection_record()

    def ranking():
        scores = score_daily_radar_records(records.values(), market_context=_market_context())
        return sorted((-row["observation_score"], row["symbol"], row["primary_bucket"]) for row in scores)

    before = ranking()
    for record in records.values():
        f = record.setdefault("selection_signals", {}).setdefault("fundamental", {})
        f.update(revenue_status="unavailable", operating_profit_applicability="unavailable",
                 operating_income=None, non_operating_earnings_reliance=False,
                 revenue_yoy_pct=None, revenue_accelerating=False, revenue_contracting=False)
    assert ranking() == before


@pytest.mark.parametrize(("market_excess", "market_rank", "industry_rank", "industry_excess", "expected"), [
    (0.1, 70, None, None, True), (0.1, 70, 59, 1, False), (0, 90, 60, None, False),
    (0.1, 69, 60, None, False), (0.1, 69, 65, 0.01, True), (None, None, 65, 0, False),
])
def test_peer_confirmation_market_or_industry(market_excess, market_rank, industry_rank, industry_excess, expected) -> None:
    record = _selection_record()
    record["selection_signals"]["peer_strength"] = {
        "market_excess_return_20d": market_excess, "market_return_percentile": market_rank,
        "industry_rank_percentile": industry_rank, "industry_excess_return_20d": industry_excess,
    }
    components = score_daily_radar_record(record)["score_breakdown"]["cross_confirmation"]["components"]
    assert ("peer_strength" in components) == expected


def _selection_risk_record() -> dict[str, Any]:
    record = _selection_record()
    record["indicators"]["bias20"] = 10
    record["selection_signals"].update(
        fundamental={"pe_percentile": 85},
        chip={"major_holders_freshness": "fresh", "large_holder_400_delta_pct_pts": -1,
              "lending_pressure": "elevated"},
        active_etf={"freshness": "fresh", "direction": "decrease",
                    "active_buy_fund_count": 0, "active_sell_fund_count": 2},
    )
    return record


def test_event_warnings_score_once_and_can_be_ablated_independently():
    record = _selection_record()
    risk = dict(is_attention=True, attention_date="2026-12-15", upcoming_ex_dividend=True,
                ex_dividend_date="2026-12-24", days_to_ex_dividend=9)
    record["selection_signals"]["event_risk"] = risk
    result = score_daily_radar_record(record)
    _assert_score_contract(result)
    penalties = {p["rule_code"]: p for p in result["score_breakdown"]["risk_penalties"]}
    expected = {"risk_attention_stock": -4, "risk_upcoming_ex_dividend": -3}
    assert {code: p["score_adjustment"] for code, p in penalties.items()} == expected
    assert penalties["risk_attention_stock"]["details"] == {"attention_date": "2026-12-15"}
    assert penalties["risk_upcoming_ex_dividend"]["details"] == {
        "ex_dividend_date": "2026-12-24", "days_to_ex_dividend": 9}
    for code, adjustment in expected.items():
        ablated = score_daily_radar_record(record, excluded_rule_codes={code})
        assert ablated["observation_score"] == result["observation_score"] - adjustment
    risk["is_disposal"] = True
    remaining, = score_daily_radar_record(record)["score_breakdown"]["risk_penalties"]
    assert remaining["rule_code"] == "risk_upcoming_ex_dividend"


def test_selection_penalties_are_independently_ablated_without_new_labels() -> None:
    record = _selection_risk_record()
    result = score_daily_radar_record(record)
    _assert_score_contract(result)
    breakdown = result["score_breakdown"]
    expected = {"risk_valuation_overheated": -10, "risk_lending_pressure": -8, "risk_active_etf_exit": -8}
    assert {p["rule_code"]: p["score_adjustment"] for p in breakdown["risk_penalties"]} == expected
    assert breakdown["risk_adjustment"] == -26
    for code, points in expected.items():
        ablated = score_daily_radar_record(record, excluded_rule_codes={code})
        assert ablated["observation_score"] == result["observation_score"] - points
        assert {p["rule_code"] for p in ablated["score_breakdown"]["risk_penalties"]} == expected.keys() - {code}
        assert ablated["bucket_scores"] == result["bucket_scores"]
    for code in ("institutional_active_etf_exit", "institutional_major_holders_distributing"):
        assert code in _bucket_codes(result)
        assert RULE_SCORE_ADJUSTMENTS[code] == -8
        ablated = score_daily_radar_record(record, excluded_rule_codes={code})
        assert _bucket_codes(ablated) == _bucket_codes(result) - {code}
        assert ablated["score_breakdown"]["risk_adjustment"] == -26
    record["indicators"]["bias20"] = 21
    record["selection_signals"]["fundamental"] = {"pe_band": "expensive"}
    hot = score_daily_radar_record(record, excluded_rule_codes={"risk_label_overextended"})
    assert hot["score_breakdown"]["risk_adjustment"] == -26
    assert score_daily_radar_record(record)["risk_labels"].count("overextended") == 1


@pytest.mark.parametrize("resistance", [None, 952, 950, float("inf")])
def test_selection_risk_does_not_infer_missing_zeroes_or_unbroken_resistance(resistance) -> None:
    record = _selection_risk_record()
    record["indicators"].update(resistance_level=resistance, bias20=9.99)
    signals = record["selection_signals"]
    signals["active_etf"].pop("active_buy_fund_count")
    signals["chip"]["major_holders_freshness"] = "stale"
    result = score_daily_radar_record(record)
    assert result["score_breakdown"]["risk_adjustment"] == 0
    assert not {"institutional_active_etf_exit", "institutional_major_holders_distributing"} & _bucket_codes(result)
    signals["active_etf"].update(freshness="stale", active_buy_fund_count=0)
    assert score_daily_radar_record(record)["score_breakdown"]["risk_adjustment"] == 0


def test_nested_selection_signals_do_not_hide_top_level_prices_or_indicators() -> None:
    record = _selection_risk_record()
    baseline = score_daily_radar_record(record)
    record["source_record"] = {"selection_signals": record.pop("selection_signals")}
    assert score_daily_radar_record(record) == baseline


@pytest.mark.parametrize("factory", [_selection_record, _selection_risk_record])
@pytest.mark.parametrize("excluded", [set(), {"price_volume_slope_aligned", "risk_lending_pressure"}])
def test_selection_replays_from_serialized_snapshot_alone(factory, excluded) -> None:
    record = factory()
    prefiltered = prefilter_record(record)
    scored = score_daily_radar_record(
        prefiltered, market_context=_market_context(), prefilter_result=prefiltered, excluded_rule_codes=excluded,
    )
    snapshot = scored["input_snapshot"]
    replay = json.loads(json.dumps(snapshot["replay_input"], allow_nan=False))
    assert snapshot["selection_signals"] == replay["record"]["selection_signals"] == record["selection_signals"]
    assert replay["record"]["technical_profile"] == record["technical_profile"]
    assert replay.get("excluded_rule_codes", []) == sorted(excluded)
    reproduced = score_daily_radar_record(
        replay["record"], market_context=replay["market_context"], prefilter_result=replay["prefilter_result"],
        config=ScoringConfig(**replay["baseline_config"]), excluded_rule_codes=set(replay.get("excluded_rule_codes", [])),
    )
    for field in ("observation_score", "primary_bucket", "secondary_buckets", "bucket_scores", "risk_labels", "matched_rules"):
        assert reproduced[field] == scored[field]
