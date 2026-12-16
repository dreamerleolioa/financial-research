"""Official market announcements. Collection never requires a database connection."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ai_stock_sentinel.daily_radar.official_adjusted_bars import ArchiveDeadlineExceeded
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.data_sources.fundamental.normalizers import official_financial_number
from ai_stock_sentinel.data_sources.official_http import official_request_get
from ai_stock_sentinel.db.models import SharedBackgroundContext
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


SURVEILLANCE_DAYS = 35
RIGHTS_SNAPSHOT_DAYS = 14
SURVEILLANCE = "market_surveillance"
RIGHTS = "upcoming_ex_rights"
RECEIPT = "market_surveillance_meta"
RECEIPT_SYMBOLS = {market: f"__SURVEILLANCE_{market}__" for market in ("TW", "TWO")}
_TWSE = "https://www.twse.com.tw/rwd/zh/announcement/"
_TPEX = "https://www.tpex.org.tw/www/zh-tw/bulletin/"


def build_corporate_actions_request_get(
    budget_seconds: float = 240.0, *, max_attempts: int | None = None,
) -> Callable:
    """Share one deadline across all requests for an archive refresh."""
    deadline = monotonic() + budget_seconds

    def get(url, **kwargs):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ArchiveDeadlineExceeded
        if max_attempts is not None:
            kwargs["timeout"] = min(float(kwargs.get("timeout", 15)), remaining)
            kwargs.setdefault("max_attempts", max_attempts)
        return official_request_get(url, **kwargs)

    return get


def get_corporate_actions_request_get() -> Callable:
    """Inject a fixed archive budget independent of HTTP query parameters."""
    # The close workflow allows 300s per endpoint. Start the budget before
    # the primary refresh and reserve time for a final retried request and commit.
    return build_corporate_actions_request_get(240.0)


@dataclass(frozen=True)
class _Dataset:
    market: str
    kind: str
    url: str
    # In canonical order: code, name, date, followed by the event-specific columns.
    columns: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[1]

    def params(self, day: date) -> dict[str, str]:
        if self.kind == "events":
            return {"response": "json"} if self.market == "TWO" else {}
        fmt = "%Y%m%d" if self.market == "TW" else "%Y/%m/%d"
        return {"startDate": (day - timedelta(days=SURVEILLANCE_DAYS)).strftime(fmt),
                "endDate": day.strftime(fmt), "response": "json"}


_DATASETS = (
    _Dataset("TW", "disposals", _TWSE + "punish",
             ("證券代號", "證券名稱", "公布日期", "處置起迄時間", "處置條件", "處置措施")),
    _Dataset("TW", "attentions", _TWSE + "notice",
             ("證券代號", "證券名稱", "日期", "注意交易資訊", "累計次數")),
    _Dataset("TWO", "disposals", _TPEX + "disposal",
             ("證券代號", "證券名稱", "公布日期", "處置起訖時間", "處置原因", "處置措施")),
    _Dataset("TWO", "attentions", _TPEX + "attention",
             ("證券代號", "證券名稱", "公告日期", "注意交易資訊", "累計")),
    _Dataset("TW", "events", "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL",
             ("Code", "Name", "Date", "Exdividend", "CashDividend", "StockDividendRatio")),
    _Dataset("TWO", "events", _TPEX + "prePost",
             ("代號", "名稱", "除權息日期", "除權息", "現金股利", "每股無償配股率")),
)


@dataclass
class MarketEvents:
    run_date: date
    surveillance: dict[str, dict] = field(default_factory=dict)
    rights: dict[str, dict] = field(default_factory=dict)
    succeeded: set[str] = field(default_factory=set)
    errors: list[dict] = field(default_factory=list)


_DATE = r"(?:[0-9]{7,8}|[0-9]{3,4}[/.-][0-9]{1,2}[/.-][0-9]{1,2}|[0-9]{3,4}年[0-9]{1,2}月[0-9]{1,2}日)"


def _date(value: Any) -> date:
    text = str(value).strip()
    if not re.fullmatch(_DATE, text):
        raise ValueError("invalid_event_date")
    if text.isdigit():
        year, month, day = text[:-4], text[-4:-2], text[-2:]
    else:
        year, month, day = re.findall(r"[0-9]+", text)
    return date(int(year) + (1911 if len(year) == 3 else 0), int(month), int(day))


class _ReportError(ValueError):
    """Only internal error codes may be returned to the caller."""


def _rows(dataset: _Dataset, payload: Any) -> list:
    if dataset.name == "TWT48U_ALL":
        if not isinstance(payload, list):
            raise _ReportError("invalid_event_list")
        return payload
    if not isinstance(payload, dict):
        raise _ReportError("invalid_event_report")
    status = str(payload.get("stat", "")).strip()
    if status and status.upper() != "OK":
        if "查無資料" in status or "沒有符合條件的資料" in status or "查無符合" in status:
            return []
        raise _ReportError("event_report_failed")
    table = payload
    if "tables" in payload:
        tables = payload["tables"]
        if not isinstance(tables, list) or not tables or not isinstance(tables[0], dict):
            raise _ReportError("invalid_event_table")
        table = tables[0]
    fields, rows = table.get("fields"), table.get("data")
    if not isinstance(rows, list) or table.get("totalCount", len(rows)) != len(rows):
        raise _ReportError("incomplete_event_report")
    if not rows and fields in (None, []):
        return []
    if not isinstance(fields, list) or not all(isinstance(key, str) for key in fields):
        raise _ReportError("invalid_event_fields")
    fields = [key.strip() for key in fields]
    required = dataset.columns
    if dataset.name == "punish":
        required += ("編號", "累計", "處置內容", "備註")
    if any(fields.count(key) != 1 for key in required):
        raise _ReportError("invalid_event_fields")
    return [dict(zip(fields, row)) if isinstance(row, list) and len(row) == len(fields) else None
            for row in rows if row != []]


def _plain_text(value: Any) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", str(value or "")).split())


def _event(kind: str, values: list, day: date) -> dict:
    event_date = _date(values[0])
    if kind == "events":
        return dict(ex_date=event_date.isoformat(), rights_type=str(values[1] or "").strip(),
                    cash_dividend_per_share=official_financial_number(values[2]),
                    stock_dividend_ratio=official_financial_number(values[3]))
    if event_date > day or (kind == "attentions" and (day - event_date).days > SURVEILLANCE_DAYS):
        raise ValueError("event_outside_requested_range")
    if kind == "attentions":
        count = official_financial_number(values[2])
        return dict(notice_date=event_date.isoformat(), reason=_plain_text(values[1]),
                    count=int(count) if count is not None and count.is_integer() else None)
    period = re.fullmatch(rf"({_DATE})\s*[～~-]\s*({_DATE})", str(values[1]).strip())
    if not period:
        raise ValueError("invalid_disposal_period")
    start, end = map(_date, period.groups())
    if end < start:
        raise ValueError("invalid_disposal_period")
    # Both exchanges return overlapping disposal periods, even for older notices.
    if end < day - timedelta(days=SURVEILLANCE_DAYS):
        raise ValueError("event_outside_requested_range")
    return dict(announce_date=event_date.isoformat(), start_date=start.isoformat(), end_date=end.isoformat(),
                reason=_plain_text(values[2]), measures=_plain_text(values[3]))


def _collect_row(batch: MarketEvents, dataset: _Dataset, row: Any) -> None:
    if not isinstance(row, dict) or not all(key in row for key in dataset.columns):
        raise ValueError("invalid_event_row")
    code, name, *values = [row[key] for key in dataset.columns]
    symbol = f"{str(code).strip()}.{dataset.market}"
    if not is_supported_taiwan_symbol(symbol):
        return
    event = _event(dataset.kind, values, batch.run_date)
    target = batch.rights if dataset.kind == "events" else batch.surveillance
    name = re.sub(r"\(\.\./\.\./mainboard/.*\)$", "", str(name or "").strip()).strip()
    record = target.setdefault(symbol, {"name": name})
    events = record.setdefault(dataset.kind, [])
    if event not in events:
        events.append(event)


def collect_market_events(
    *, run_date: date, observed_date: date | None = None, request_get: Callable | None = None,
) -> MarketEvents:
    batch = MarketEvents(run_date)
    get = request_get or official_request_get
    observed_date = observed_date or run_date
    for dataset in _DATASETS:
        # These feeds only publish the current list, without an as-of parameter.
        if dataset.kind == "events" and run_date != observed_date:
            batch.errors.append({"dataset": dataset.name, "error": "historical_forecast_unavailable"})
            continue
        try:
            response = get(dataset.url, params=dataset.params(run_date), timeout=15)
            status = getattr(response, "status_code", None)
            if isinstance(status, int) and not 200 <= status < 300:
                raise _ReportError(f"http_{status}")
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            rows = _rows(dataset, response.json())
        except Exception as exc:
            # Never echo response bodies or transport diagnostics to the API.
            error = str(exc) if isinstance(exc, _ReportError) else type(exc).__name__
            batch.errors.append({"dataset": dataset.name, "error": error})
            continue
        invalid = []
        for index, row in enumerate(rows, 1):
            try:
                _collect_row(batch, dataset, row)
            except (TypeError, ValueError, OverflowError):
                invalid.append(index)
        if invalid:
            batch.errors.append({"dataset": dataset.name, "error": "invalid_event_rows",
                                 "count": len(invalid), "rows": invalid[:10]})
        else:
            batch.succeeded.add(dataset.name)
    return batch


def _snapshot_rows(session: Session, batch: MarketEvents):
    day = batch.run_date
    data_dates = [day.isoformat()]
    # An evening partial refresh must retain the afternoon evidence from a failed
    # feed. A successful empty feed, on the other hand, can retract its own rows.
    ctx = SharedBackgroundContext
    previous = {}
    for symbol, kind, key, payload, consumers in session.execute(
        select(ctx.symbol, ctx.context_type, ctx.replay_key, ctx.payload, ctx.applicable_consumers).where(
            ctx.as_of_date == day, ctx.context_type.in_([SURVEILLANCE, RIGHTS, RECEIPT]),
            ctx.freshness == "fresh",
        )
    ):
        if (key == f"{kind}:{symbol}:{day.isoformat()}" and isinstance(payload, dict)
                and isinstance(consumers, list) and "*" in consumers):
            previous[symbol, kind] = payload
    for market, receipt in RECEIPT_SYMBOLS.items():
        sources = {d.kind: d.name for d in _DATASETS if d.market == market}
        refreshed = {key for key, name in sources.items() if name in batch.succeeded}
        seen = set(previous.get((receipt, RECEIPT), {}).get("datasets", [])) | refreshed
        if refreshed:
            yield receipt, RECEIPT, {"datasets": sorted(seen), "data_dates": data_dates}, {
                key: name for key, name in sources.items() if key in seen
            }
        for kind, collected, keys in (
            (SURVEILLANCE, batch.surveillance, ("disposals", "attentions")),
            (RIGHTS, batch.rights, ("events",)),
        ):
            symbols = set(collected)
            if refreshed.intersection(keys):
                symbols.update(symbol for symbol, old_kind in previous if old_kind == kind)
            for symbol in sorted(symbols):
                if not symbol.endswith("." + market) or not is_supported_taiwan_symbol(symbol):
                    continue
                old = previous.get((symbol, kind), {})
                current = collected.get(symbol, {})
                payload = {"name": current.get("name") or old.get("name"), "data_dates": data_dates}
                for key in keys:
                    payload[key] = list(current.get(key, []))
                    if key not in refreshed:
                        payload[key].extend(item for item in old.get(key, []) if item not in payload[key])
                yield symbol, kind, payload, {key: sources[key] for key in keys if key in seen or key in current}


def persist_market_events(session: Session, batch: MarketEvents) -> dict:
    """Upsert one replay per symbol/type/day. Transaction ownership stays with the caller."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        # Serialize the read/merge of partial feeds, including concurrent first inserts.
        key = int(fingerprint({"kind": "market-events", "run_date": str(batch.run_date)})[:15], 16)
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    now = datetime.now(UTC)
    rows = [
        dict(symbol=symbol, context_type=kind, applicable_consumers=["daily_radar", "analyze", "*"],
             as_of_date=batch.run_date, freshness="fresh", payload=payload, source=source,
             replay_key=f"{kind}:{symbol}:{batch.run_date.isoformat()}", updated_at=now)
        for symbol, kind, payload, source in _snapshot_rows(session, batch)
    ]
    insert = sqlite_insert if dialect == "sqlite" else pg_insert
    for offset in range(0, len(rows), 500):
        statement = insert(SharedBackgroundContext).values(rows[offset:offset + 500])
        session.execute(statement.on_conflict_do_update(
            index_elements=["symbol", "context_type", "replay_key"],
            set_={field: getattr(statement.excluded, field) for field in (
                "payload", "source", "freshness", "as_of_date", "updated_at", "applicable_consumers",
            )},
        ))
    succeeded = len(batch.succeeded)
    return {
        "status": "completed" if not batch.errors else "partial" if succeeded else "failed",
        "run_date": batch.run_date, "records_written": len(rows),
        "surveillance_symbol_count": len(batch.surveillance), "upcoming_ex_rights_symbol_count": len(batch.rights),
        "datasets_succeeded": succeeded, "datasets_failed": len(_DATASETS) - succeeded, "errors": batch.errors,
    }
