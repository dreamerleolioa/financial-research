from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


MAX_SENTINEL_SYMBOLS = 20


class SentinelAddRequest(BaseModel):
    symbol: str


class SentinelAlertOut(BaseModel):
    code: str
    severity: Literal["critical", "warning"]
    label: str
    detail: str


class SentinelAvwapAnchorOut(BaseModel):
    anchor_key: Literal["swing_low_60d", "high_volume_60d"]
    label: str
    avwap: float
    anchor_date: str | None
    broken: bool


class SentinelItemOut(BaseModel):
    symbol: str
    name: str | None = None
    sort_order: int
    created_at: datetime
    as_of_date: date | None = None
    close: float | None = None
    previous_close: float | None = None
    change_pct: float | None = None
    ma20: float | None = None
    volume: int | None = None
    avwap_freshness: Literal["fresh", "missing"] = "missing"
    avwap_anchors: list[SentinelAvwapAnchorOut] = Field(default_factory=list)
    institutional_net_shares: int | None = None
    institutional_sell_volume_pct: float | None = None
    red_flags: list[dict[str, Any]] = Field(default_factory=list)
    alerts: list[SentinelAlertOut] = Field(default_factory=list)
    status: Literal["alert", "watch", "data_gap"]


class SentinelListResponse(BaseModel):
    max_symbols: int = MAX_SENTINEL_SYMBOLS
    count: int
    as_of_date: date | None = None
    items: list[SentinelItemOut]


class SentinelDeleteResponse(BaseModel):
    deleted: bool = True
    symbol: str
