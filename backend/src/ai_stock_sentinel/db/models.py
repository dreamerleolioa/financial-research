# backend/src/ai_stock_sentinel/db/models.py
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, LargeBinary,
    JSON, Numeric, String, Table, Text, UniqueConstraint, text, Identity, event,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from ai_stock_sentinel.db.session import Base
from ai_stock_sentinel.user_models.user import User  # noqa: F401  re-export for unified import


class UserPortfolio(Base):
    __tablename__ = "user_portfolio"
    __table_args__ = (
        Index(
            "uq_portfolio_user_symbol_active",
            "user_id",
            "symbol",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
    )

    id:          Mapped[int]        = mapped_column(Integer, primary_key=True)
    user_id:     Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    position_group_id: Mapped[str]  = mapped_column(String(36), nullable=False, default=lambda: str(uuid.uuid4()))
    symbol:      Mapped[str]        = mapped_column(String(20), nullable=False)
    entry_price: Mapped[float]      = mapped_column(Numeric(10, 2), nullable=False)
    quantity:    Mapped[int]        = mapped_column(Integer, nullable=False, default=0)
    entry_date:  Mapped[date]       = mapped_column(Date, nullable=False)
    is_active:   Mapped[bool]       = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    exit_date:   Mapped[date | None] = mapped_column(Date, nullable=True)
    exit_price:  Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    exit_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exit_fees:   Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    exit_taxes:  Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    realized_pnl: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    realized_return_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    holding_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes:       Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at:  Mapped[datetime]   = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at:  Mapped[datetime]   = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PortfolioAccountSettings(Base):
    __tablename__ = "portfolio_account_settings"
    __table_args__ = (
        CheckConstraint(
            "cash_balance >= 0",
            name="ck_portfolio_account_settings_cash_nonnegative",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    cash_balance: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class UserWatchlist(Base):
    __tablename__ = "user_watchlist"
    __table_args__ = (
        UniqueConstraint("user_id", "symbol", name="uq_user_watchlist_user_symbol"),
        Index("idx_user_watchlist_user_id", "user_id"),
        Index("idx_user_watchlist_user_sort_order", "user_id", "sort_order"),
        Index("idx_user_watchlist_symbol", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


POSITION_EVENT_TYPES = (
    "initial_entry",
    "add_entry",
    "partial_exit",
    "full_exit",
    "manual_adjustment",
)

POSITION_EVENT_SOURCES = (
    "synthetic_from_portfolio_row",
    "user_backfilled",
    "user_recorded_at_event_time",
    "manual_record_correction",
    "not_recorded",
)

POSITION_EVENT_REASON_CATEGORIES = (
    "technical",
    "institutional_flow",
    "fundamental",
    "news",
    "risk_control",
    "plan_execution",
    "emotional",
    "record_correction",
    "not_recorded",
)

POSITION_EVENT_ENTRY_REASON_CODES = (
    "breakout_confirmation",
    "pullback_held_support",
    "pullback_held_ma20",
    "institutional_flow_strengthened",
    "fundamental_thesis_improved",
    "event_or_news_catalyst",
    "long_term_accumulation",
    "value_revaluation",
    "other",
    "planned_scale_in",
    "averaging_down",
    "chasing_momentum",
    "manual_record_correction",
)

POSITION_EVENT_EXIT_REASON_CODES = (
    "target_reached",
    "trailing_stop_hit",
    "support_broken",
    "ma20_lost",
    "institutional_flow_weakened",
    "fundamental_thesis_broken",
    "news_risk_increased",
    "risk_reduction",
    "profit_protection",
    "planned_scale_out",
    "stop_loss",
    "emotional_exit",
    "manual_record_correction",
)

POSITION_EVENT_REASON_CODES = tuple(dict.fromkeys(POSITION_EVENT_ENTRY_REASON_CODES + POSITION_EVENT_EXIT_REASON_CODES))

POSITION_EVENT_PLAN_ADHERENCE_VALUES = (
    "yes",
    "partial",
    "no",
    "not_recorded",
)

POSITION_EVENT_CONFIDENCE_LEVELS = (
    "high",
    "medium",
    "low",
    "not_recorded",
)

POSITION_LIFECYCLE_SETUP_TYPES = (
    "breakout",
    "pullback",
    "mean_reversion",
    "value_revaluation",
    "earnings_or_event",
    "momentum_continuation",
    "long_term_accumulation",
    "defensive_rebalance",
    "other",
)

POSITION_LIFECYCLE_HOLDING_PERIODS = (
    "short_term",
    "swing",
    "medium_term",
    "long_term",
    "not_recorded",
)

POSITION_LIFECYCLE_DEFAULT_STOP_RULES = (
    "break_20d_low",
    "break_ma20",
    "break_ma60",
    "cost_minus_pct",
    "fixed_price",
    "no_stop_recorded",
    "not_recorded",
)

POSITION_LIFECYCLE_ADD_ENTRY_CONDITIONS = (
    "no_add_entry",
    "breakout_above_prior_high",
    "pullback_holds_ma20",
    "pullback_holds_support",
    "institutional_flow_continues",
    "profit_threshold_reached",
    "data_quality_complete_only",
    "no_averaging_down",
    "custom_plan_required",
    "not_recorded",
)


def _nullable_in_constraint(column: str, values: tuple[str, ...]) -> str:
    quoted_values = ", ".join(f"'{value}'" for value in values)
    return f"{column} IS NULL OR {column} IN ({quoted_values})"


class PositionEvent(Base):
    __tablename__ = "position_event"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('initial_entry', 'add_entry', 'partial_exit', 'full_exit', 'manual_adjustment')",
            name="ck_position_event_event_type",
        ),
        CheckConstraint(
            "source IN ('synthetic_from_portfolio_row', 'user_backfilled', 'user_recorded_at_event_time', 'manual_record_correction', 'not_recorded')",
            name="ck_position_event_source",
        ),
        CheckConstraint(
            _nullable_in_constraint("reason_category", POSITION_EVENT_REASON_CATEGORIES),
            name="ck_position_event_reason_category",
        ),
        CheckConstraint(
            _nullable_in_constraint("reason_code", POSITION_EVENT_REASON_CODES),
            name="ck_position_event_reason_code",
        ),
        CheckConstraint(
            _nullable_in_constraint("plan_adherence", POSITION_EVENT_PLAN_ADHERENCE_VALUES),
            name="ck_position_event_plan_adherence",
        ),
        CheckConstraint(
            _nullable_in_constraint("confidence_level", POSITION_EVENT_CONFIDENCE_LEVELS),
            name="ck_position_event_confidence_level",
        ),
        Index("idx_position_event_user_id", "user_id"),
        Index("idx_position_event_position_group_id", "position_group_id"),
        Index("idx_position_event_symbol", "symbol"),
        Index("idx_position_event_event_date", "event_date"),
        Index("idx_position_event_user_group_date", "user_id", "position_group_id", "event_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    position_group_id: Mapped[str] = mapped_column(String(36), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    fees: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    taxes: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    source_portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("user_portfolio.id", ondelete="SET NULL"), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    plan_adherence: Mapped[str | None] = mapped_column(String(20), nullable=True)
    confidence_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    data_quality_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PositionLifecyclePlan(Base):
    __tablename__ = "position_lifecycle_plan"
    __table_args__ = (
        UniqueConstraint("position_group_id", name="uq_position_lifecycle_plan_group"),
        CheckConstraint(
            _nullable_in_constraint("setup_type", POSITION_LIFECYCLE_SETUP_TYPES),
            name="ck_position_lifecycle_plan_setup_type",
        ),
        CheckConstraint(
            _nullable_in_constraint("planned_holding_period", POSITION_LIFECYCLE_HOLDING_PERIODS),
            name="ck_position_lifecycle_plan_holding_period",
        ),
        CheckConstraint(
            _nullable_in_constraint("default_stop_rule", POSITION_LIFECYCLE_DEFAULT_STOP_RULES),
            name="ck_position_lifecycle_plan_default_stop_rule",
        ),
        CheckConstraint(
            _nullable_in_constraint("add_entry_condition", POSITION_LIFECYCLE_ADD_ENTRY_CONDITIONS),
            name="ck_position_lifecycle_plan_add_entry_condition",
        ),
        CheckConstraint(
            "source IN ('synthetic_from_portfolio_row', 'user_backfilled', 'user_recorded_at_event_time', 'manual_record_correction', 'not_recorded')",
            name="ck_position_lifecycle_plan_source",
        ),
        Index("idx_position_lifecycle_plan_user_id", "user_id"),
        Index("idx_position_lifecycle_plan_position_group_id", "position_group_id"),
        Index("idx_position_lifecycle_plan_symbol", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    position_group_id: Mapped[str] = mapped_column(String(36), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    source_portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("user_portfolio.id", ondelete="SET NULL"), nullable=True)
    thesis: Mapped[str | None] = mapped_column(Text, nullable=True)
    setup_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    planned_holding_period: Mapped[str | None] = mapped_column(String(20), nullable=True)
    default_stop_rule: Mapped[str | None] = mapped_column(String(30), nullable=True)
    add_entry_condition: Mapped[str | None] = mapped_column(String(40), nullable=True)
    planned_invalidation: Mapped[str | None] = mapped_column(Text, nullable=True)
    planned_stop_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    planned_target_or_scale_out_rule: Mapped[str | None] = mapped_column(Text, nullable=True)
    planned_risk_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    planned_risk_pct: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    position_sizing_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    created_after_entry: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class TradeReview(Base):
    __tablename__ = "trade_review"
    __table_args__ = (
        UniqueConstraint("portfolio_id", name="uq_trade_review_portfolio_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("user_portfolio.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    position_group_id: Mapped[str] = mapped_column(String(36), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    review_version: Mapped[str] = mapped_column(String(30), nullable=False, default="trade-review-v3")
    review_result: Mapped[dict] = mapped_column(JSONB, nullable=False)
    evidence_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    llm_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PositionLifecycleReview(Base):
    __tablename__ = "position_lifecycle_review"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "position_group_id",
            "review_version",
            name="uq_position_lifecycle_review_user_group_version",
        ),
        Index("idx_position_lifecycle_review_user_id", "user_id"),
        Index("idx_position_lifecycle_review_position_group_id", "position_group_id"),
        Index("idx_position_lifecycle_review_symbol", "symbol"),
        Index("idx_position_lifecycle_review_user_group", "user_id", "position_group_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    position_group_id: Mapped[str] = mapped_column(String(36), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    review_version: Mapped[str] = mapped_column(String(40), nullable=False, default="position-lifecycle-review-v5")
    review_result: Mapped[dict] = mapped_column(JSONB, nullable=False)
    evidence_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    llm_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class DailyAnalysisLog(Base):
    __tablename__ = "daily_analysis_log"
    __table_args__ = (
        UniqueConstraint("user_id", "symbol", "record_date", name="uq_log_user_symbol_date"),
        Index("idx_log_indicators_gin", "indicators", postgresql_using="gin"),
    )

    id:                 Mapped[int]          = mapped_column(Integer, primary_key=True)
    user_id:            Mapped[int | None]   = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    symbol:             Mapped[str]          = mapped_column(String(20), nullable=False)
    record_date:        Mapped[date]         = mapped_column(Date, nullable=False)
    signal_confidence:  Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    strategy_version:   Mapped[str | None]   = mapped_column(String(20), nullable=True)
    action_tag:         Mapped[str | None]   = mapped_column(String(20), nullable=True)
    recommended_action: Mapped[str | None]   = mapped_column(Text, nullable=True)
    indicators:         Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    final_verdict:      Mapped[str | None]   = mapped_column(Text, nullable=True)
    prev_action_tag:    Mapped[str | None]   = mapped_column(String(20), nullable=True)
    prev_confidence:    Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    analysis_is_final:  Mapped[bool]         = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at:         Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class StockRawData(Base):
    __tablename__ = "stock_raw_data"
    __table_args__ = (
        UniqueConstraint("symbol", "record_date", name="uq_raw_symbol_date"),
        Index("idx_raw_technical_gin", "technical", postgresql_using="gin"),
        Index("idx_raw_institutional_gin", "institutional", postgresql_using="gin"),
    )

    id:                 Mapped[int]          = mapped_column(Integer, primary_key=True)
    symbol:             Mapped[str]          = mapped_column(String(20), nullable=False)
    record_date:        Mapped[date]         = mapped_column(Date, nullable=False)
    technical:          Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    institutional:      Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    fundamental:        Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    raw_data_is_final:  Mapped[bool]         = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    fetched_at:         Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class TaiwanDailyBar(Base):
    __tablename__ = "taiwan_daily_bars"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "trade_date",
            "dataset",
            "adjustment_mode",
            name="uq_taiwan_daily_bar_symbol_date_dataset_mode",
        ),
        CheckConstraint("market IN ('TW', 'TWO')", name="ck_taiwan_daily_bar_market"),
        CheckConstraint(
            "adjustment_mode IN ('unadjusted')",
            name="ck_taiwan_daily_bar_adjustment_mode",
        ),
        Index("idx_taiwan_daily_bars_symbol_date", "symbol", "trade_date"),
        Index("idx_taiwan_daily_bars_date_market", "trade_date", "market"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    open: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dataset: Mapped[str] = mapped_column(String(50), nullable=False)
    adjustment_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="unadjusted",
        server_default="unadjusted",
    )
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_dataset: Mapped[str] = mapped_column(String(60), nullable=False)
    is_final: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TaiwanInstitutionalReportSnapshot(Base):
    __tablename__ = "taiwan_institutional_report_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "market",
            "trade_date",
            "dataset",
            name="uq_taiwan_institutional_snapshot_market_date_dataset",
        ),
        CheckConstraint(
            "market IN ('TW', 'TWO')",
            name="ck_taiwan_institutional_snapshot_market",
        ),
        CheckConstraint(
            "status IN ('completed', 'failed')",
            name="ck_taiwan_institutional_snapshot_status",
        ),
        CheckConstraint(
            "row_count >= 0",
            name="ck_taiwan_institutional_snapshot_row_count",
        ),
        CheckConstraint(
            "status != 'completed' OR payload_hash IS NOT NULL",
            name="ck_taiwan_institutional_snapshot_completed_hash",
        ),
        CheckConstraint(
            "status != 'failed' OR row_count = 0",
            name="ck_taiwan_institutional_snapshot_failed_rows",
        ),
        Index(
            "idx_taiwan_institutional_snapshots_date_market",
            "trade_date",
            "market",
        ),
        Index("idx_taiwan_institutional_snapshots_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    dataset: Mapped[str] = mapped_column(String(60), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_dataset: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class TaiwanInstitutionalFlow(Base):
    __tablename__ = "taiwan_institutional_flows"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "trade_date",
            "dataset",
            name="uq_taiwan_institutional_flow_symbol_date_dataset",
        ),
        CheckConstraint(
            "market IN ('TW', 'TWO')",
            name="ck_taiwan_institutional_flow_market",
        ),
        CheckConstraint(
            "row_origin IN ('reported', 'complete_report_zero_fill')",
            name="ck_taiwan_institutional_flow_row_origin",
        ),
        Index(
            "idx_taiwan_institutional_flows_symbol_date",
            "symbol",
            "trade_date",
        ),
        Index(
            "idx_taiwan_institutional_flows_date_market",
            "trade_date",
            "market",
        ),
        Index("idx_taiwan_institutional_flows_snapshot_id", "snapshot_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("taiwan_institutional_report_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    dataset: Mapped[str] = mapped_column(String(60), nullable=False)
    foreign_net_shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    investment_trust_net_shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    dealer_net_shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_net_shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    row_origin: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="reported",
        server_default="reported",
    )


class CompanyFundamentalPeriod(Base):
    __tablename__ = "company_fundamental_periods"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "fiscal_year",
            "fiscal_quarter",
            "statement_scope",
            "payload_hash",
            name="uq_company_fundamental_period_revision",
        ),
        CheckConstraint(
            "fiscal_quarter BETWEEN 1 AND 4",
            name="ck_company_fundamental_period_quarter",
        ),
        CheckConstraint(
            "availability_quality IN ('observed', 'historical_unknown')",
            name="ck_company_fundamental_period_availability_quality",
        ),
        Index(
            "idx_company_fundamental_period_symbol_period",
            "symbol",
            "fiscal_year",
            "fiscal_quarter",
        ),
        Index("idx_company_fundamental_period_first_observed", "first_observed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    fiscal_quarter: Mapped[int] = mapped_column(Integer, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    statement_scope: Mapped[str] = mapped_column(
        String(20), nullable=False, default="consolidated", server_default="consolidated"
    )
    industry_schema: Mapped[str] = mapped_column(String(20), nullable=False)
    cumulative_eps: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    quarter_eps: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    source_report_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    first_observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    availability_quality: Mapped[str] = mapped_column(String(30), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_dataset: Mapped[str] = mapped_column(String(80), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)


class FundamentalBackfillJob(Base):
    __tablename__ = "fundamental_backfill_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed')",
            name="ck_fundamental_backfill_job_status",
        ),
        Index("idx_fundamental_backfill_job_created_at", "created_at"),
        CheckConstraint(
            "(purpose = 'maintenance' AND radar_stage IS NULL) OR "
            "(purpose = 'radar_ttm_eps' AND raw_pool_date IS NOT NULL "
            "AND radar_stage IS NOT NULL AND radar_stage IN ('prepared', 'raw_pool'))",
            name="ck_fundamental_backfill_job_purpose",
        ),
        Index("uq_fundamental_running_radar_job", "raw_pool_date", "radar_stage", unique=True,
            postgresql_where=text("status = 'running' AND purpose = 'radar_ttm_eps'"),
            sqlite_where=text("status = 'running' AND purpose = 'radar_ttm_eps'")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    raw_pool_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    purpose: Mapped[str] = mapped_column(String(20), nullable=False, default="maintenance", server_default="maintenance")
    radar_stage: Mapped[str | None] = mapped_column(String(8), nullable=True)
    symbols: Mapped[list] = mapped_column(JSONB, nullable=False)
    next_after_symbol: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running", server_default="running"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CompanyDividendEvent(Base):
    __tablename__ = "company_dividend_events"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "source_provider",
            "source_dataset",
            "event_key",
            "payload_hash",
            name="uq_company_dividend_event_revision",
        ),
        Index("idx_company_dividend_event_symbol_year", "symbol", "dividend_year"),
        Index("idx_company_dividend_event_first_observed", "first_observed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    dividend_year: Mapped[int] = mapped_column(Integer, nullable=False)
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    sequence: Mapped[str | None] = mapped_column(String(30), nullable=True)
    decision_status: Mapped[str | None] = mapped_column(String(60), nullable=True)
    board_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    shareholder_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    ex_dividend_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    earnings_cash_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    legal_reserve_cash_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    capital_reserve_cash_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    total_cash_per_share: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_dataset: Mapped[str] = mapped_column(String(80), nullable=False)
    event_key: Mapped[str] = mapped_column(String(160), nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)


class StockAnalysisCache(Base):
    __tablename__ = "stock_analysis_cache"
    __table_args__ = (
        UniqueConstraint("symbol", "record_date", "analysis_type", name="uq_cache_symbol_date_type"),
        Index("idx_cache_indicators_gin", "indicators", postgresql_using="gin"),
    )

    id:                 Mapped[int]          = mapped_column(Integer, primary_key=True)
    symbol:             Mapped[str]          = mapped_column(String(20), nullable=False)
    record_date:        Mapped[date]         = mapped_column(Date, nullable=False)
    analysis_type:      Mapped[str]          = mapped_column(String(20), nullable=False, default="general")
    signal_confidence:  Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    strategy_version:   Mapped[str | None]   = mapped_column(String(20), nullable=True)
    action_tag:         Mapped[str | None]   = mapped_column(String(20), nullable=True)
    recommended_action: Mapped[str | None]   = mapped_column(Text, nullable=True)
    indicators:         Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    final_verdict:      Mapped[str | None]   = mapped_column(Text, nullable=True)
    prev_action_tag:    Mapped[str | None]   = mapped_column(String(20), nullable=True)
    prev_confidence:    Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    analysis_is_final:  Mapped[bool]         = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at:         Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    full_result:        Mapped[dict | None]  = mapped_column(JSONB, nullable=True)
    updated_at:         Mapped[datetime]     = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class AnalysisCalibrationSample(Base):
    __tablename__ = "analysis_calibration_samples"
    __table_args__ = (
        UniqueConstraint(
            "analysis_type",
            "market",
            "symbol",
            "record_date",
            "strategy_version",
            "confidence_config_version",
            name="uq_analysis_calibration_sample_identity",
        ),
        Index("idx_analysis_calibration_samples_record_date", "record_date"),
        Index("idx_analysis_calibration_samples_market", "market"),
        Index("idx_analysis_calibration_samples_symbol", "symbol"),
        Index("idx_analysis_calibration_samples_strategy_version", "strategy_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    record_date: Mapped[date] = mapped_column(Date, nullable=False)
    analysis_type: Mapped[str] = mapped_column(String(20), nullable=False, default="general", server_default="general")
    market: Mapped[str] = mapped_column(String(20), nullable=False, default="TW", server_default="TW")
    benchmark_symbol: Mapped[str] = mapped_column(String(40), nullable=False, default="TAIEX", server_default="TAIEX")
    strategy_version: Mapped[str] = mapped_column(String(20), nullable=False)
    confidence_config_version: Mapped[str] = mapped_column(String(60), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    replay_input: Mapped[dict] = mapped_column(JSONB, nullable=False)
    output_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    signal_confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    strategy_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    conviction_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    action_tag: Mapped[str | None] = mapped_column(String(20), nullable=True)
    analysis_is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    forward_validation_results: Mapped[list["AnalysisForwardValidationResult"]] = relationship(
        back_populates="sample",
        cascade="all, delete-orphan",
    )


class AnalysisForwardValidationResult(Base):
    __tablename__ = "analysis_forward_validation_results"
    __table_args__ = (
        UniqueConstraint(
            "sample_id",
            "window_days",
            "validation_version",
            name="uq_analysis_forward_validation_sample_window_version",
        ),
        Index("idx_analysis_forward_validation_sample_id", "sample_id"),
        Index("idx_analysis_forward_validation_window_days", "window_days"),
        Index("idx_analysis_forward_validation_status", "status"),
        Index("idx_analysis_forward_validation_version", "validation_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sample_id: Mapped[int] = mapped_column(ForeignKey("analysis_calibration_samples.id"), nullable=False)
    window_days: Mapped[int] = mapped_column(Integer, nullable=False)
    validation_version: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    signal_date: Mapped[date] = mapped_column(Date, nullable=False)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    benchmark_symbol: Mapped[str | None] = mapped_column(String(40), nullable=True)
    outcome: Mapped[dict] = mapped_column(JSONB, nullable=False)
    skip_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    sample: Mapped["AnalysisCalibrationSample"] = relationship(back_populates="forward_validation_results")


class Phase1AvwapSnapshot(Base):
    __tablename__ = "phase1_avwap_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "data_date",
            "dataset",
            "adjustment_mode",
            name="uq_phase1_avwap_symbol_date_dataset_mode",
        ),
        CheckConstraint(
            "freshness IN ('fresh', 'stale', 'missing', 'unknown')",
            name="ck_phase1_avwap_snapshot_freshness",
        ),
        Index("idx_phase1_avwap_snapshots_symbol", "symbol"),
        Index("idx_phase1_avwap_snapshots_data_date", "data_date"),
        Index("idx_phase1_avwap_snapshots_freshness", "freshness"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    data_date: Mapped[date] = mapped_column(Date, nullable=False)
    dataset: Mapped[str] = mapped_column(String(50), nullable=False, default="phase1_daily_ohlcv_amount", server_default="phase1_daily_ohlcv_amount")
    adjustment_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="unadjusted", server_default="unadjusted")
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False, default="twse", server_default="twse")
    source_granularity: Mapped[str] = mapped_column(String(20), nullable=False, default="daily", server_default="daily")
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    freshness: Mapped[str] = mapped_column(String(20), nullable=False, default="fresh", server_default="fresh")
    missing_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class ActiveEtfFund(Base):
    __tablename__ = "active_etf_funds"
    __table_args__ = (
        CheckConstraint("market IN ('TW', 'TWO')", name="ck_active_etf_funds_market"),
        Index("idx_active_etf_funds_enabled", "enabled"),
    )

    fund_code: Mapped[str] = mapped_column(String(10), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    issuer: Mapped[str | None] = mapped_column(String(100), nullable=True)
    market: Mapped[str] = mapped_column(String(20), nullable=False, default="TW", server_default="TW")
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    snapshots: Mapped[list["ActiveEtfHoldingSnapshot"]] = relationship(
        back_populates="fund",
        passive_deletes=True,
    )
    source_observations: Mapped[list["ActiveEtfSourceObservation"]] = relationship(
        back_populates="fund",
        passive_deletes=True,
    )


class ActiveEtfHoldingSnapshot(Base):
    __tablename__ = "active_etf_holding_snapshots"
    __table_args__ = (
        UniqueConstraint("fund_code", "data_date", name="uq_active_etf_snapshot_fund_date"),
        CheckConstraint("holding_count >= 0", name="ck_active_etf_snapshot_holding_count"),
        CheckConstraint(
            "skipped_instrument_count >= 0",
            name="ck_active_etf_snapshot_skipped_instrument_count",
        ),
        CheckConstraint(
            "verification_status IN ('verified', 'single_source', 'conflict')",
            name="ck_active_etf_snapshot_verification_status",
        ),
        CheckConstraint(
            "source_count >= 1",
            name="ck_active_etf_snapshot_source_count",
        ),
        Index("idx_active_etf_snapshots_data_date", "data_date"),
        Index("idx_active_etf_snapshots_fund_date", "fund_code", "data_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fund_code: Mapped[str] = mapped_column(
        ForeignKey("active_etf_funds.fund_code", ondelete="RESTRICT"),
        nullable=False,
    )
    data_date: Mapped[date] = mapped_column(Date, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    parser_version: Mapped[str] = mapped_column(String(40), nullable=False)
    holding_count: Mapped[int] = mapped_column(Integer, nullable=False)
    skipped_instrument_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    source_metadata: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    verification_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="single_source", server_default="single_source"
    )
    source_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    verification_details: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    fund: Mapped["ActiveEtfFund"] = relationship(back_populates="snapshots")
    holdings: Mapped[list["ActiveEtfHolding"]] = relationship(
        back_populates="snapshot",
        cascade="all, delete-orphan",
        order_by="ActiveEtfHolding.position_order",
    )


class ActiveEtfHolding(Base):
    __tablename__ = "active_etf_holdings"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "symbol", name="uq_active_etf_holding_snapshot_symbol"),
        CheckConstraint("shares >= 0", name="ck_active_etf_holding_shares_nonnegative"),
        CheckConstraint(
            "weight_pct >= 0 AND weight_pct <= 100",
            name="ck_active_etf_holding_weight_pct",
        ),
        CheckConstraint("position_order >= 0", name="ck_active_etf_holding_position_order"),
        Index("idx_active_etf_holdings_symbol", "symbol"),
        Index("idx_active_etf_holdings_snapshot_id", "snapshot_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("active_etf_holding_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    weight_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    position_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    snapshot: Mapped["ActiveEtfHoldingSnapshot"] = relationship(back_populates="holdings")


class ActiveEtfSourceObservation(Base):
    __tablename__ = "active_etf_source_observations"
    __table_args__ = (
        UniqueConstraint(
            "fund_code",
            "data_date",
            "source_provider",
            name="uq_active_etf_observation_fund_date_provider",
        ),
        CheckConstraint(
            "raw_size_bytes >= 0 AND raw_size_bytes <= 5000000",
            name="ck_active_etf_observation_raw_size",
        ),
        CheckConstraint("holding_count >= 0", name="ck_active_etf_observation_holding_count"),
        CheckConstraint(
            "skipped_instrument_count >= 0",
            name="ck_active_etf_observation_skipped_count",
        ),
        Index("idx_active_etf_observations_data_date", "data_date"),
        Index("idx_active_etf_observations_fund_date", "fund_code", "data_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fund_code: Mapped[str] = mapped_column(
        ForeignKey("active_etf_funds.fund_code", ondelete="RESTRICT"),
        nullable=False,
    )
    data_date: Mapped[date] = mapped_column(Date, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    parser_version: Mapped[str] = mapped_column(String(60), nullable=False)
    raw_payload_gzip: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    raw_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    holding_count: Mapped[int] = mapped_column(Integer, nullable=False)
    skipped_instrument_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    fund: Mapped["ActiveEtfFund"] = relationship(back_populates="source_observations")
    holdings: Mapped[list["ActiveEtfSourceHolding"]] = relationship(
        back_populates="observation",
        cascade="all, delete-orphan",
        order_by="ActiveEtfSourceHolding.position_order",
    )


class ActiveEtfSourceHolding(Base):
    __tablename__ = "active_etf_source_holdings"
    __table_args__ = (
        UniqueConstraint(
            "observation_id",
            "symbol",
            name="uq_active_etf_source_holding_observation_symbol",
        ),
        CheckConstraint("shares >= 0", name="ck_active_etf_source_holding_shares"),
        CheckConstraint(
            "weight_pct >= 0 AND weight_pct <= 100",
            name="ck_active_etf_source_holding_weight_pct",
        ),
        CheckConstraint(
            "position_order >= 0",
            name="ck_active_etf_source_holding_position_order",
        ),
        Index("idx_active_etf_source_holdings_observation", "observation_id"),
        Index("idx_active_etf_source_holdings_symbol", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    observation_id: Mapped[int] = mapped_column(
        ForeignKey("active_etf_source_observations.id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    shares: Mapped[int] = mapped_column(BigInteger, nullable=False)
    weight_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    position_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    observation: Mapped["ActiveEtfSourceObservation"] = relationship(
        back_populates="holdings"
    )


class BacktestRun(Base):
    __tablename__ = "backtest_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    hold_days: Mapped[int] = mapped_column(Integer, nullable=False)
    days_lookback: Mapped[int] = mapped_column(Integer, nullable=False)
    strategy_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    total_samples: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    win_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    loss_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    draw_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skip_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    win_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    results: Mapped[list["BacktestResult"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class BacktestResult(Base):
    __tablename__ = "backtest_result"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("backtest_run.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    signal_date: Mapped[date] = mapped_column(Date, nullable=False)
    p0_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    pN_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    pct_change: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)  # win/loss/draw/skip
    skip_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    signal_confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    conviction_level: Mapped[str | None] = mapped_column(String(10), nullable=True)
    strategy_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    action_tag: Mapped[str | None] = mapped_column(String(20), nullable=True)
    log_id: Mapped[int | None] = mapped_column(
        ForeignKey("daily_analysis_log.id"), nullable=True
    )

    run: Mapped["BacktestRun"] = relationship(back_populates="results")


class DailyRadarRun(Base):
    __tablename__ = "daily_radar_runs"
    __table_args__ = (
        Index("idx_daily_radar_runs_run_date", "run_date"),
    )

    id:               Mapped[int]         = mapped_column(Integer, primary_key=True)
    run_date:         Mapped[date]        = mapped_column(Date, nullable=False)
    market:           Mapped[str]         = mapped_column(String(20), nullable=False)
    status:           Mapped[str]         = mapped_column(String(20), nullable=False)
    started_at:       Mapped[datetime]    = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at:      Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    universe_count:   Mapped[int]         = mapped_column(Integer, nullable=False, default=0)
    prefilter_count:  Mapped[int]         = mapped_column(Integer, nullable=False, default=0)
    candidate_count:  Mapped[int]         = mapped_column(Integer, nullable=False, default=0)
    errors:           Mapped[list | None] = mapped_column(JSONB, nullable=True)
    created_at:       Mapped[datetime]    = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    candidates: Mapped[list["DailyRadarCandidate"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class DailyRadarPreparedRun(Base):
    __tablename__ = "daily_radar_prepared_runs"
    __table_args__ = (
        UniqueConstraint("run_date", "market", name="uq_daily_radar_prepared_run_date_market"),
        Index("idx_daily_radar_prepared_runs_run_date", "run_date"),
        Index("idx_daily_radar_prepared_runs_market", "market"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    market: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="prepared", server_default="prepared")
    selected_symbols: Mapped[list] = mapped_column(JSONB, nullable=False)
    universe: Mapped[list] = mapped_column(JSONB, nullable=False)
    symbol_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    market_context: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    step_statuses: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    errors: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class DailyRadarCandidate(Base):
    __tablename__ = "daily_radar_candidates"
    # PostgreSQL owns this projection via a trigger, including bulk SQL writes.
    # SQLite uses the semantic projection directly in planning_inventory.
    validation_input_hash: Mapped[str] = mapped_column(String(32), nullable=False, server_default='unrecorded')
    validation_projection: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    __table_args__ = (
        UniqueConstraint("run_id", "symbol", name="uq_daily_radar_candidates_run_symbol"),
        Index("idx_daily_radar_candidates_symbol", "symbol"),
        Index("idx_daily_radar_candidates_primary_bucket", "primary_bucket"),
        Index("idx_daily_radar_candidates_observation_score", "observation_score"),
        Index("idx_daily_radar_candidates_selection_status", "selection_status"),
        CheckConstraint(
            "selection_status IN ('selected', 'shadow')",
            name="ck_daily_radar_candidate_selection_status",
        ),
        CheckConstraint(
            "(selection_status = 'selected' AND shadow_cohort IS NULL) OR "
            "(selection_status = 'shadow' AND shadow_cohort IN ('comparable', 'eligibility_audit'))",
            name="ck_daily_radar_candidate_shadow_cohort",
        ),
    )

    id:                Mapped[int]         = mapped_column(Integer, primary_key=True)
    run_id:            Mapped[int]         = mapped_column(ForeignKey("daily_radar_runs.id"), nullable=False)
    symbol:            Mapped[str]         = mapped_column(String(20), nullable=False)
    name:              Mapped[str]         = mapped_column(String(100), nullable=False)
    primary_bucket:    Mapped[str]         = mapped_column(String(40), nullable=False)
    secondary_buckets: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    observation_score: Mapped[int]         = mapped_column(Integer, nullable=False)
    bucket_scores:     Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    risk_labels:       Mapped[list | None] = mapped_column(JSONB, nullable=True)
    matched_rules:     Mapped[list | None] = mapped_column(JSONB, nullable=True)
    explanation:       Mapped[str]         = mapped_column(Text, nullable=False)
    repeat_status:     Mapped[str]         = mapped_column(String(20), nullable=False)
    score_breakdown:   Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    input_snapshot:    Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    data_dates:        Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    selection_status:  Mapped[str]         = mapped_column(String(20), nullable=False, default="selected", server_default="selected")
    prefilter_status:  Mapped[str]         = mapped_column(String(20), nullable=False, default="accepted", server_default="accepted")
    prefilter_reasons: Mapped[list | None]  = mapped_column(JSONB, nullable=True)
    shadow_cohort:     Mapped[str | None]   = mapped_column(String(30), nullable=True)
    created_at:        Mapped[datetime]    = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    run: Mapped["DailyRadarRun"] = relationship(back_populates="candidates")
    forward_validation_results: Mapped[list["DailyRadarForwardValidationResult"]] = relationship(
        back_populates="candidate", cascade="all, delete-orphan"
    )


daily_radar_validation_read_snapshots = Table(
    "daily_radar_validation_read_snapshots", Base.metadata,
    Column("snapshot_key", Text),
    Column("market", Text),
    Column("as_of_date", Text),
    Column("lookback_days", Integer),
    Column("schema_version", Text),
    Column("source_watermark", Text),
    Column("payload", JSONB().with_variant(JSON(), "sqlite")),
    Column("updated_at", DateTime(timezone=True)),
)


class DailyRadarForwardValidationResult(Base):
    __tablename__ = "daily_radar_forward_validation_results"
    __table_args__ = (
        UniqueConstraint(
            "candidate_id",
            "window_days",
            "validation_version",
            name="uq_daily_radar_forward_validation_candidate_window_version",
        ),
        Index("idx_daily_radar_forward_validation_candidate_id", "candidate_id"),
        Index("idx_daily_radar_forward_validation_window_days", "window_days"),
        Index("idx_daily_radar_forward_validation_status", "status"),
        Index("idx_daily_radar_forward_validation_version", "validation_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("daily_radar_candidates.id"), nullable=False)
    window_days: Mapped[int] = mapped_column(Integer, nullable=False)
    validation_version: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    signal_date: Mapped[date] = mapped_column(Date, nullable=False)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    benchmark_symbol: Mapped[str | None] = mapped_column(String(40), nullable=True)
    evaluation_as_of_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    outcome: Mapped[dict] = mapped_column(JSONB, nullable=False)
    skip_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    candidate: Mapped["DailyRadarCandidate"] = relationship(back_populates="forward_validation_results")


class SharedBackgroundContext(Base):
    __tablename__ = "shared_background_contexts"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "context_type",
            "replay_key",
            name="uq_shared_background_context_symbol_type_replay",
        ),
        CheckConstraint(
            "freshness IN ('fresh', 'stale', 'missing', 'unknown')",
            name="ck_shared_background_context_freshness",
        ),
        Index("idx_shared_background_context_symbol", "symbol"),
        Index("idx_shared_background_context_context_type", "context_type"),
        Index("idx_shared_background_context_as_of_date", "as_of_date"),
        Index("idx_shared_background_context_freshness", "freshness"),
        Index("idx_shared_background_context_replay_key", "replay_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    context_type: Mapped[str] = mapped_column(String(50), nullable=False)
    applicable_consumers: Mapped[list] = mapped_column(JSONB, nullable=False)
    source: Mapped[dict] = mapped_column(JSONB, nullable=False)
    as_of_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    freshness: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    missing_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    replay_key: Mapped[str] = mapped_column(String(240), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class RadarSourceSnapshot(Base):
    __tablename__ = "radar_source_snapshots"
    __table_args__ = (
        Index("idx_radar_source_request_captured", "request_hash", "captured_at", "id"),
        Index("idx_radar_source_sdk_interval", "sdk_operation", "sdk_symbol", "sdk_start_date", "sdk_end_date", "captured_at"),
        CheckConstraint("expires_at > captured_at", name="ck_radar_source_expiry"),
        CheckConstraint("length(request_hash) = 64 AND length(payload_hash) = 64", name="ck_radar_source_hashes"),
    )
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict | list] = mapped_column(JSONB, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sdk_operation: Mapped[str | None] = mapped_column(String(60), nullable=True)
    sdk_symbol: Mapped[str | None] = mapped_column(String(40), nullable=True)
    sdk_start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    sdk_end_date: Mapped[date | None] = mapped_column(Date, nullable=True)


class RadarInputManifest(Base):
    __tablename__ = "radar_input_manifests"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_radar_input_fingerprint"),
        Index("idx_radar_input_date_market", "run_date", "market"),
        CheckConstraint("length(fingerprint) = 64", name="ck_radar_input_hash"),
    )
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    market: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RadarRunInput(Base):
    __tablename__ = "radar_run_inputs"
    __table_args__ = (Index("idx_radar_run_input_manifest", "manifest_id"),
                     CheckConstraint("output_count >= 0", name="ck_radar_run_input_output_count"))
    run_id: Mapped[int] = mapped_column(ForeignKey("daily_radar_runs.id", ondelete="RESTRICT"), primary_key=True)
    manifest_id: Mapped[int] = mapped_column(ForeignKey("radar_input_manifests.id", ondelete="RESTRICT"), nullable=False)
    output_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RadarGapReport(Base):
    __tablename__ = 'radar_gap_reports'
    __table_args__ = (Index('idx_radar_gap_report_pending', 'state', 'updated_at'),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    baseline: Mapped[dict] = mapped_column(JSONB, nullable=False)
    applicable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    calendar_revision: Mapped[str | None] = mapped_column(String(64))
    last_change: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RadarGapReportPage(Base):
    __tablename__ = 'radar_gap_report_pages'
    report_id: Mapped[str] = mapped_column(ForeignKey('radar_gap_reports.id', ondelete='CASCADE'), primary_key=True)
    signal_date: Mapped[date] = mapped_column(Date, primary_key=True)
    page_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    revision: Mapped[dict] = mapped_column(JSONB, nullable=False)
    summary: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class RadarJob(Base):
    __tablename__ = "radar_jobs"
    __table_args__ = (UniqueConstraint("job_key", name="uq_radar_job_key"),
                     Index("idx_radar_job_due", "next_attempt_at", "id"))
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True)
    job_key: Mapped[str] = mapped_column(String(64), nullable=False)
    market: Mapped[str] = mapped_column(String(20), nullable=False)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    lanes: Mapped[list] = mapped_column(JSONB, nullable=False)
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_advanced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RadarWorkItem(Base):
    __tablename__ = "radar_work_items"
    __table_args__ = (
        UniqueConstraint("work_key", name="uq_radar_work_key"),
        Index("idx_radar_work_due", "state", "retry_at", "priority", "id"),
        CheckConstraint("state IN ('pending','waiting_dependency','waiting_provider','running','ready','terminal',"
                        "'needs_review','failed_internal','superseded')", name="ck_radar_work_state"),
        CheckConstraint("(state = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
                        "(state <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)", name="ck_radar_work_lease"),
        CheckConstraint("attempt_count >= 0 AND length(work_key) = 64 AND length(input_revision) = 64", name="ck_radar_work_identity"),
    )
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True)
    work_key: Mapped[str] = mapped_column(String(64), nullable=False)
    identity: Mapped[dict] = mapped_column(JSONB, nullable=False)
    stage: Mapped[str] = mapped_column(String(60), nullable=False)
    lane: Mapped[str] = mapped_column(String(32), nullable=False)
    run_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False)
    input_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    dependencies: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RadarJobWork(Base):
    __tablename__ = "radar_job_work"
    __table_args__ = (Index("idx_radar_job_work_work", "work_id"),)
    job_id: Mapped[int] = mapped_column(ForeignKey("radar_jobs.id", ondelete="RESTRICT"), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("radar_work_items.id", ondelete="RESTRICT"), primary_key=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class RadarWorkAttempt(Base):
    __tablename__ = "radar_work_attempts"
    __table_args__ = (UniqueConstraint("lease_token", name="uq_radar_attempt_token"),
                     Index("idx_radar_attempt_work", "work_id", "id"))
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("radar_work_items.id", ondelete="RESTRICT"), nullable=False)
    lease_token: Mapped[str] = mapped_column(String(64), nullable=False)
    input_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


from ai_stock_sentinel.operations.radar_validation_projection import install_projection

event.listen(DailyRadarCandidate.__table__, 'after_create', install_projection)
