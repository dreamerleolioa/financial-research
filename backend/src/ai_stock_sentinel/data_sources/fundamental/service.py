from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date
import re
from typing import Any
import uuid

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ai_stock_sentinel.clock import today_taipei
from ai_stock_sentinel.daily_radar.universe import is_daily_radar_supported_symbol
from ai_stock_sentinel.data_sources.finmind_client import FinMindClient
from ai_stock_sentinel.data_sources.fundamental.finmind_provider import FinMindFundamentalProvider
from ai_stock_sentinel.data_sources.fundamental.mops_provider import MopsHistoricalEpsProvider
from ai_stock_sentinel.data_sources.fundamental.normalizers import (
    normalize_finmind_dividend_rows,
    normalize_finmind_statement_rows,
    normalize_official_monthly_revenue_rows,
    normalize_official_statement_rows,
    normalize_tpex_ex_dividend_payload,
    normalize_twse_dividend_rows,
)
from ai_stock_sentinel.data_sources.fundamental.official_provider import (
    dividend_history_is_sufficient,
    fundamental_period_history_is_sufficient,
)
from ai_stock_sentinel.data_sources.fundamental.repository import (
    load_latest_dividend_events_for_symbols,
    load_latest_fundamental_periods_for_symbols,
    store_dividend_events,
    preview_fundamental_periods,
    store_fundamental_periods,
    store_monthly_revenue,
)
from ai_stock_sentinel.data_sources.official_http import official_request_get
from ai_stock_sentinel.db.models import (
    CompanyFundamentalPeriod,
    CompanyDividendEvent,
    DailyRadarPreparedRun,
    FundamentalBackfillJob,
)


OFFICIAL_STATEMENT_SCHEMAS = ("basi", "bd", "ci", "fh", "ins", "mim")
TWSE_STATEMENT_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_{schema}"
TPEX_STATEMENT_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_{schema}"
TWSE_MONTHLY_REVENUE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_MONTHLY_REVENUE_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TWSE_DIVIDEND_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap45_L"
TPEX_EX_DIVIDEND_URL = "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"

RequestGet = Callable[..., Any]


@dataclass(frozen=True)
class FundamentalRefreshResult:
    status: str
    datasets_succeeded: int
    datasets_skipped: int
    datasets_failed: int
    records_written: int
    skipped_datasets: list[str]
    errors: list[str]


@dataclass(frozen=True)
class FundamentalBackfillResult:
    status: str
    symbols_processed: list[str]
    records_written: int
    next_after_symbol: str | None
    errors: list[str]
    provider_attempts: dict[str, int] = field(default_factory=dict)
    fallback_symbols: list[str] = field(default_factory=list)
    data_gaps: list[dict[str, Any]] = field(default_factory=list)


def refresh_official_fundamentals(
    session: Session,
    *,
    request_get: RequestGet | None = None,
    max_workers: int = 4,
) -> FundamentalRefreshResult:
    request_get = request_get or official_request_get
    datasets: list[tuple[str, str, str | None, str | None]] = []
    for schema in OFFICIAL_STATEMENT_SCHEMAS:
        datasets.append((f"TWSE_{schema}", TWSE_STATEMENT_URL.format(schema=schema), "TW", schema))
        datasets.append((f"TPEX_{schema}", TPEX_STATEMENT_URL.format(schema=schema), "TWO", schema))
    datasets.extend(
        [
            ("TWSE_monthly_revenue", TWSE_MONTHLY_REVENUE_URL, "TW", None),
            ("TPEX_monthly_revenue", TPEX_MONTHLY_REVENUE_URL, "TWO", None),
            ("TWSE_dividend", TWSE_DIVIDEND_URL, None, None),
            ("TPEX_ex_dividend", TPEX_EX_DIVIDEND_URL, None, None),
        ]
    )

    errors: list[str] = []
    skipped_datasets: list[str] = []
    records_written = 0
    succeeded = 0
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 4))) as executor:
        futures = {
            executor.submit(_request_json, request_get, url): (name, market, schema)
            for name, url, market, schema in datasets
        }
        for future in as_completed(futures):
            name, market, schema = futures[future]
            try:
                payload = future.result()
                if market is not None and _is_official_statement_placeholder(
                    payload,
                    market=market,
                    monthly_revenue=schema is None,
                ):
                    skipped_datasets.append(name)
                    continue
                with session.begin_nested():
                    dataset_records = _store_official_dataset(
                        session,
                        name=name,
                        market=market,
                        schema=schema,
                        payload=payload,
                    )
                records_written += dataset_records
                succeeded += 1
            except Exception as exc:
                errors.append(f"{name}: refresh failed: {exc}")

    errors.sort()
    skipped_datasets.sort()
    failed = len(datasets) - succeeded - len(skipped_datasets)
    return FundamentalRefreshResult(
        status="ok" if failed == 0 else "partial",
        datasets_succeeded=succeeded,
        datasets_skipped=len(skipped_datasets),
        datasets_failed=failed,
        records_written=records_written,
        skipped_datasets=skipped_datasets,
        errors=errors,
    )


def backfill_fundamentals(
    session: Session,
    *,
    symbols: Sequence[str],
    after_symbol: str | None = None,
    limit: int = 10,
    provider: FinMindFundamentalProvider | None = None,
    historical_provider: MopsHistoricalEpsProvider | None = None,
    before_persist: Callable[[], None] | None = None,
) -> FundamentalBackfillResult:
    bounded_limit = max(1, min(limit, 10))
    normalized_symbols = sorted({symbol.strip().upper() for symbol in symbols
        if re.fullmatch(r"[1-9]\d{3}\.(?:TW|TWO)", symbol.strip().upper())
        and is_daily_radar_supported_symbol(symbol)})
    if after_symbol:
        normalized_symbols = [symbol for symbol in normalized_symbols if symbol > after_symbol.upper()]
    selected = normalized_symbols[:bounded_limit]
    # Detached snapshots let all provider work finish before the cursor/write transaction.
    period_snapshots = {symbol: [] for symbol in selected}
    for row in session.scalars(select(CompanyFundamentalPeriod).where(CompanyFundamentalPeriod.symbol.in_(selected))):
        period_snapshots[row.symbol].append(CompanyFundamentalPeriod(**{
            column.key: getattr(row, column.key) for column in CompanyFundamentalPeriod.__table__.columns}))
    dividend_snapshots = {symbol: [] for symbol in selected}
    for symbol, events in load_latest_dividend_events_for_symbols(session, symbols=selected).items():
        dividend_snapshots[symbol] = [CompanyDividendEvent(**{
            column.key: getattr(row, column.key) for column in CompanyDividendEvent.__table__.columns
        }) for row in events]
    if before_persist is not None:
        session.rollback()

    fallback = provider or _bounded_fundamental_backfill_provider()
    historical = historical_provider
    if historical is None and provider is None:
        historical = MopsHistoricalEpsProvider()
    errors: list[str] = []
    provider_attempts = {"mops_historical": 0, "finmind_statement": 0, "finmind_dividend": 0}
    fallback_symbols: list[str] = []
    data_gaps: list[dict[str, Any]] = []
    pending_periods = []
    pending_dividends = []

    def sufficient(periods):
        return fundamental_period_history_is_sufficient(periods)

    for symbol in selected:
        additions = []
        periods = preview_fundamental_periods(period_snapshots[symbol], additions, as_of_date=None)
        if not sufficient(periods):
            failures = []
            attempted = []
            if historical is not None:
                attempted.append("MOPS")
                provider_attempts["mops_historical"] += 1
                try:
                    additions.extend(historical.fetch_periods(symbol))
                    periods = preview_fundamental_periods(period_snapshots[symbol], additions, as_of_date=None)
                except Exception as exc:
                    failures.append(f"MOPS failed: {exc}")
            if not sufficient(periods):
                attempted.append("FinMind")
                provider_attempts["finmind_statement"] += 1
                if historical is not None:
                    fallback_symbols.append(symbol)
                try:
                    statement_rows = fallback.fetch_statement_rows(symbol)
                    normalized = normalize_finmind_statement_rows(statement_rows, symbol=symbol)
                    if len(normalized) != sum(row.get("type") == "EPS" for row in statement_rows) or any(
                        period.quarter_eps is None or not period.quarter_eps.is_finite() for period in normalized
                    ):
                        raise ValueError("FinMind statement response contains invalid EPS rows")
                    additions.extend(normalized)
                    periods = preview_fundamental_periods(period_snapshots[symbol], additions, as_of_date=None)
                except Exception as exc:
                    failures.append(f"FinMind failed: {exc}")
            if not sufficient(periods):
                if failures:
                    errors.append(f"{symbol}: statement backfill incomplete: {' and '.join(attempted)} "
                        f"returned no sufficient EPS history; {'; '.join(failures)}")
                else:
                    data_gaps.append({"symbol": symbol, "reason": "insufficient_eps_history" if periods else "no_eps_history",
                        "period_count": len(periods)})
        pending_periods.append((symbol, additions))
        dividends = dividend_snapshots[symbol]
        if not dividend_history_is_sufficient(dividends):
            provider_attempts["finmind_dividend"] += 1
            try:
                pending_dividends.append((symbol, normalize_finmind_dividend_rows(fallback.fetch_dividend_rows(symbol), symbol=symbol)))
            except Exception as exc:
                errors.append(f"{symbol}: dividend backfill failed: {exc}")

    if before_persist is not None:
        before_persist()
    records_written = 0
    for symbol, periods in pending_periods:
        try:
            with session.begin_nested():
                written = store_fundamental_periods(session, periods)
            records_written += written
        except Exception as exc:
            errors.append(f"{symbol}: statement persistence failed: {exc}")
    for symbol, dividends in pending_dividends:
        try:
            with session.begin_nested():
                written = store_dividend_events(session, dividends)
            records_written += written
        except Exception as exc:
            errors.append(f"{symbol}: dividend persistence failed: {exc}")
    has_more = len(normalized_symbols) > len(selected)
    return FundamentalBackfillResult(status="partial" if errors or data_gaps else "ok", symbols_processed=selected,
        records_written=records_written, next_after_symbol=selected[-1] if selected and has_more else None,
        errors=errors, provider_attempts=provider_attempts, fallback_symbols=fallback_symbols, data_gaps=data_gaps)


def _bounded_fundamental_backfill_provider() -> FinMindFundamentalProvider:
    return FinMindFundamentalProvider(
        client=FinMindClient(
            token_request_limit=120,
            anonymous_request_limit=120,
            request_retries=0,
        ),
        request_timeout_seconds=10,
        retry_expired_token=False,
    )


def resolve_managed_fundamental_symbols(session: Session) -> list[str]:
    """Select current Radar and recent general-analysis targets without an AI pool."""
    from ai_stock_sentinel.daily_radar.managed_raw_data import select_managed_raw_data_symbols

    reference_date = today_taipei()
    prepared = session.scalar(select(DailyRadarPreparedRun).where(
        DailyRadarPreparedRun.market == "TW",
        DailyRadarPreparedRun.run_date <= reference_date,
    ).order_by(DailyRadarPreparedRun.run_date.desc(), DailyRadarPreparedRun.id.desc()).limit(1))
    symbols = {str(symbol) for symbol in (prepared.selected_symbols or [])} if prepared is not None else set()
    symbols.update(select_managed_raw_data_symbols(session, run_date=reference_date).recent_analysis_symbols)
    return sorted(symbol.strip().upper() for symbol in symbols
        if re.fullmatch(r"[1-9]\d{3}\.(?:TW|TWO)", str(symbol).strip().upper())
        and is_daily_radar_supported_symbol(str(symbol).strip().upper()))


def resolve_pending_fundamental_backfill_symbols(
    session: Session,
    *,
    symbols: Sequence[str],
) -> list[str]:
    pending: list[str] = []
    normalized_symbols = sorted(
        {
            str(symbol).strip().upper()
            for symbol in symbols
            if re.fullmatch(r"[1-9]\d{3}\.(?:TW|TWO)", str(symbol).strip().upper())
            and is_daily_radar_supported_symbol(symbol)
        }
    )
    periods_by_symbol = load_latest_fundamental_periods_for_symbols(
        session,
        symbols=normalized_symbols,
    )
    dividends_by_symbol = load_latest_dividend_events_for_symbols(
        session,
        symbols=normalized_symbols,
    )
    for symbol in normalized_symbols:
        periods = periods_by_symbol.get(symbol, [])
        dividends = dividends_by_symbol.get(symbol, [])
        if (
            not fundamental_period_history_is_sufficient(periods)
            or not dividend_history_is_sufficient(dividends)
        ):
            pending.append(symbol)
    return pending


def create_fundamental_backfill_job(
    session: Session,
    *,
    symbols: Sequence[str],
    raw_pool_date: date | None,
) -> FundamentalBackfillJob:
    job = FundamentalBackfillJob(
        id=str(uuid.uuid4()),
        raw_pool_date=raw_pool_date,
        symbols=list(symbols),
        next_after_symbol=None,
        status="running",
    )
    session.add(job)
    session.flush()
    return job


def get_fundamental_backfill_job(
    session: Session,
    *,
    job_id: str,
    for_update: bool = False,
) -> FundamentalBackfillJob | None:
    statement = select(FundamentalBackfillJob).where(FundamentalBackfillJob.id == job_id)
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return session.scalar(statement)


def get_oldest_running_fundamental_backfill_job(
    session: Session,
    *,
    for_update: bool = False,
) -> FundamentalBackfillJob | None:
    statement = (
        select(FundamentalBackfillJob)
        .where(FundamentalBackfillJob.status == "running", FundamentalBackfillJob.purpose == "maintenance")
        .order_by(FundamentalBackfillJob.created_at.asc(), FundamentalBackfillJob.id.asc())
        .limit(1)
    )
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return session.scalar(statement)


def acquire_fundamental_backfill_scheduler_lock(session: Session) -> None:
    """Serialize scheduled select-or-create on PostgreSQL for idempotent POST retries."""
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": 4_601_846_331_778_201_001},
    )


def _request_json(request_get: RequestGet, url: str) -> Any:
    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            response = request_get(url, timeout=45)
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            last_error = exc
    raise RuntimeError(str(last_error) if last_error is not None else "request failed")


def _store_official_dataset(
    session: Session,
    *,
    name: str,
    market: str | None,
    schema: str | None,
    payload: Any,
) -> int:
    if market is not None:
        if not _is_row_sequence(payload):
            raise ValueError("response is not a row list")
        if schema is None:
            revenues = normalize_official_monthly_revenue_rows(payload, market=market, source_dataset=name)
            if not revenues:
                raise ValueError("normalized dataset is empty")
            return store_monthly_revenue(session, revenues, observed_date=today_taipei())
        periods = normalize_official_statement_rows(
            payload,
            market=market,
            industry_schema=schema,
            source_dataset=name,
        )
        if not periods:
            raise ValueError("normalized dataset is empty")
        return store_fundamental_periods(
            session,
            periods,
        )
    if name == "TWSE_dividend":
        if not _is_row_sequence(payload):
            raise ValueError("response is not a row list")
        events = normalize_twse_dividend_rows(payload)
        if not events:
            raise ValueError("normalized dataset is empty")
        return store_dividend_events(session, events)
    if not isinstance(payload, Mapping):
        raise ValueError("response is not an object")
    return store_dividend_events(session, normalize_tpex_ex_dividend_payload(payload))


def _is_row_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _is_official_statement_placeholder(payload: Any, *, market: str, monthly_revenue: bool = False) -> bool:
    if market not in {"TW", "TWO"} or not _is_row_sequence(payload) or not payload:
        return False

    contracts = (
        (({"出表日期", "資料年月", "公司代號"}, "出表日期"),)
        if monthly_revenue else (
            ({"出表日期", "年度", "季別", "公司代號"}, "出表日期"),
            ({"Date", "Year", "Season", "SecuritiesCompanyCode"}, "Date"),
        )
    )
    for row in payload:
        if not isinstance(row, Mapping):
            return False
        contract = next(
            (
                (required_fields, report_date_field)
                for required_fields, report_date_field in contracts
                if required_fields.issubset(row)
            ),
            None,
        )
        if contract is None:
            return False
        _, report_date_field = contract
        if not _is_known_placeholder_report_date(row.get(report_date_field)):
            return False
        if any(
            _has_text(value)
            for field, value in row.items()
            if field != report_date_field
        ):
            return False
    return True


def _has_text(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _is_known_placeholder_report_date(value: Any) -> bool:
    text = str(value or "").strip()
    try:
        if re.fullmatch(r"\d{7}", text):
            date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
            return True
        if re.fullmatch(r"\d{8}", text):
            year = int(text[:4])
            if year <= 1911:
                return False
            date(year, int(text[4:6]), int(text[6:8]))
            return True
    except ValueError:
        return False
    return False


__all__ = [
    "FundamentalBackfillResult",
    "FundamentalRefreshResult",
    "backfill_fundamentals",
    "acquire_fundamental_backfill_scheduler_lock",
    "create_fundamental_backfill_job",
    "get_fundamental_backfill_job",
    "get_oldest_running_fundamental_backfill_job",
    "refresh_official_fundamentals",
    "resolve_managed_fundamental_symbols",
    "resolve_pending_fundamental_backfill_symbols",
]
