"""Bounded repair of price-only research; never mix adjusted technical data."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import math
import re
from time import monotonic
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from curl_cffi import requests
from sqlalchemy.orm import Session

from ai_stock_sentinel.calibration.price_provider import YFinanceResearchPriceProvider
from ai_stock_sentinel.calibration.official_corporate_actions import tpex_report_rows
from ai_stock_sentinel.calibration.twse_rights_recovery import TWSE
from ai_stock_sentinel.daily_radar.market_bar_repository import get_taiwan_daily_bars
from ai_stock_sentinel.data_sources.official_http import official_request_get
from ai_stock_sentinel.phase1_avwap.provider import _twse_trade_date, normalize_twse_stock_day_payload
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol
from ai_stock_sentinel.daily_radar.source_snapshots import store_for_session


TAIPEI = ZoneInfo("Asia/Taipei")
INDEX_URL = "https://www.twse.com.tw/indicesReport/MI_5MINS_HIST"
STOCK_URL = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"
TPEX = "https://www.tpex.org.tw"
TPEX_STOCK_PATH = "/www/zh-tw/afterTrading/tradingStock"
TPEX_CMODE_PATH = "/openapi/v1/tpex_cmode"
OHLC_FIELDS = ("open", "high", "low", "close")
DAILY_CHANGE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")


class ResearchSourceError(ValueError):
    def __init__(self, reason, *, retryable, http_status=None, retry_after=None):
        super().__init__(reason)
        self.retryable, self.http_status, self.retry_after = retryable, http_status, retry_after


def report_failure(exc):
    """Recreate a cached transport failure without retaining its traceback."""
    return ResearchSourceError(str(exc), retryable=getattr(exc, "retryable", isinstance(exc, OSError)),
                               http_status=getattr(exc, "http_status", None), retry_after=getattr(exc, "retry_after", None))


def _budget_exhausted():
    error = TimeoutError("research_recovery_budget_exhausted")
    error.local_budget_exhausted = True
    return error


def _number(value):
    try:
        value = float(str(value).replace(",", ""))
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _complete(row):
    return all((_number(row.get(f)) or 0) > 0 for f in OHLC_FIELDS)


def stock_session_exceptions(symbol, month, payload):
    """Read raw exchange fields before placeholders are discarded or converted to None."""
    code = symbol.split(".")[0]
    otc = symbol.endswith(".TWO")
    if otc:
        if str(payload.get("code")) != code or payload.get("date") != month.strftime("%Y%m%d"):
            raise ValueError("official_research_symbol_or_month_mismatch")
        day_field, *fields = ("日 期", "開盤", "最高", "最低", "收盤")
        rows = tpex_report_rows(payload, [day_field, *fields])
    else:
        if (not symbol.endswith(".TW") or code not in str(payload.get("title", "")).split()
                or payload.get("stat") != "OK" or str(payload.get("date", ""))[:6] != month.strftime("%Y%m")):
            raise ValueError("official_research_symbol_or_month_mismatch")
        day_field, *fields = ("日期", "開盤價", "最高價", "最低價", "收盤價")
        # STOCK_DAY can append unlabelled cells. Use the same named columns as
        # normalize_twse_stock_day_payload, rejecting ambiguous or missing prices.
        names, data = payload.get("fields"), payload.get("data")
        if (not isinstance(names, list) or not isinstance(data, list)
                or not all(names.count(k) == 1 for k in (day_field, *fields))):
            raise ValueError("official_research_invalid_stock_report")
        columns = {k: names.index(k) for k in (day_field, *fields)}
        if any(not isinstance(row, list) or len(row) <= max(columns.values()) for row in data):
            raise ValueError("official_research_invalid_stock_report")
        rows = [{k: row[i] for k, i in columns.items()} for row in data]
        if "total" in payload and (type(payload["total"]) is not int or payload["total"] != len(rows)):
            raise ValueError("official_research_incomplete_month_report")
    seen, partial, no_trade = set(), set(), set()
    for row in rows:
        day = _twse_trade_date(str(row[day_field]))
        if day in seen or day.replace(day=1) != month:
            raise ValueError("official_research_row_dates_invalid")
        seen.add(day)
        positive = sum((_number(row[k]) or 0) > 0 for k in fields)
        if all(row[k] == "--" for k in fields) and (not otc or _number(row.get("成交張數")) == 0):
            no_trade.add(day)
        elif positive < len(fields) and (otc or positive > 0):
            # TPEx placeholders with missing or nonzero volume cannot prove a halt.
            partial.add(day)
    return partial, no_trade


def _mark_conflicts(original, official):
    """Keep both sources' prices and mark each conflicting day for evaluation."""
    date_count = 0
    sample = []
    for day in sorted(original.keys() & official.keys()):
        fields = []
        for field in OHLC_FIELDS:
            observed = _number(original[day].get(field))
            expected = _number(official[day].get(field))
            if observed is None or expected is None or math.isclose(observed, expected, rel_tol=1e-7, abs_tol=.005):
                continue
            fields.append(field)
            if len(sample) < 20:
                sample.append({"date": day, "field": field, "provider_value": observed, "official_value": expected})
        if fields:
            date_count += 1
            original[day]["ohlc_conflict_fields"] = sorted(set(original[day].get("ohlc_conflict_fields") or []) | set(fields))
    return date_count, sample


def _json(response):
    if hasattr(response, "raise_for_status"):
        response.raise_for_status()
    return response.json() if hasattr(response, "json") else response


class RecoveringResearchPriceProvider(YFinanceResearchPriceProvider):
    def __init__(self, session=None, *, official_getter=None, actions_getter=None,
                 total_timeout=60, max_requests=64, clock=monotonic, source_store=None, archived_prices=None):
        self.session = session
        # Explicit frozen collection input; detached callers still compare
        # complete Yahoo rows against official prices without holding a reader.
        self.archived_prices = archived_prices
        self.official_getter = official_getter or official_request_get
        self.actions_getter = actions_getter or requests.get
        self.total_timeout = total_timeout
        self.max_requests = max_requests
        self.clock = clock
        self.deadline = None
        self.request_count = 0
        self.cache = {}
        self.twse_price_reports = {}
        self._partial_stock_prices = set()
        self._no_trade_reports = {}
        self._daily_changes = {}
        self.diagnostics = []
        self.budget_limit = None
        self.source_store = source_store if source_store is not None else store_for_session(session)

    def fetch(self, symbols, *, start_date, end_date):
        from ai_stock_sentinel.daily_radar.work_queue import durable_enabled

        supported = list(dict.fromkeys(s for s in symbols
                                       if s in {"TAIEX", "SPX"} or is_supported_taiwan_symbol(s)))
        if self.source_store is not None and durable_enabled():
            return self._fetch_source_units(supported, start_date=start_date, end_date=end_date, allow_source=True)
        if self.source_store is None:
            return self._fetch_vendor_batch(supported, start_date=start_date, end_date=end_date)
        captured = self.fetch_cached(supported, start_date=start_date, end_date=end_date)
        missing = [symbol for symbol in supported if symbol not in captured]
        for symbol, rows in self._fetch_vendor_batch(missing, start_date=start_date, end_date=end_date).items():
            if not rows:
                continue
            try:
                payload, proof = self.source_store.capture_sdk(operation="research-unadjusted-history",
                    params=self._sdk_params(symbol, start_date, end_date), fetch=lambda: {"rows": rows}, reuse=False)
                captured[symbol] = self._captured_rows(payload, proof, start_date, end_date)
            except Exception as exc:
                self.diagnostics.append({"stage": "yfinance", "error_type": type(exc).__name__, "symbols": [symbol]})
        return captured

    def _fetch_vendor_batch(self, symbols, *, start_date, end_date):
        allowed = []
        for index, symbol in enumerate(symbols):
            try:
                self._reserve_request()
            except TimeoutError as exc:
                self.diagnostics.append({"stage": "yfinance", "error_type": type(exc).__name__,
                                         "symbols": symbols[index:]})
                break
            allowed.append(symbol)
        if not allowed:
            return {}
        try:
            return super().fetch(allowed, start_date=start_date, end_date=end_date)
        except Exception as exc:
            self.diagnostics.append({"stage": "yfinance", "error_type": type(exc).__name__, "symbols": allowed})
            return {}

    @staticmethod
    def _sdk_params(symbol, start_date, end_date):
        return {"symbol": symbol, "start_date": str(start_date), "end_date": str(end_date),
                "auto_adjust": False, "actions": True}

    @staticmethod
    def _captured_rows(payload, proof, start_date, end_date):
        return [dict(row) | {"source_capture": proof} for row in payload["rows"]
                if start_date <= date.fromisoformat(row["date"]) <= end_date]

    def fetch_cached(self, symbols, *, start_date, end_date):
        return self._fetch_source_units(symbols, start_date=start_date, end_date=end_date, allow_source=False)

    def _fetch_vendor(self, symbol, *, start_date, end_date):
        self._reserve_request()
        rows = super().fetch([symbol], start_date=start_date, end_date=end_date).get(symbol, [])
        self.history_timeout()
        if not rows:
            raise RuntimeError("forward_price_provider_returned_no_data")
        return rows

    def handle_history_failure(self, symbol, exc):
        self.diagnostics.append({"stage": "yfinance", "error_type": type(exc).__name__, "symbols": [symbol]})
        return True

    def history_timeout(self):
        if self.deadline is None:
            return None
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            self.budget_limit = "deadline"
            raise _budget_exhausted()
        return min(10, remaining)

    def _fetch_source_units(self, symbols, *, start_date, end_date, allow_source):
        result = {}
        operation = "research-unadjusted-history"
        for symbol in dict.fromkeys(symbols):
            try:
                if self.source_store is None:
                    break
                params = self._sdk_params(symbol, start_date, end_date)
                captured = self.source_store.lookup_sdk(operation=operation, params=params)
                if captured is None:
                    if not allow_source:
                        continue
                    def fetch(symbol=symbol):
                        return {"rows": self._fetch_vendor(symbol, start_date=start_date, end_date=end_date)}
                    captured = self.source_store.capture_sdk(operation=operation, params=params, fetch=fetch)
                payload, proof = captured
                result[symbol] = self._captured_rows(payload, proof, start_date, end_date)
            except Exception as exc:
                self.diagnostics.append({"stage": "yfinance", "error_type": type(exc).__name__, "symbols": [symbol]})
        return result

    def _reserve_request(self):
        if self.deadline is None:
            self.deadline = self.clock() + self.total_timeout
        remaining = self.deadline - self.clock()
        if remaining <= 0 or self.request_count >= self.max_requests:
            self.budget_limit = "request_limit" if self.request_count >= self.max_requests else "deadline"
            raise _budget_exhausted()
        self.request_count += 1
        return remaining

    def _request(self, getter, url, *, params, decode=_json):
        # Only the shared index dependency gets one retry; every attempt uses
        # the same request/deadline budget as stock and corporate-action recovery.
        attempts = 2 if url == INDEX_URL and getter is self.official_getter else 1
        for attempt in range(1, attempts + 1):
            remaining = self._reserve_request()
            kwargs = {"params": params, "timeout": min(8, remaining)}
            if getter is self.official_getter and getter is official_request_get:
                kwargs["max_attempts"] = 1
            if getter is requests.get:
                kwargs["impersonate"] = "chrome"
            response = None
            try:
                response = getter(url, **kwargs)
                payload = decode(response)
            except (ValueError, requests.exceptions.RequestException, OSError) as exc:
                status = getattr(response, "status_code", None)
                headers = getattr(response, "headers", {})
                if isinstance(exc, ValueError):
                    reason = "research_source_invalid_json"
                    retryable = True
                elif status is not None:
                    reason = "research_source_http_error"
                    retryable = status in {408, 425, 429} or 500 <= status < 600
                else:
                    reason = "research_source_transport_error"
                    retryable = isinstance(exc, (requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError, OSError))
                provider_backoff = status == 429 or bool(headers.get("Retry-After"))
                will_retry = (retryable and not provider_backoff and attempt < attempts and self.clock() < self.deadline
                              and self.request_count < self.max_requests)
                self.diagnostics.append({"stage": "source_request", "source_url": url,
                    "http_status": status, "content_type": headers.get("content-type"),
                    "attempt": attempt, "will_retry": will_retry,
                    "error_type": type(exc).__name__, "reason": reason})
                if will_retry:
                    continue
                if retryable and not provider_backoff and attempt < attempts:
                    self.budget_limit = "request_limit" if self.request_count >= self.max_requests else "deadline"
                    raise _budget_exhausted() from exc
                raise ResearchSourceError(reason, retryable=retryable, http_status=status,
                    retry_after=headers.get("Retry-After")) from exc
            if self.clock() > self.deadline:
                self.budget_limit = "deadline"
                raise _budget_exhausted()
            return payload

    @contextmanager
    def _cache_report_failure(self, key):
        try:
            yield
        except (ResearchSourceError, OSError) as exc:
            if getattr(exc, "local_budget_exhausted", False):
                del self.cache[key]
            else:
                self.cache[key] = report_failure(exc)
            raise
        except ValueError as exc:
            from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
            from ai_stock_sentinel.daily_radar.work_queue import LostLease
            if isinstance(exc, (SourceDependencyBusy, LostLease)):
                del self.cache[key]
            raise

    def _cached_report(self, key):
        value = self.cache[key]
        if isinstance(value, ResearchSourceError):
            raise report_failure(value)
        return value

    def _official_month(self, symbol, month):
        key = ("prices", symbol, month)
        if key in self.cache:
            return self._cached_report(key)
        # Cache failed requests too: many candidate windows share a month.
        self.cache[key] = []
        with self._cache_report_failure(key):
            if symbol.endswith(".TWO"):
                rows, payload, source = self._tpex_stock_month(symbol, month)
                table, day_field = payload["tables"][0], "日 期"
                change_field = "漲跌" if "漲跌" in table["fields"] else "漲跌價差"
                # TPEx retains placeholder prices as None.
                inspect_raw = any(row[k] is None or row[k] <= 0 for row in rows for k in OHLC_FIELDS)
            else:
                path = (INDEX_URL if symbol == "TAIEX" else STOCK_URL).removeprefix(TWSE)
                payload, source = self.capture_twse_report(path, {
                    "response": "json", "date": month.strftime("%Y%m%d"),
                    **({} if symbol == "TAIEX" else {"stockNo": symbol.split(".")[0]}),
                })
                if (not isinstance(payload, dict) or payload.get("stat") != "OK"
                        or str(payload.get("date", ""))[:6] != month.strftime("%Y%m")):
                    raise ValueError("official_research_date_or_status_mismatch")
                if "total" in payload and (type(payload["total"]) is not int
                        or not isinstance(payload.get("data"), list) or payload["total"] != len(payload["data"])):
                    raise ValueError("official_research_incomplete_month_report")
                rows = [row | {"official_price_report": source} for row in self._twse_month_rows(symbol, payload)]
                table, day_field, change_field = payload, "日期", "漲跌價差"
                if source and (source_url := source.get("source_url")):
                    self.twse_price_reports[source_url] = payload
                # STOCK_DAY normalization drops rows with placeholder prices.
                inspect_raw = symbol != "TAIEX" and len(rows) != len(payload.get("data") or [])
            days = [date.fromisoformat(row["date"]) for row in rows]
            if len(set(days)) != len(days) or any(day.replace(day=1) != month for day in days):
                raise ValueError("official_research_row_dates_invalid")
            if inspect_raw:
                partial, no_trade = stock_session_exceptions(symbol, month, payload)
                self._partial_stock_prices.update((symbol, day) for day in partial)
                if source and source.get("source_url"):
                    self._no_trade_reports.update({(symbol, day): (source, payload) for day in no_trade})
                if symbol.endswith(".TWO") and no_trade:
                    rows = [row for row, day in zip(rows, days, strict=True) if day not in no_trade]
            fields = table.get("fields") or []
            if rows and symbol != "TAIEX" and fields.count(day_field) == fields.count(change_field) == 1:
                d, c = fields.index(day_field), fields.index(change_field)
                traded = {row["date"] for row in rows}
                for raw in table["data"]:
                    if len(raw) > max(d, c) and (day := str(_twse_trade_date(str(raw[d]).strip()))) in traded:
                        text = str(raw[c]).strip()
                        self._daily_changes[symbol, day] = _number(text) if DAILY_CHANGE.fullmatch(text) else None
        self.cache[key] = sorted(rows, key=lambda row: row["date"])
        return self.cache[key]

    def official_daily_changes(self, symbol, *, start_date, end_date):
        return {day: change for (ticker, day), change in self._daily_changes.items()
                if ticker == symbol and start_date.isoformat() <= day <= end_date.isoformat()}

    def official_no_trade_evidence(self, symbol, *, start_date, end_date):
        """Return only already captured reports, detached from the provider cache."""
        dates, reports = {}, {}
        for (ticker, day), (source, payload) in self._no_trade_reports.items():
            if ticker == symbol and start_date <= day <= end_date:
                dates[str(day)] = source
                reports[source["source_url"]] = payload
        return deepcopy((dates, reports))

    def has_partial_official_price(self, symbol, day):
        return (symbol, day) in self._partial_stock_prices

    @staticmethod
    def _twse_month_rows(symbol, payload):
        if symbol == "TAIEX":
            fields = payload.get("fields", [])
            names = ("日期", "開盤指數", "最高指數", "最低指數", "收盤指數")
            indexes = [fields.index(name) for name in names]
            rows = []
            for raw in payload.get("data", []):
                day_text = str(raw[indexes[0]])
                y, m, d = map(int, day_text.split("/"))
                rows.append({"date": date(y + 1911, m, d).isoformat(),
                             **{f: _number(raw[i]) for f, i in zip(("open", "high", "low", "close"), indexes[1:])},
                             "price_source": "twse_index_history"})
        else:
            if symbol.split(".")[0] not in str(payload.get("title", "")).split():
                raise ValueError("official_research_symbol_mismatch")
            rows = [{"date": str(bar.trade_date), "open": bar.open, "high": bar.high,
                     "low": bar.low, "close": bar.close, "price_source": "twse_stock_day"}
                    for bar in normalize_twse_stock_day_payload(payload)]
        return rows

    def _tpex_stock_month(self, symbol, month):
        code = symbol.split(".")[0]
        payload, source = self.capture_tpex_report(TPEX_STOCK_PATH,
            {"response": "json", "code": code, "date": month.strftime("%Y/%m/%d")})
        if str(payload.get("code")) != code or payload.get("date") != month.strftime("%Y%m%d"):
            raise ValueError("official_research_symbol_or_month_mismatch")
        fields = ("開盤", "最高", "最低", "收盤")
        rows = tpex_report_rows(payload, ("日 期", *fields))
        result = []
        for row in rows:
            year, month_, day = map(int, str(row["日 期"]).split("/"))
            result.append({"date": str(date(year + 1911, month_, day)), "price_source": "tpex_trading_stock",
                           "official_price_report": source,
                           **{key: _number(row[field]) for key, field in zip(OHLC_FIELDS, fields)}})
        return result, payload, source

    def official_research_history(self, symbol, *, start_date, end_date, max_rows=None):
        """Read a caller-selected stock or index window using the shared budget."""
        month = start_date.replace(day=1)
        rows = []
        while month <= end_date:
            rows.extend(row for row in self._official_month(symbol, month)
                        if start_date.isoformat() <= row["date"] <= end_date.isoformat())
            if max_rows is not None and len(rows) >= max_rows:
                return rows[:max_rows]
            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        return rows

    def capture_twse_report(self, path, params):
        return self._capture_report(TWSE, path, params)

    def capture_tpex_report(self, path, params, *, reuse=True):
        if reuse:
            return self._capture_report(TPEX, path, params)
        return self._capture_report(TPEX, path, params, reuse=False)

    def lookup_archived_tpex_cmode(self, target_date):
        if self.source_store is None:
            return None
        return self.source_store.lookup_archived_tpex_cmode(target_date)

    def _capture_report(self, origin, path, params, *, reuse=True):
        """Share official report snapshots and the existing request budget within a run."""
        url = origin + path
        report_type = list if origin == TPEX and path == TPEX_CMODE_PATH else dict
        key = ("official_report", url, tuple(sorted(params.items())))

        def fetch():
            payload = self._request(self.official_getter, url, params=params)
            if report_type is list and (
                    not isinstance(payload, list) or not payload or any(not isinstance(r, dict) for r in payload)):
                raise ValueError("twse_rights_invalid_report")
            return payload

        if not reuse or key not in self.cache:
            self.cache[key] = None
            with self._cache_report_failure(key):
                if self.source_store is not None:
                    captured = self.source_store.capture(provider="twse" if origin == TWSE else "tpex",
                        url=url, params=params, fetch=fetch, reuse=reuse)
                    if not isinstance(captured[0], report_type):
                        raise ValueError("twse_rights_invalid_report")
                    self.cache[key] = captured
                    return captured
                payload = fetch()
                if not isinstance(payload, report_type):
                    raise ValueError("twse_rights_invalid_report")
                encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
                self.cache[key] = payload, {
                    "source_url": f"{url}?{urlencode(params)}",
                    "captured_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "snapshot_sha256": sha256(encoded).hexdigest(),
                }
        captured = self._cached_report(key)
        if captured is None:
            raise ValueError("twse_rights_report_unavailable")
        return captured

    def capture_rights_disclosures(self, symbol, target):
        from ai_stock_sentinel.daily_radar import disclosed_rights
        from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

        params = {"step": "1", "firstin": "1", "off": "1", "TYPEK": "sii", "co_id": symbol.split(".")[0],
                  "year": str(target.year - 1911), "month": f"{target.month:02}", "b_date": "01",
                  "e_date": f"{target.day:02}"}
        def fetch():
            return self._request(self.actions_getter, disclosed_rights.URL, params=params,
                                 decode=lambda response: disclosed_rights.report_payload(response, stock_code=params["co_id"]))
        if self.source_store is not None:
            return self.source_store.capture(provider="mops_rights", url=disclosed_rights.URL, params=params, fetch=fetch)
        payload = fetch()
        return payload, {"source_url": f"{disclosed_rights.URL}?{urlencode(params)}", "snapshot_sha256": fingerprint(payload)}

    def capture_split_day(self, symbol, day):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        start = datetime.combine(day, time.min, TAIPEI)
        params = {"period1": int(start.timestamp()), "period2": int((start + timedelta(days=1)).timestamp()),
                  "interval": "1d", "events": "div,splits"}
        def fetch():
            return self._request(self.actions_getter, url, params=params)
        if self.source_store is not None:
            return self.source_store.capture(provider="yahoo_chart_events", url=url, params=params, fetch=fetch)
        from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
        payload = fetch()
        return payload, {"provider": "yahoo_chart_events", "source_url": f"{url}?{urlencode(params)}",
                         "captured_at": datetime.now(timezone.utc).isoformat(), "snapshot_sha256": fingerprint(payload)}

    def _actions(self, symbol, start, end):
        key = ("actions", symbol, start, end)
        if key in self.cache:
            return self.cache[key]
        self.cache[key] = None
        query_start = start - timedelta(days=7)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        params = {"period1": int(datetime.combine(query_start, time.min, TAIPEI).timestamp()),
                  "period2": int(datetime.combine(end + timedelta(days=1), time.min, TAIPEI).timestamp()),
                  "interval": "1d", "events": "div,splits"}
        proof = None
        if self.source_store is not None:
            payload, proof = self.source_store.capture(provider="yahoo_chart_events", url=url, params=params,
                fetch=lambda: self._request(self.actions_getter, url, params=params))
        else:
            payload = self._request(self.actions_getter, url, params=params)
        chart = payload.get("chart", {})
        if chart.get("error") or len(chart.get("result") or []) != 1:
            raise ValueError("research_corporate_action_response_invalid")
        data = chart["result"][0]
        meta = data.get("meta", {})
        observed = datetime.fromtimestamp(meta.get("regularMarketTime", 0), TAIPEI)
        covered_dates = [datetime.fromtimestamp(stamp, TAIPEI).date() for stamp in data.get("timestamp", [])]
        if (meta.get("symbol") != symbol or meta.get("exchangeTimezoneName") != "Asia/Taipei"
                or not covered_dates or min(covered_dates) > start or max(covered_dates) < end
                or observed < datetime.combine(end, time(13, 30), TAIPEI)):
            raise ValueError("research_corporate_action_coverage_unverified")
        events = data.get("events", {})
        by_date = {}
        for kind in ("dividends", "splits"):
            for event in events.get(kind, {}).values():
                day = datetime.fromtimestamp(event["date"], TAIPEI).date().isoformat()
                if kind == "dividends":
                    amount = _number(event.get("amount"))
                else:
                    numerator, denominator = _number(event.get("numerator")), _number(event.get("denominator"))
                    amount = numerator / denominator if numerator and numerator > 0 and denominator and denominator > 0 else None
                if amount is None or amount < 0:
                    raise ValueError("research_corporate_action_value_invalid")
                by_date.setdefault(day, {})[kind] = amount
        result = {"events": by_date, "start_date": str(start), "end_date": str(end),
                  "covered_dates": sorted({str(day) for day in covered_dates}),
                  "query_start_date": str(query_start),
                  "observed_at": observed.isoformat()}
        if proof is not None:
            result["source_capture"] = proof
        self.cache[key] = result
        return result

    def _archive_prices(self, symbol, required):
        if self.archived_prices is not None:
            return {day: dict(row) for day, row in self.archived_prices.get(symbol, {}).items()
                    if str(min(required)) <= day <= str(max(required))}
        def load(reader):
            return {str(row.trade_date): {"date": str(row.trade_date),
                **{f: float(getattr(row, f)) for f in OHLC_FIELDS},
                "price_source": row.source_dataset}
                for row in get_taiwan_daily_bars(reader, symbols=[symbol],
                    start_date=min(required), end_date=max(required), final_only=True)}

        # An idle caller has no transaction to share. Own and close this archive
        # read before HTTP; never release an active transaction belonging to it.
        if isinstance(self.session, Session) and not self.session.in_transaction():
            with Session(self.session.get_bind()) as reader:
                return load(reader)
        return load(self.session)

    def repair(self, prices_by_symbol, *, required_dates_by_symbol, as_of_date):
        result = {s: [dict(row) for row in rows] for s, rows in prices_by_symbol.items()}
        for symbol, requested in required_dates_by_symbol.items():
            if symbol != "TAIEX" and not is_supported_taiwan_symbol(symbol):
                continue
            required = sorted({d for d in requested if d <= as_of_date})
            if not required:
                continue
            original = {str(r["date"])[:10]: r for r in result.get(symbol, [])}
            missing = [d for d in required if not _complete(original.get(str(d), {}))
                       or original[str(d)].get("corporate_actions_checked") is not True]
            has_archive = self.session is not None or self.archived_prices is not None
            if not missing and (not has_archive or symbol == "TAIEX"):
                continue
            stage = "official_prices"
            conflicting_prices = []
            conflict_date_count = 0
            try:
                official = {}
                if has_archive and symbol != "TAIEX":
                    official = self._archive_prices(symbol, required)
                # Archived overlaps are authoritative even if a different date
                # requires a remote request that fails or overlaps the archive.
                conflict_date_count, conflicting_prices = _mark_conflicts(original, official)
                if conflict_date_count:
                    raise ValueError("research_official_price_conflict")
                if not missing:
                    continue
                unresolved = [d for d in missing if str(d) not in official]
                if symbol.endswith(".TWO") and unresolved:
                    # Reuse market-level official reports, cached across symbols.
                    from ai_stock_sentinel.daily_radar.market_bar_provider import OfficialTaiwanMarketBarProvider
                    for day in unresolved:
                        key = ("otc", day)
                        if key not in self.cache:
                            self.cache[key] = []
                            def getter(url, **kwargs):
                                return self._request(self.official_getter, url, params=kwargs["params"])
                            self.cache[key] = OfficialTaiwanMarketBarProvider(request_get=getter, max_attempts=1).fetch_market(market="TWO", trade_date=day)
                        for bar in self.cache[key]:
                            if bar.symbol == symbol:
                                official[str(day)] = {"date": str(day), **{f: float(getattr(bar, f)) for f in ("open", "high", "low", "close")}, "price_source": bar.source_dataset}
                else:
                    months = {d.replace(day=1) for d in unresolved}
                    if symbol == "TAIEX":
                        month = min(required).replace(day=1)
                        while month <= max(required):
                            months.add(month)
                            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
                    for month in sorted(months):
                        for row in self._official_month(symbol, month):
                            if min(required) <= date.fromisoformat(row["date"]) <= max(required):
                                official.setdefault(row["date"], row)
                    if symbol == "TAIEX":
                        missing = sorted(set(missing) | {date.fromisoformat(day) for day in official if day not in original})
                conflict_date_count, conflicting_prices = _mark_conflicts(original, official)
                if conflict_date_count:
                    raise ValueError("research_official_price_conflict")
                stage = "corporate_actions"
                actions = self._actions(symbol, min(required), max(required)) if symbol != "TAIEX" else None
                if symbol != "TAIEX" and actions is None:
                    raise ValueError("research_corporate_action_coverage_unverified")
                if actions and any(str(day) not in actions["covered_dates"]
                                   for day in missing if _complete(official.get(str(day), {}))):
                    raise ValueError("research_corporate_action_coverage_unverified")
                for day in missing:
                    row = official.get(str(day))
                    if row is None or not _complete(row):
                        continue
                    event = actions["events"].get(str(day), {}) if actions else {}
                    original[str(day)] = dict(row) | {"price_basis": "unadjusted_price",
                        "corporate_actions_checked": True, "dividends": event.get("dividends", 0),
                        "stock_splits": event.get("splits", 0),
                        "corporate_action_source": "yahoo_chart_events" if actions else "index_not_applicable",
                        "corporate_action_coverage": actions,
                        "source_date": str(day)}
                self.diagnostics.append({"symbol": symbol, "stage": "recovery", "recovered_dates":
                    [str(d) for d in missing if _complete(original.get(str(d), {})) and original[str(d)].get("corporate_actions_checked") is True]})
            except Exception as exc:
                diagnostic = {"symbol": symbol, "stage": stage, "error_type": type(exc).__name__,
                                         "reason": str(exc) if str(exc).startswith(("research_", "official_research_")) else type(exc).__name__,
                                         "missing_dates": [str(d) for d in missing]}
                if conflicting_prices:
                    diagnostic["conflicting_prices"] = conflicting_prices
                    diagnostic["conflict_date_count"] = conflict_date_count
                if str(exc) == "research_recovery_budget_exhausted":
                    diagnostic["budget_limit"] = self.budget_limit
                self.diagnostics.append(diagnostic)
            result[symbol] = [original[d] for d in sorted(original)]
        return result
