from dataclasses import dataclass, field
from typing import List


@dataclass(slots=True)
class StockSnapshot:
    symbol: str
    currency: str
    current_price: float
    previous_close: float
    day_open: float
    day_high: float
    day_low: float
    volume: int
    recent_closes: List[float]
    fetched_at: str
    quote_time: str | None = None
    history_source: str | None = None
    history_adjustment: str | None = None
    volume_source: str = "realtime"
    name: str | None = None
    recent_close_dates: List[str] = field(default_factory=list)
    recent_highs: List[float] = field(default_factory=list)
    recent_lows: List[float] = field(default_factory=list)
    recent_high_dates: List[str] = field(default_factory=list)
    recent_low_dates: List[str] = field(default_factory=list)
    recent_volumes: List[float] = field(default_factory=list)
    recent_volume_dates: List[str] = field(default_factory=list)
    data_dates: dict[str, str] = field(default_factory=dict)
    high_20d: float | None = None       # 近 20 日最高收盤價
    low_20d: float | None = None        # 近 20 日最低收盤價
    support_20d: float | None = None    # 近 20 日支撐位（low_20d × 0.99）
    resistance_20d: float | None = None  # 近 20 日壓力位（high_20d × 1.01）
    exchange: str | None = None
    exchange_timezone: str | None = None
    regular_market_open: str | None = None
    regular_market_close: str | None = None

    recent_opens: list[float] = field(default_factory=list)
    recent_open_dates: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        closes = self.recent_closes
        if len(closes) >= 2:
            window = closes[-20:]
            self.high_20d = max(window)
            self.low_20d = min(window)
            self.support_20d = self.low_20d * 0.99
            self.resistance_20d = self.high_20d * 1.01
