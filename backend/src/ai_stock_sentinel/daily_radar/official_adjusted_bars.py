"""Market-wide corporate action archives and point-in-time Taiwan price adjustment."""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import isclose, isfinite
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration import official_corporate_actions as actions
from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.calibration.official_corporate_actions import _check_reference, _resumption_price
from ai_stock_sentinel.clock import today_taipei
from ai_stock_sentinel.daily_radar.market_bar_provider import MarketDailyBar
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.data_sources.official_http import official_request_get
from ai_stock_sentinel.db.models import SharedBackgroundContext, TaiwanDailyBar
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


CORPORATE_ACTIONS_ARCHIVE_CONTEXT = "official_corporate_actions_archive"
CORPORATE_ACTIONS_ARCHIVE_SYMBOLS = {"TW": "__CORPORATE_ACTIONS_TW__", "TWO": "__CORPORATE_ACTIONS_TWO__"}
CORPORATE_ACTIONS_ARCHIVE_LOOKBACK_DAYS = 400
_VERSION = "official-corporate-actions-archive-v1"
_REQUIRED_ARCHIVE_COLUMNS = frozenset({"symbol", "context_type", "replay_key", "as_of_date", "freshness", "payload"})
# shared_background_contexts.symbol is varchar(20). Preserve the full identifier in JSON.
_STORAGE_KEYS = {"TW": "__CORP_ACTIONS_TW__", "TWO": "__CORP_ACTIONS_TWO__"}
_REPORTS = {
    "TW": (twse.EX_RIGHTS, twse.REDUCTION, twse.FACE_VALUE),
    "TWO": (actions.TPEX_DISTRIBUTIONS, actions.TPEX_REDUCTIONS),
}
_TPEX_ISSUE_FIELDS = ("每仟股無償配股", "現金增資股數", "現金增資認購價", "按持股比例仟股認購")
_FACE_VALUE_DETAIL = "/rwd/zh/change/TWTB7U"
_DETAIL_PATHS = (twse.RIGHTS_DETAIL, actions.TWSE_REDUCTION_DETAIL, _FACE_VALUE_DETAIL)


class _ReportUnavailable(RuntimeError):
    """The exchange did not return a usable response for this request."""


class ArchiveDeadlineExceeded(TimeoutError):
    """The refresh as a whole ran out of time, not just one detail request."""


@dataclass(frozen=True)
class CorporateActionsArchive:
    market: str
    start_date: date
    end_date: date
    events_by_symbol: dict[str, list[dict]]
    sources: tuple[str, ...] = ()


@dataclass
class _ArchiveBatch:
    archives: dict[str, CorporateActionsArchive] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)


def _request(get, path, params):
    host = twse.TWSE if path.startswith(("/rwd/", "/exchangeReport/")) else "https://www.tpex.org.tw"
    try:
        response = get(host + path, params=params, timeout=15)
        if response is None or not 200 <= getattr(response, "status_code", 200) < 300:
            raise _ReportUnavailable("official_report_http_error")
        if hasattr(response, "raise_for_status"):
            response.raise_for_status()
        payload = response.json()
    except (ArchiveDeadlineExceeded, _ReportUnavailable):
        raise
    except Exception as exc:
        # JSONDecodeError is also a ValueError. Keep transport/decoding apart
        # from the identity and financial checks on a successfully parsed row.
        raise _ReportUnavailable("official_report_unavailable") from exc
    if not payload:
        raise _ReportUnavailable("empty_report")
    if not isinstance(payload, dict):
        raise ValueError("invalid_report")
    if path in _DETAIL_PATHS and (str(payload.get("stat")).lower() != "ok" or payload.get("data") == []):
        raise _ReportUnavailable("detail_unavailable")
    return payload


def _market_rows(get, path, start, end):
    distribution = path in (twse.EX_RIGHTS, actions.TPEX_DISTRIBUTIONS)
    if path in _REPORTS["TW"]:
        params = {"response": "json", "startDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d")}
        payload = _request(get, path, params)
        if path == twse.EX_RIGHTS and payload.get("stat") != "OK":
            raise ValueError("invalid_report_status")
        if "params" in payload and not isinstance(payload["params"], dict):
            raise ValueError("unverified_report_range")
        fields = ["除權息前收盤價", "權/息", "權值+息值"] if distribution else []
        if path == twse.REDUCTION:
            fields = ["停止買賣前收盤價格", "減資原因", "詳細資料"]
        rows = twse._dated_rows(payload, params, "資料日期" if distribution else "恢復買賣日期",
                                fields, allow_empty_status=False)
        if any(type(payload[key]) is not int or payload[key] != len(rows)
               for key in ("total", "totalCount") if key in payload):
            raise ValueError("incomplete_report")
        return [(day, row["股票代號"], row) for day, row in rows]

    params = {"response": "json", "startDate": start.strftime("%Y/%m/%d"), "endDate": end.strftime("%Y/%m/%d")}
    payload = _request(get, path, params)
    if payload.get("date") != f"{start:%Y%m%d}~{end:%Y%m%d}":
        raise ValueError("unverified_report_range")
    day_key, code_key = ("除權息日期", "代號") if distribution else ("恢復買賣日期", "股票代號")
    fields = (["除權息前收盤價", "權/息", "現金股利", *_TPEX_ISSUE_FIELDS] if distribution
              else ["最後交易日之收盤價格", "減資原因", "詳細資料"])
    rows = actions.tpex_report_rows(payload, [day_key, code_key, *fields])
    return [(actions._roc_date(row[day_key]), row[code_key], row) for row in rows]


def _twse_rights_terms(code, day, row, capture):
    if str(row["詳細資料"]).strip() != f"{code},{day:%Y%m%d}":
        raise ValueError("rights_identity_mismatch")
    payload, _ = capture(twse.RIGHTS_DETAIL, {"response": "json", "STK_NO": code, "T1": day.strftime("%Y%m%d")})
    fields = {
        "(每股配發現金股利)除息": "元／股", "A. 按普通股股東持股比例每千股無償配股": "股",
        "B. 員工紅利轉增資": "股", "C. (有償) 現金增資": "股",
        "每股認購金額": "元／股", "按股東持股比例每千股認購": "股",
    }
    details = twse._report_rows(payload, ["股票代號", *fields])
    if len(details) != 1 or str(details[0]["股票代號"]).strip() != code:
        raise ValueError("rights_identity_mismatch")
    cash, free, bonus, issued, price, shares = (twse._amount(details[0][k], unit) for k, unit in fields.items())
    if bonus:
        raise ValueError("employee_bonus")
    return cash, free, issued, price, shares


def _distribution(path, code, day, row, capture):
    previous = actions._numeric(row["除權息前收盤價"])
    notice = row["權/息"]
    if path == twse.EX_RIGHTS:
        if notice == "息":
            cash = actions._numeric(row["權值+息值"])
            free = issued = price = shares = 0
        elif notice in {"權", "權息"}:
            cash, free, issued, price, shares = _twse_rights_terms(code, day, row, capture)
        else:
            raise ValueError("unknown_distribution")
    else:
        notice = notice.removeprefix("除")
        cash, free, issued, price, shares = (actions._numeric(row[key]) for key in ("現金股利", *_TPEX_ISSUE_FIELDS))
    if not 0 <= cash < previous or (cash > 0) != (notice in {"息", "權息"}):
        raise ValueError("invalid_cash")
    ratio = 1.0
    reference = previous - cash
    if notice == "息" and not any((free, issued, price, shares)):
        kind = "cash_dividend"
    elif notice in {"權", "權息"} and free > 0 and not any((issued, price, shares)):
        kind = "stock_distribution"
        ratio += free / 1000
        reference /= ratio
    elif notice in {"權", "權息"} and not free and min(issued, price, shares) > 0:
        kind = "cash_rights_issue"
        rate = shares / 1000
        reference = (reference + price * rate) / (1 + rate)
    else:
        raise ValueError("complex_distribution")
    requires_quote = path == actions.TPEX_DISTRIBUTIONS and kind != "cash_dividend"
    if requires_quote or "除權息參考價" in row:
        _check_reference(row.get("除權息參考價"), reference)
    return kind, previous, reference / previous, ratio


def _face_value(code, day, notice, capture):
    previous = actions._numeric(notice["停止買賣前收盤價格"])
    quoted = _resumption_price(notice)
    day_key = day.strftime("%Y%m%d")
    payload, _ = capture(_FACE_VALUE_DETAIL, {"response": "json", "date": day_key})
    if payload.get("params", {}).get("date") != day_key:
        raise ValueError("detail_identity_mismatch")
    rows = twse._report_rows(payload, ["股票代號", "恢復買賣日期", "恢復買賣參考價"])
    matches = [r for r in rows if str(r["股票代號"]).strip() == code
               and actions._roc_date(r["恢復買賣日期"]) == day]
    if len(matches) != 1:
        raise ValueError("detail_identity_mismatch")
    terms, = matches
    # TWTB7U can put the TWTB8U detail link in its reference-price column.
    # In that format the numeric reference still has to come from TWTB8U.
    reference = "".join(str(terms["恢復買賣參考價"]).split())
    if reference.startswith(code + ","):
        if (reference != notice.get("詳細資料") or not reference.endswith("," + day_key)
                or "變更股票面額換股率" not in terms):
            raise ValueError("detail_identity_mismatch")
    elif actions._numeric(terms["恢復買賣參考價"]) != quoted:
        raise ValueError("reference_price_mismatch")
    old = actions._numeric(terms.get("變更前面額", terms.get("舊面額")))
    new = actions._numeric(terms.get("變更後面額", terms.get("新面額")))
    if min(old, new, previous) <= 0 or old == new:
        raise ValueError("invalid_face_value")
    ratio = old / new
    if "變更股票面額換股率" in terms:
        reported = actions._numeric(terms["變更股票面額換股率"])
        if reported == 1 or not isclose(reported, ratio, rel_tol=1e-8):
            raise ValueError("invalid_face_value_ratio")
    factor = new / old
    _check_reference(quoted, previous * factor)
    return previous, factor, ratio


def _clear_halt_interval(halt_start, day, start, rights_dates):
    return start <= halt_start < day and not any(halt_start <= d <= day for d in rights_dates)


def _prior_detail(archive, code, day, path, row):
    if archive is None or archive.market != "TW" or not archive.start_date <= day <= archive.end_date:
        return None
    if path == twse.EX_RIGHTS and row["權/息"] in ("權", "權息"):
        kinds = ("stock_distribution", "cash_rights_issue")
    elif path == twse.REDUCTION and row["減資原因"] in {"退還股款", "彌補虧損"}:
        kinds = ("reduction",)
    elif path == twse.FACE_VALUE:
        kinds = ("face_value",)
    else:
        return None
    matches = [e for e in archive.events_by_symbol.get(f"{code}.TW", ())
               if isinstance(e, dict) and e.get("effective_date") == day.isoformat() and e.get("kind") in kinds]
    if len(matches) == 1 and matches[0].get("status") == "supported":
        return matches[0]
    return None


def _detail_key(row):
    key = {k: row[k] for k in ("詳細資料", "權/息", "權值+息值") if k in row}
    if row.get("減資原因") == "彌補虧損":
        key["減資原因"] = row["減資原因"]
    return key


def _compatible_detail(prior, path, code, day, row):
    try:
        if "detail_key" in prior and prior["detail_key"] != _detail_key(row):
            return False
        previous = actions._numeric(row["除權息前收盤價" if path == twse.EX_RIGHTS else "停止買賣前收盤價格"])
        factor, ratio = number(prior["price_factor"]), number(prior["share_ratio"])
        if (previous <= 0 or previous != number(prior["previous_close"]) or factor is None
                or not 0 < factor <= 10 or ratio is None or ratio <= 0):
            return False
        if path == twse.EX_RIGHTS:
            if str(row["詳細資料"]).strip() != f"{code},{day:%Y%m%d}":
                return False
            if prior["kind"] == "stock_distribution":
                # For legacy entries the pre-dividend ratio also tells us
                # whether cash was included in the verified distribution.
                basis = factor * ratio
                has_cash = not isclose(basis, 1, rel_tol=1e-12)
                if ratio <= 1 or (has_cash and basis > 1) or has_cash != (row["權/息"] == "權息"):
                    return False
            elif ratio != 1:
                return False
            if "除權息參考價" in row:
                _check_reference(row["除權息參考價"], previous * factor)
            elif "notice_sha256" not in prior:
                return False
        else:
            _check_reference(_resumption_price(row), previous * factor)
        if path == twse.REDUCTION:
            identifier, filed = (v.strip() for v in str(row["詳細資料"]).split(","))
            halt = date.fromisoformat(prior.get("halt_start", filed))
            compatible = ((row["減資原因"] == "退還股款" and factor * ratio < 1)
                          or (row["減資原因"] == "彌補虧損" and isclose(factor * ratio, 1, rel_tol=1e-8)))
            if (identifier != code or len(filed) != 8 or not filed.isdecimal()
                    or not date.fromisoformat(filed) <= halt < day or ratio >= 1 or not compatible):
                return False
        elif path == twse.FACE_VALUE and (ratio == 1 or not isclose(factor * ratio, 1, rel_tol=1e-8)):
            return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def _event(get, path, code, day, row, *, start, rights_dates):
    def capture(detail_path, params):
        detail = _request(get, detail_path, params)
        echo = detail.get("params", {})
        if not isinstance(echo, dict) or any(k in echo and str(echo[k]).strip() != v for k, v in params.items()):
            raise ValueError("detail_identity_mismatch")
        return detail, None

    kind = "rights"
    if path == twse.FACE_VALUE:
        kind = "face_value"
    elif path in (twse.REDUCTION, actions.TPEX_REDUCTIONS):
        kind = "reduction"
    event = {"effective_date": day.isoformat(), "kind": kind, "status": "unsupported"}
    try:
        if path == twse.FACE_VALUE:
            previous, factor, ratio = _face_value(code, day, row, capture)
        elif kind == "reduction":
            if path == twse.REDUCTION:
                reduction, _ = actions._twse_reduction(code, day, row, capture)
            else:
                reduction = actions._tpex_reduction(f"{code}.TWO", day, row)
            if (reduction is None or not 0 < reduction.share_ratio < 1
                    or not actions._valid_reduction_cash(reduction.reason, reduction.cash_per_share)
                    or reduction.cash_per_share >= reduction.previous_close):
                return event | {"reason": "unsupported_reduction"}
            if not _clear_halt_interval(reduction.halt_start, day, start, rights_dates):
                return event | {"reason": "unsupported_reduction"}
            event["halt_start"] = reduction.halt_start.isoformat()
            previous, ratio = reduction.previous_close, reduction.share_ratio
            factor = (previous - reduction.cash_per_share) / (previous * ratio)
            _check_reference(_resumption_price(row), previous * factor)
        else:
            kind, previous, factor, ratio = _distribution(path, code, day, row, capture)
        if not (0 < factor <= 10 and isfinite(ratio) and ratio > 0):
            return event | {"reason": "invalid_factor"}
        return event | {"kind": kind, "status": "supported", "previous_close": previous,
                        "price_factor": factor, "share_ratio": ratio}
    except _ReportUnavailable:
        return event | {"reason": "detail_unavailable"}
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        return event | {"reason": "unsupported_reduction" if path == actions.TPEX_REDUCTIONS else "invalid_terms"}


def _collect_event(get, path, code, day, row, archive, start, rights_dates):
    prior = _prior_detail(archive, code, day, path, row)
    compatible = prior is not None and _compatible_detail(prior, path, code, day, row)
    if compatible and path == twse.REDUCTION:
        if "halt_start" in prior:
            if not _clear_halt_interval(date.fromisoformat(prior["halt_start"]), day, start, rights_dates):
                return {"effective_date": str(day), "kind": "reduction", "status": "unsupported",
                        "reason": "unsupported_reduction"}
        else:
            # Older archives lack the halt date. Use the earlier filing date
            # as a conservative lower bound and fetch on any possible overlap.
            filed = date.fromisoformat(row["詳細資料"].split(",")[1].strip())
            compatible = _clear_halt_interval(filed, day, start, rights_dates)
    if compatible:
        notice_hash = fingerprint(twse.market_event_facts(path, row))
        if prior.get("notice_sha256", notice_hash) == notice_hash:
            return prior | {"notice_sha256": notice_hash, "detail_key": _detail_key(row)}
    event = _event(get, path, code, day, row, start=start, rights_dates=rights_dates)
    if event.get("reason") == "detail_unavailable" and prior is not None:
        if compatible:
            return dict(prior)
        # Never publish stale factors against contradictory terms. Leave the
        # last complete archive in storage until the new detail is available.
        raise _ReportUnavailable("changed_notice_detail_unavailable")
    if event["status"] == "supported" and path in _REPORTS["TW"] and event["kind"] != "cash_dividend":
        event["notice_sha256"] = fingerprint(twse.market_event_facts(path, row))
        event["detail_key"] = _detail_key(row)
    return event


def _missing_supported_family(archive, events, start, end):
    start, end = max(start, archive.start_date), min(end, archive.end_date)
    if start > end:
        return None

    def identity(event):
        kind = event["kind"]
        family = "rights" if kind in ("cash_dividend", "stock_distribution", "cash_rights_issue") else kind
        return date.fromisoformat(event["effective_date"]), family

    for symbol, prior in archive.events_by_symbol.items():
        # A conflicting notice still exists and must retain its new unsupported status.
        current = {identity(event) for event in events.get(symbol, ())}
        for event in prior:
            if event.get("status") == "supported":
                day, family = identity(event)
                if start <= day <= end and (day, family) not in current:
                    return family
    return None


def collect_official_corporate_actions_archive(
    as_of_date: date, *, lookback_days: int = CORPORATE_ACTIONS_ARCHIVE_LOOKBACK_DAYS,
    request_get: Callable = official_request_get, markets: Sequence[str] = ("TW", "TWO"),
    existing_archives: Mapping[str, CorporateActionsArchive] | None = None,
) -> _ArchiveBatch:
    if lookback_days < 0:
        raise ValueError("negative_lookback")
    start = as_of_date - timedelta(days=lookback_days)
    batch = _ArchiveBatch()
    for market in dict.fromkeys(markets):
        paths = _REPORTS[market]
        archive = (existing_archives or {}).get(market)
        rights_dates: dict[str, set[date]] = {}
        notices = []
        try:
            for path in paths:
                for day, raw_code, row in _market_rows(request_get, path, start, as_of_date):
                    if not start <= day <= as_of_date:
                        raise ValueError("unverified_report_range")
                    code = str(raw_code).strip()
                    if not code or raw_code is None:
                        raise ValueError("missing_symbol")
                    if is_supported_taiwan_symbol(f"{code}.{market}"):
                        notices.append((path, code, day, row))
                        if path in (twse.EX_RIGHTS, actions.TPEX_DISTRIBUTIONS):
                            rights_dates.setdefault(code, set()).add(day)
            # Do not request individual details until all market reports are verified.
            events: dict[str, list[dict]] = {}
            for path, code, day, row in notices:
                event = _collect_event(request_get, path, code, day, row, archive, start, rights_dates.get(code, ()))
                events.setdefault(f"{code}.{market}", []).append(event)
            if archive is not None and archive.market == market:
                missing = _missing_supported_family(archive, events, start, as_of_date)
                if missing:
                    path = {"rights": paths[0], "reduction": paths[1], "face_value": twse.FACE_VALUE}[missing]
                    raise ValueError("missing_prior_supported_event")
        except Exception as exc:
            batch.errors.append({"market": market, "dataset": path.rsplit("/", 1)[1], "error": type(exc).__name__})
            continue
        batch.archives[market] = CorporateActionsArchive(market, start, as_of_date, events, paths)
    return batch


def _key(market):
    return f"{CORPORATE_ACTIONS_ARCHIVE_CONTEXT}:{market}:latest"


def _future_archive_rejected() -> dict:
    return {"status": "skipped", "reason": "future_as_of_date_rejected",
            "markets_written": [], "records_written": 0, "errors": []}


def persist_official_corporate_actions_archive(
    db: Session, archive: _ArchiveBatch, *, max_as_of_date: date | None = None,
) -> dict:
    """Store each complete market atomically. The caller owns the transaction."""
    max_as_of_date = max_as_of_date or today_taipei()
    if any(item.end_date > max_as_of_date for item in archive.archives.values()):
        return _future_archive_rejected()
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    written = []
    for market, item in archive.archives.items():
        payload = {"version": _VERSION, "symbol": CORPORATE_ACTIONS_ARCHIVE_SYMBOLS[market], "market": market,
                   "start_date": str(item.start_date), "end_date": str(item.end_date),
                   "events_by_symbol": item.events_by_symbol, "sources": list(item.sources)}
        statement = insert(SharedBackgroundContext).values(
            symbol=_STORAGE_KEYS[market], context_type=CORPORATE_ACTIONS_ARCHIVE_CONTEXT, replay_key=_key(market),
            as_of_date=item.end_date, freshness="fresh", applicable_consumers=["daily_radar", "analyze", "*"],
            source={"market": market, "reports": list(item.sources)}, payload=payload, updated_at=datetime.now(UTC))
        result = db.execute(statement.on_conflict_do_update(
            index_elements=["symbol", "context_type", "replay_key"],
            set_={key: getattr(statement.excluded, key) for key in
                  ("payload", "source", "freshness", "as_of_date", "updated_at", "applicable_consumers")},
            # Replays of older dates must not displace a newer live window.
            where=SharedBackgroundContext.as_of_date <= statement.excluded.as_of_date,
        ))
        if result.rowcount:
            written.append(market)
    return {"status": "completed" if not archive.errors else "partial" if written else "failed",
            "markets_written": written, "records_written": len(written), "errors": archive.errors}


def refresh_official_corporate_actions_archive(
    db: Session, *, as_of_date: date, lookback_days: int = CORPORATE_ACTIONS_ARCHIVE_LOOKBACK_DAYS,
    request_get: Callable = official_request_get, max_as_of_date: date | None = None,
) -> dict:
    max_as_of_date = max_as_of_date or today_taipei()
    if as_of_date > max_as_of_date:
        return _future_archive_rejected()
    # End only the read transaction we opened before contacting the exchanges.
    owns_read = not db.in_transaction()
    existing = load_official_corporate_actions_archives(db)
    if owns_read:
        db.rollback()
    batch = collect_official_corporate_actions_archive(
        as_of_date, lookback_days=lookback_days, request_get=request_get, existing_archives=existing)
    return persist_official_corporate_actions_archive(db, batch, max_as_of_date=max_as_of_date)


def _archive_table_ready(db: Session) -> bool:
    # A missing relation or column would abort the PostgreSQL transaction.
    # Collection permits metadata reads but cannot use a recovery savepoint.
    try:
        dialect = db.get_bind().dialect.name
    except AttributeError:
        return True  # Session stubs without a bind can still serve the archive query.
    if dialect == "postgresql":
        rows = db.execute(text(
            "SELECT a.attname FROM pg_attribute a "
            "WHERE a.attrelid = to_regclass('shared_background_contexts') "
            "AND a.attnum > 0 AND NOT a.attisdropped"
        )).all()
        columns = {row[0] for row in rows}
    elif dialect == "sqlite":
        rows = db.execute(text("PRAGMA table_info('shared_background_contexts')")).all()
        columns = {row[1] for row in rows}
    else:
        return True
    return _REQUIRED_ARCHIVE_COLUMNS <= columns


def load_official_corporate_actions_archives(
    db: Session, *, markets: Sequence[str] = ("TW", "TWO"),
) -> dict[str, CorporateActionsArchive]:
    context = SharedBackgroundContext
    keys = {_STORAGE_KEYS[m]: m for m in markets}
    result = {}
    try:
        if not _archive_table_ready(db):
            return {}
        rows = db.execute(select(context.symbol, context.as_of_date, context.replay_key, context.payload).where(
            context.context_type == CORPORATE_ACTIONS_ARCHIVE_CONTEXT, context.freshness == "fresh",
            context.symbol.in_(keys), context.replay_key.in_([_key(m) for m in markets]),
        )).all()
    except SQLAlchemyError:
        return {}
    for symbol, as_of, replay_key, payload in rows:
        market = keys[symbol]
        try:
            start = date.fromisoformat(payload["start_date"])
            end = date.fromisoformat(payload["end_date"])
            events = payload["events_by_symbol"]
            if (payload["version"] != _VERSION or payload["market"] != market or replay_key != _key(market)
                    or payload["symbol"] != CORPORATE_ACTIONS_ARCHIVE_SYMBOLS[market]
                    or not start <= end == as_of or tuple(payload["sources"]) != _REPORTS[market]
                    or not isinstance(events, dict)
                    or any(not is_supported_taiwan_symbol(s) or s != s.strip() or not s.endswith("." + market)
                           or not isinstance(items, list) for s, items in events.items())):
                continue
            result[market] = CorporateActionsArchive(market, start, end, events, _REPORTS[market])
        except (ValueError, TypeError, KeyError):
            continue
    return result


@dataclass(frozen=True, slots=True)
class AdjustedDailyBar:
    """A transient TaiwanDailyBar projection. Never write adjusted values to the raw table."""
    symbol: str
    market: str
    name: str | None
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    source_provider: str
    fetched_at: datetime | None
    adjustment_mode: str = "adjusted"
    is_final: bool = True


def _valid_bar(bar, symbol, market):
    if (bar.symbol != symbol or bar.market != market or bar.is_final is not True
            or getattr(bar, "adjustment_mode", "unadjusted") != "unadjusted"
            or type(bar.trade_date) is not date or type(bar.volume) is not int or bar.volume < 0):
        return False
    values = (bar.open, bar.high, bar.low, bar.close)
    return (all(isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) and isfinite(v) for v in values)
            and 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)


def compute_official_adjusted_bars(
    symbol: str, bars: Sequence[TaiwanDailyBar | MarketDailyBar], archive: CorporateActionsArchive | None,
) -> tuple[list[AdjustedDailyBar] | None, dict[str, Any] | str]:
    """Translate only prices before each ex-date onto the final session's basis."""
    if not is_supported_taiwan_symbol(symbol):
        return None, "unsupported_symbol"
    market = symbol.split(".")[-1]
    if not bars or not all(_valid_bar(bar, symbol, market) for bar in bars):
        return None, "invalid_daily_bars"
    dates = [bar.trade_date for bar in bars]
    if any(left >= right for left, right in zip(dates, dates[1:])):
        return None, "invalid_daily_bars"
    if (archive is None or archive.market != market
            or not archive.start_date <= dates[0] <= dates[-1] <= archive.end_date):
        return None, "corporate_actions_archive_not_covered"

    factors = {}
    try:
        for event in archive.events_by_symbol.get(symbol, []):
            day = date.fromisoformat(event["effective_date"])
            if not dates[0] < day <= dates[-1]:
                continue
            if event["status"] != "supported":
                return None, "unsupported_corporate_action"
            price, shares = number(event["price_factor"]), number(event["share_ratio"])
            previous = number(event["previous_close"])
            if (price is None or not 0 < price <= 10 or shares is None or shares <= 0
                    or previous is None or previous <= 0):
                return None, "unsupported_corporate_action"
            anchor = float(bars[bisect_left(dates, day) - 1].close)
            if day in factors or abs(previous - anchor) > min(0.01, anchor * 0.002) + 1e-10:
                return None, "corporate_action_anchor_mismatch"
            factors[day] = (price, shares)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, "unsupported_corporate_action"

    remaining = sorted(factors)
    price_factor = share_ratio = 1.0
    adjusted = []
    for bar in reversed(bars):
        while remaining and remaining[-1] > bar.trade_date:
            price, shares = factors[remaining.pop()]
            price_factor *= price
            share_ratio *= shares
        prices = (bar.open, bar.high, bar.low, bar.close)
        volume = bar.volume
        if price_factor != 1:
            if not isfinite(price_factor) or price_factor <= 0:
                return None, "unsupported_corporate_action"
            prices = tuple(Decimal(str(round(float(value) * price_factor, 6))) for value in prices)
            if not all(isfinite(p) and p > 0 for p in prices):
                return None, "unsupported_corporate_action"
        if share_ratio != 1:
            if not isfinite(volume * share_ratio) or share_ratio <= 0:
                return None, "unsupported_corporate_action"
            volume = round(volume * share_ratio)
        adjusted.append(AdjustedDailyBar(symbol, market, bar.name, bar.trade_date, *prices, volume,
                                        bar.source_provider, getattr(bar, "fetched_at", None)))
    adjusted.reverse()
    return adjusted, {"events_applied": len(factors), "archive_start_date": str(archive.start_date),
                      "archive_end_date": str(archive.end_date)}
