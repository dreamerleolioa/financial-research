from types import SimpleNamespace

from ai_stock_sentinel.daily_radar.pool import pool_summary
from test_daily_radar_pool_summary import candidate


def test_disposal_stock_is_signal_filtered_once_even_with_a_prefilter_error():
    run = SimpleNamespace(
        universe_count=2,
        candidates=[candidate("2330.TW", reasons=["disposal_stock"])],
        errors=[
            {"code": "prefilter_rejected", "symbol": symbol, "reasons": ["disposal_stock"]}
            for symbol in ("2330.TW", "2317.TW")
        ],
    )
    summary = pool_summary(run)
    assert summary["state_counts"]["signal_filtered"] == 2
    assert summary["reason_counts"] == {"disposal_stock": 2}
    assert summary["unclassified_record_count"] == 0
