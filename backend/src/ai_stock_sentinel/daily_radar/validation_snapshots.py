"""Watermarked, read-only public reports and their maintenance writer."""
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Any

from sqlalchemy import BigInteger, Text, case, cast, func, inspect, literal_column, select, true
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET
from ai_stock_sentinel.daily_radar.observation_validation import canonical_radar_run_ids
from ai_stock_sentinel.daily_radar.repository import public_run_predicate
from ai_stock_sentinel.daily_radar.research_validation import RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.schemas import DailyRadarValidationResponse
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.daily_radar.validation_read import read_observation_validation
from ai_stock_sentinel.daily_radar.work_queue import durable_enabled
from ai_stock_sentinel.db.models import (
    DailyRadarCandidate as Candidate, DailyRadarForwardValidationResult as Result,
    DailyRadarPreparedRun as Prepared, DailyRadarRun as Run, RadarWorkItem as Work, TaiwanDailyBar as Bar,
    daily_radar_validation_read_snapshots as snapshots,
)

VALIDATION_READ_SNAPSHOT_SCHEMA_VERSION = "daily-radar-validation-read-v5"
DEFAULT_WARM_LOOKBACK_DAYS = (90, 180, 365, 1095)
_cache: OrderedDict[tuple, DailyRadarValidationResponse] = OrderedDict()
_cache_lock = Lock()


def clear_validation_read_cache():
    with _cache_lock:
        _cache.clear()


def compute_validation_source_watermark(session: Session, *, market: str, as_of_date: date, lookback_days: int) -> str:
    inspector = inspect(session.connection())
    pg = session.get_bind().dialect.name == "postgresql"

    def aggregate(model, *features):
        # Candidate ranking and calendar payloads can change in place. Include row
        # versions on PostgreSQL even when the most recent timestamp is unchanged.
        if pg:
            xmin = literal_column(f"{model.__tablename__}.xmin")
            features += (func.sum(cast(cast(xmin, Text), BigInteger)),)
        return select(func.count(), func.max(model.id), *features).select_from(model)

    published = (Run.market == market, Run.run_date <= as_of_date, public_run_predicate())
    start = as_of_date - timedelta(days=lookback_days - 1)
    window_run_ids = select(Run.id).where(*published, Run.run_date >= start)
    window_candidate_ids = select(Candidate.id).where(Candidate.run_id.in_(window_run_ids))
    parts = [
        aggregate(Run, func.max(Run.run_date), func.max(Run.created_at)).where(*published),
        # Earlier selected candidates can change the first observation for a symbol.
        aggregate(Candidate).where(
            Candidate.run_id.in_(canonical_radar_run_ids(market=market, end_date=as_of_date)),
            Candidate.selection_status == "selected"),
        aggregate(
            Candidate, func.max(Candidate.created_at),
            func.sum(case((Candidate.selection_status == "selected", 1), else_=0)),
            func.sum(case((Candidate.shadow_cohort == "comparable", 1), else_=0)),
            func.sum(Candidate.observation_score),
            func.coalesce(func.sum(cast(Candidate.id, BigInteger) * Candidate.observation_score), 0),
            func.max(Candidate.validation_input_hash), func.min(Candidate.validation_input_hash),
        ).where(Candidate.run_id.in_(canonical_radar_run_ids(market=market, start_date=start, end_date=as_of_date))),
        aggregate(Result, func.max(Result.updated_at), func.sum(case((Result.status == "validated", 1), else_=0)),
                  func.max(Result.evaluation_as_of_date), func.max(Result.target_date)).where(
            Result.signal_date.between(start, as_of_date),
            Result.validation_version.in_((FORWARD_VALIDATION_VERSION, RESEARCH_VALIDATION_VERSION)),
            Result.candidate_id.in_(window_candidate_ids)),
    ]
    if inspector.has_table(Bar.__tablename__):
        # A newly finalized or corrected local candle can change legacy stop coverage.
        symbols = select(Candidate.symbol).join(Result, Result.candidate_id == Candidate.id).where(
            Candidate.run_id.in_(window_run_ids), Result.validation_version == RESEARCH_VALIDATION_VERSION,
            Result.status == "validated", Result.target_date <= as_of_date)
        parts.append(aggregate(Bar, func.max(Bar.fetched_at), func.sum(Bar.open), func.sum(Bar.low),
                               func.sum(Bar.close)).where(
            Bar.symbol.in_(symbols), Bar.trade_date.between(start, as_of_date),
            Bar.dataset == DEFAULT_MARKET_BAR_DATASET, Bar.adjustment_mode == "unadjusted", Bar.is_final.is_(True)))
    if inspector.has_table(Prepared.__tablename__):
        # The live reader uses the TW calendar even for a different market filter.
        calendar = Prepared.step_statuses["validation-calendar"]
        json_type = func.jsonb_typeof if pg else func.json_type
        string_type = "string" if pg else "text"

        def calendar_date(key):
            field = calendar[key]
            return case((json_type(field) == string_type, field.as_string()))

        through = calendar_date("covered_through")
        sessions = calendar["sessions"]
        array_length = func.jsonb_array_length if pg else func.json_array_length
        parts.append(aggregate(
            Prepared, func.max(Prepared.updated_at), func.max(through),
            func.min(calendar_date("covered_from")), func.count(through),
            func.coalesce(func.sum(case((json_type(sessions) == "array", array_length(sessions)), else_=0)), 0),
        ).where(
            Prepared.market.in_({market, "TW"}), Prepared.run_date <= as_of_date))
    if durable_enabled() and inspector.has_table(Work.__tablename__):
        parts.append(aggregate(Work, func.max(Work.updated_at)).where(
            Work.stage == "calendar", Work.state == "ready", Work.run_date <= as_of_date))

    # Each subquery produces exactly one row. Read all features under the same
    # statement snapshot without multiplying candidate and result counts.
    summaries = [part.subquery() for part in parts]
    source = summaries[0]
    for summary in summaries[1:]:
        source = source.join(summary, true())
    with session.no_autoflush:
        row = session.execute(select(*summaries).select_from(source)).one()
    return fingerprint([market, as_of_date.isoformat(), lookback_days, VALIDATION_READ_SNAPSHOT_SCHEMA_VERSION,
                        [str(value) if value is not None else None for value in row]])


def _snapshot_key(market, as_of_date, lookback_days):
    return f"{market}:{as_of_date.isoformat()}:{lookback_days}:{VALIDATION_READ_SNAPSHOT_SCHEMA_VERSION}"


def read_cached_observation_validation(session: Session, *, market: str, as_of_date: date,
                                       lookback_days: int) -> DailyRadarValidationResponse:
    scope = dict(market=market, as_of_date=as_of_date, lookback_days=lookback_days)
    watermark = compute_validation_source_watermark(session, **scope)
    bind = session.get_bind()
    key = (bind.engine, market, as_of_date, lookback_days, VALIDATION_READ_SNAPSHOT_SCHEMA_VERSION, watermark)
    if bind.dialect.name == "postgresql":
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]

    payload = None
    if inspect(session.connection()).has_table(snapshots.name):
        payload = session.scalar(select(snapshots.c.payload).where(
            snapshots.c.snapshot_key == _snapshot_key(**scope), snapshots.c.source_watermark == watermark,
        ).order_by(snapshots.c.updated_at.desc()).limit(1))
    response = (DailyRadarValidationResponse.model_validate(payload) if payload is not None
                else read_observation_validation(session, **scope))
    if bind.dialect.name == "postgresql":
        with _cache_lock:
            _cache[key] = response
            _cache.move_to_end(key)
            if len(_cache) > 64:
                _cache.popitem(last=False)
    return response


def warm_validation_read_snapshots(session: Session, *, market: str = "TW", as_of_date: date,
                                   lookback_days_list: Sequence[int] = DEFAULT_WARM_LOOKBACK_DAYS) -> dict[str, Any]:
    # Serialize writers per market, including retention. The caller owns commit.
    if session.get_bind().dialect.name == "postgresql":
        session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"{snapshots.name}:{market}"))))
    warmed, reused = [], []
    for lookback_days in dict.fromkeys(lookback_days_list):
        scope = dict(market=market, as_of_date=as_of_date, lookback_days=lookback_days)
        key = _snapshot_key(**scope)
        watermark = compute_validation_source_watermark(session, **scope)
        match_key = snapshots.c.snapshot_key == key
        if session.scalar(select(snapshots.c.snapshot_key).where(
                match_key, snapshots.c.source_watermark == watermark).limit(1)) is not None:
            reused.append(lookback_days)
            continue
        response = read_observation_validation(session, **scope)
        session.execute(snapshots.delete().where(match_key))
        session.execute(snapshots.insert().values(
            snapshot_key=key, market=market, as_of_date=as_of_date.isoformat(), lookback_days=lookback_days,
            schema_version=VALIDATION_READ_SNAPSHOT_SCHEMA_VERSION, source_watermark=watermark,
            payload=response.model_dump(mode="json"), updated_at=datetime.now(timezone.utc),
        ))
        warmed.append(lookback_days)
    session.execute(snapshots.delete().where(
        snapshots.c.market == market, snapshots.c.as_of_date < (as_of_date - timedelta(days=7)).isoformat(),
    ))
    return dict(status="completed", market=market, as_of_date=as_of_date.isoformat(), warmed=warmed, reused=reused)
