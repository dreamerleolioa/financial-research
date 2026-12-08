"""Prove stock distributions and cash-reduction halts for next-open skips."""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from math import isclose
import re
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import numpy as np

from ai_stock_sentinel.calibration import twse_rights_recovery as rights
from ai_stock_sentinel.calibration.forward_validation import number


PROVENANCE_KEY = "official_corporate_action"
STOCK_DISTRIBUTION = "stock_distribution_in_window"
CASH_REDUCTION_HALT = "cash_reduction_halt_in_window"
TERMINAL_REASONS = frozenset({STOCK_DISTRIBUTION, CASH_REDUCTION_HALT})
EVIDENCE_VERSION = "next-open-official-corporate-action-v1"
TPEX_DISTRIBUTIONS = "/www/zh-tw/bulletin/exDailyQ"
TPEX_REDUCTIONS = "/www/zh-tw/bulletin/revivt"
TWSE_REDUCTION_DETAIL = "/rwd/zh/reducation/TWTAVUDetail"
REDUCTION_PRECISION_VERSION = "next-open-verified-reduction-precision-v2"
PRECISION_VERSION = "bounded-distribution-decimals-v1"
# A displayed 0.1 share per thousand can round by at most 0.05 share.
# Cap the 7/6-decimal precision observed in Yahoo ratios/dividends;
# a coarser representation must not widen these bounds.
MAX_OFFICIAL_SHARE_ROUNDING = Decimal("0.05")
MAX_PROVIDER_RATIO_ROUNDING = Decimal("0.00000005")
MAX_CASH_ROUNDING = Decimal("0.0000005")


@dataclass(frozen=True)
class DistributionTerms:
    shares_per_thousand: str
    cash_per_share: str


@dataclass(frozen=True)
class CompanionCashIssue:
    effective_date: date
    previous_close: float
    subscription_price: float
    subscription_shares_per_thousand: float
    source: dict


@dataclass(frozen=True)
class Action:
    reason: str
    effective_date: date
    share_ratio: float
    cash_per_share: float
    previous_close: float
    halt_start: date | None = None
    distribution_terms: DistributionTerms | None = None
    reduction_shares_per_thousand: str | None = None
    companion_cash_issues: tuple[CompanionCashIssue, ...] = ()


def _numeric(value):
    parsed = number(str(value).replace(",", ""))
    if parsed is None or parsed < 0:
        raise ValueError("official_corporate_action_invalid_terms")
    return parsed


def _decimal_text(value, unit=None):
    text = str(value).strip()
    if unit is not None:
        rights._amount(text, unit)
        text = text[:-len(unit)].strip()
    text = text.replace(",", "")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError("official_corporate_action_invalid_terms")
    _numeric(text)
    return text


def _distribution(day, shares, cash, previous_close, *, units=False):
    terms = DistributionTerms(_decimal_text(shares, "股" if units else None),
                              _decimal_text(cash, "元／股" if units else None))
    return Action(STOCK_DISTRIBUTION, day, float(1 + Decimal(terms.shares_per_thousand) / 1000),
                  float(terms.cash_per_share), _numeric(previous_close), distribution_terms=terms)


def _rounding_radius(text, cap):
    value = Decimal(text)
    # Integer/zero values do not justify widening an exact event (e.g. no cash).
    if value == 0 or value.as_tuple().exponent >= 0:
        return Decimal(0)
    return min(Decimal(1).scaleb(value.as_tuple().exponent) / 2, cap)


def _distribution_match(observed, official, official_radius, provider_cap):
    value = Decimal(str(observed))
    if official == 0:
        return value == 0, Decimal(0)
    tolerance = official_radius + _rounding_radius(str(observed), provider_cap)
    return abs(value - official) <= tolerance, tolerance


def _twse_action(symbol, sessions, capture):
    code = symbol.split(".")[0]
    params = {"response": "json", "startDate": sessions[0].strftime("%Y%m%d"),
              "endDate": sessions[-1].strftime("%Y%m%d")}
    listing, source = capture(rights.EX_RIGHTS, params)
    events = [(day, row) for day, row in rights.dated_market_rows(listing, params, "資料日期",
              ["除權息前收盤價", "權/息", "詳細資料"], path=rights.EX_RIGHTS, source=source) if str(row["股票代號"]).strip() == code]
    sources = [source]
    reductions = []
    for path in (rights.REDUCTION, rights.FACE_VALUE):
        report, report_source = capture(path, params)
        fields = ["停止買賣前收盤價格", "減資原因", "詳細資料"] if path == rights.REDUCTION else []
        rows = rights.dated_market_rows(report, params, "恢復買賣日期", fields, path=path, source=report_source,
                                      allow_empty_status=path == rights.REDUCTION)
        matched = [(day, row) for day, row in rows if str(row["股票代號"]).strip() == code]
        if path == rights.FACE_VALUE and matched:
            return None, []
        reductions.extend(matched)
        sources.append(report_source)
    if reductions:
        if len(events) + len(reductions) != 1:
            return None, []
        resume, notice = reductions[0]
        action, detail_source = _twse_reduction(code, resume, notice, capture)
        return action, [*sources, detail_source] if action is not None else []
    if not events or len({day for day, _ in events}) != len(events):
        return None, []

    dividend = "(每股配發現金股利)除息"
    free = "A. 按普通股股東持股比例每千股無償配股"
    bonus_field = "B. 員工紅利轉增資"
    issued_field = "C. (有償) 現金增資"
    sub_price_field = "每股認購金額"
    sub_shares_field = "按股東持股比例每千股認購"
    other = {bonus_field: "股", issued_field: "股", sub_price_field: "元／股", sub_shares_field: "股"}

    distributions = []
    companion_issues = []
    detail_sources = []
    for day, notice in events:
        if notice["權/息"] not in {"權", "權息"}:
            return None, []
        if str(notice["詳細資料"]).strip() != f"{code},{day:%Y%m%d}":
            raise ValueError("official_corporate_action_identity_mismatch")
        detail, detail_source = capture(rights.RIGHTS_DETAIL,
            {"response": "json", "STK_NO": code, "T1": day.strftime("%Y%m%d")})
        terms = rights._report_rows(detail, ["股票代號", dividend, free, *other])
        if len(terms) != 1 or str(terms[0]["股票代號"]).strip() != code:
            raise ValueError("official_corporate_action_identity_mismatch")
        row = terms[0]
        shares = rights._amount(row[free], "股")
        cash = rights._amount(row[dividend], "元／股")
        bonus = rights._amount(row[bonus_field], "股")
        issued = rights._amount(row[issued_field], "股")
        sub_price = rights._amount(row[sub_price_field], "元／股")
        sub_shares = rights._amount(row[sub_shares_field], "股")
        if (shares > 0 and (cash > 0) == (notice["權/息"] == "權息")
                and not any((bonus, issued, sub_price, sub_shares))):
            distributions.append(_distribution(day, row[free], row[dividend], notice["除權息前收盤價"], units=True))
            detail_sources.append(detail_source)
        elif (notice["權/息"] == "權" and shares == 0 and cash == 0 and bonus == 0
              and min(issued, sub_price, sub_shares) > 0):
            companion_issues.append(CompanionCashIssue(day, _numeric(notice["除權息前收盤價"]),
                                                      sub_price, sub_shares, detail_source))
            detail_sources.append(detail_source)
        else:
            return None, []
    if len(distributions) != 1:
        return None, []
    action = distributions[0]
    if companion_issues:
        action = replace(action, companion_cash_issues=tuple(companion_issues))
    return action, [*sources, *detail_sources]


def _twse_reduction(code, resume, notice, capture):
    if notice["減資原因"] != "退還股款":
        return None, None
    identifier, filed = (field.strip() for field in str(notice["詳細資料"]).split(","))
    if identifier != code or len(filed) != 8 or not filed.isascii() or not filed.isdecimal():
        raise ValueError("official_corporate_action_identity_mismatch")
    detail, source = capture(TWSE_REDUCTION_DETAIL, {"response": "json", "STK_NO": code, "FILE_DATE": filed})
    stop, shares, refund = "停止買賣日期：", "每壹仟股換發新股票：", "每股退還股款："
    other = {"原股每股配發現金股利：": "元/股", "減資並(有償)現金增資：": "股",
             "每股認購金額：": "元/股", "按股東持股比例每千股認購：": "股"}
    rows = rights._report_rows(detail, ["股票代號：", stop, shares, refund, *other])
    if len(rows) != 1 or str(rows[0]["股票代號："]).strip() != code:
        raise ValueError("official_corporate_action_identity_mismatch")
    row = rows[0]
    stop_date = _roc_date(row[stop])
    if filed > stop_date.strftime("%Y%m%d") or any(rights._amount(row[f], unit) for f, unit in other.items()):
        return None, None
    action = _cash_reduction(resume, stop_date, rights._amount(row[shares], "股") / 1000,
                            rights._amount(row[refund], "元/股"), notice["停止買賣前收盤價格"])
    return replace(action, reduction_shares_per_thousand=_decimal_text(row[shares], "股")), source


class _DetailCells(HTMLParser):
    """Read only text from the exchange's inline detail table."""

    def __init__(self, html):
        super().__init__()
        self.cells = []
        self.cell = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"th", "td"}:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self.cell is not None:
            self.cells.append("".join(self.cell).strip())
            self.cell = None

    def terms(self):
        keys = self.cells[::2]
        if len(self.cells) % 2 or len(keys) != len(set(keys)):
            raise ValueError("official_corporate_action_invalid_reduction_detail")
        return dict(zip(keys, self.cells[1::2]))


def _roc_date(value):
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]{3}(?:/[0-9]{2}/[0-9]{2}|[0-9]{4})", text):
        raise ValueError("official_corporate_action_invalid_date")
    text = text.replace("/", "")
    return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:]))


def _tpex_events(capture, path, sessions, code, date_field, code_field, fields):
    start, end = sessions[0], sessions[-1]
    params = {"response": "json", "startDate": start.strftime("%Y/%m/%d"),
              "endDate": end.strftime("%Y/%m/%d")}
    payload, source = capture(path, params)
    if payload.get("date") != f"{start:%Y%m%d}~{end:%Y%m%d}":
        raise ValueError("official_corporate_action_unverified_report_range")
    rows = tpex_report_rows(payload, [date_field, code_field, *fields])
    events = [(_roc_date(row[date_field]), row) for row in rows if str(row[code_field]).strip() == code]
    if any(not start <= day <= end for day, _ in events):
        raise ValueError("official_corporate_action_unverified_report_range")
    return events, source


def tpex_report_rows(payload, fields):
    tables = payload.get("tables")
    if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
        raise ValueError("official_tpex_invalid_report")
    table = tables[0]
    rows = rights._report_rows(table | {"stat": payload.get("stat")}, fields)
    count = table.get("totalCount")
    if type(count) is not int or count != len(rows):
        raise ValueError("official_tpex_incomplete_report")
    return rows


def _tpex_action(symbol, sessions, capture):
    code = symbol.split(".")[0]
    cash_issue = ("現金增資股數", "現金增資認購價", "按持股比例仟股認購")
    distributions, distribution_source = _tpex_events(capture, TPEX_DISTRIBUTIONS, sessions, code,
        "除權息日期", "代號", ["除權息前收盤價", "權/息", "現金股利", "每仟股無償配股", *cash_issue])
    reductions, reduction_source = _tpex_events(capture, TPEX_REDUCTIONS, sessions, code,
        "恢復買賣日期", "股票代號", ["最後交易日之收盤價格", "減資原因", "詳細資料"])
    sources = [distribution_source, reduction_source]
    if len(distributions) + len(reductions) != 1:
        return None, []
    if distributions:
        day, row = distributions[0]
        shares = _numeric(row["每仟股無償配股"])
        cash = _numeric(row["現金股利"])
        if (row["權/息"] not in {"除權", "除權息"} or shares <= 0
                or (cash > 0) != (row["權/息"] == "除權息") or any(_numeric(row[f]) for f in cash_issue)):
            return None, []
        return _distribution(day, row["每仟股無償配股"], row["現金股利"], row["除權息前收盤價"]), sources

    resume, row = reductions[0]
    action = _tpex_reduction(symbol, resume, row)
    return action, sources if action is not None else []


def _tpex_reduction(symbol, resume, row):
    """Parse the same reduction terms in range inventories and event lookups."""
    code = symbol.split('.')[0]
    if row["減資原因"] != "現金減資":
        return None
    detail = _DetailCells(str(row["詳細資料"])).terms()
    if (detail["股票代號/股票名稱:"].split("/")[0].strip() != code
            or _roc_date(detail["恢復買賣日期:"]) != resume):
        raise ValueError("official_corporate_action_identity_mismatch")
    if any(detail[key] != "NA" for key in ("現金增資總股數:", "現金增資認購價:", "現金增資配股率:")):
        return None
    ratio = rights._amount(detail["每壹仟股換發新股票:"], "股") / 1000
    refund = rights._amount(detail["每股退還股款:"], "元/股")
    stop = _roc_date(detail["停止買賣日期:"])
    return _cash_reduction(resume, stop, ratio, refund, row["最後交易日之收盤價格"])


def _cash_reduction(resume, stop, ratio, refund, previous_close):
    if not 0 < ratio < 1 or refund <= 0 or stop >= resume:
        raise ValueError("official_corporate_action_invalid_terms")
    return Action(CASH_REDUCTION_HALT, resume, ratio, refund, _numeric(previous_close), stop)


def reduction_precision(payload, symbol, day, shares, split, cash):
    """Compare the original Yahoo unit and shortest binary32 decimal, before division."""
    zone = ZoneInfo("Asia/Taipei")
    try:
        chart = payload["chart"]
        record, = chart["result"]
        if (chart["error"] is not None or record["meta"]["symbol"] != symbol
                or record["meta"]["exchangeTimezoneName"] != zone.key):
            return None
        if set(record["events"]) != {"splits", "dividends"}:
            return None
        (split_key, event), = record["events"]["splits"].items()
        (refund_key, refund), = record["events"]["dividends"].items()
        stamp = event["date"]
        if (record["timestamp"] != [stamp] or split_key != str(stamp) or refund_key != split_key
                or datetime.fromtimestamp(stamp, zone).date() != day
                or refund["date"] != stamp or number(refund["amount"]) != cash or not cash):
            return None
        # Compare the canonical decimal itself, not just two values in the same float bin.
        canonical = np.format_float_positional(np.float32(shares), unique=True, trim="-")
        numerator = Decimal(str(event["numerator"]))
        if (event["denominator"] != 1000 or event["splitRatio"] != canonical + ":1000"
                or numerator != Decimal(canonical) or numerator / 1000 != Decimal(str(split))):
            return None
        return {"policy_version": "yahoo-reduction-per-thousand-binary32-v1",
                "official_shares_per_thousand": shares, "numerator": event["numerator"],
                "denominator": event["denominator"], "splitRatio": event["splitRatio"], "date": str(day)}
    except (AttributeError, ArithmeticError, KeyError, OSError, TypeError, ValueError):
        return None


def valid_split_receipt(raw, source, symbol, day):
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
    try:
        url = urlsplit(source["source_url"])
        start = datetime.combine(day, time.min, ZoneInfo("Asia/Taipei"))
        query = {"period1": [str(int(start.timestamp()))], "period2": [str(int((start + timedelta(days=1)).timestamp()))],
                 "interval": ["1d"], "events": ["div,splits"]}
        return (url.scheme == "https" and url.netloc == "query1.finance.yahoo.com" and not url.fragment
                and url.path == f"/v8/finance/chart/{symbol}" and parse_qs(url.query, keep_blank_values=True) == query
                and datetime.fromisoformat(source["captured_at"]).tzinfo is not None
                and source["snapshot_sha256"] == fingerprint(raw))
    except (KeyError, TypeError, ValueError):
        return False


def verified_reduction_precision(proof, event):
    if not isinstance(proof, dict):
        return False
    try:
        raw, source = proof["chart"], proof["source"]
        day = date.fromisoformat(proof["date"])
        if (proof["date"] not in (event["halt_start"], event["effective_date"])
                or not valid_split_receipt(raw, source, event["symbol"], day)
                or float(Decimal(proof["official_shares_per_thousand"]) / 1000) != event["share_ratio"]):
            return False
        verified = reduction_precision(raw, event["symbol"], day, proof["official_shares_per_thousand"],
                                       Decimal(str(proof["numerator"])) / 1000, event["cash_per_share"])
        return verified is not None and proof == verified | {"chart": raw, "source": source}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def valid_precision_version(proof, event, reason):
    if proof.get("evidence_version") == REDUCTION_PRECISION_VERSION:
        return reason == CASH_REDUCTION_HALT and verified_reduction_precision(proof.get("reduction_precision"), event)
    return proof.get("evidence_version") == EVIDENCE_VERSION and "reduction_precision" not in proof


def _match_ohlc(row, reference, factor=1, tolerance=0.005):
    return all(isclose(row[field], reference[field] * factor, rel_tol=1e-7, abs_tol=tolerance)
               for field in rights.OHLC)


def prove_window(symbol, signal, window_days, as_of_date, *, yahoo_rows, benchmark_rows, marked_rows, provider):
    """Return evidence only when every discrepancy and missing session is explained."""
    index_rows = provider.official_research_history("TAIEX", start_date=signal, end_date=as_of_date,
                                                    max_rows=window_days + 1)
    expected = tuple(date.fromisoformat(row["date"]) for row in index_rows)
    if len(expected) != window_days + 1 or expected[0] != signal:
        raise ValueError("official_corporate_action_incomplete_calendar")
    sessions = expected[1:]
    target = sessions[-1]
    official_index = rights._daily_rows(index_rows, expected, "twse_index_history")
    listed = symbol.endswith(".TW")
    capture = provider.capture_twse_report if listed else provider.capture_tpex_report
    action, sources = (_twse_action if listed else _tpex_action)(symbol, sessions, capture)
    if action is None:
        return None
    if action.effective_date not in sessions or (action.halt_start and action.halt_start not in sessions):
        raise ValueError("official_corporate_action_event_outside_sessions")
    days = {str(day) for day in expected}
    halt = {str(day) for day in sessions if action.halt_start and action.halt_start <= day < action.effective_date}
    active = [day for day in expected if str(day) not in halt]
    official_stock = rights._daily_rows(
        provider.official_research_history(symbol, start_date=signal, end_date=target),
        active, "twse_stock_day" if listed else "tpex_trading_stock")
    benchmark = [row for row in benchmark_rows if str(signal) <= row["date"] <= str(target)]
    if len(benchmark) != len(days) or {row["date"] for row in benchmark} != days or any(
            row.get("ohlc_conflict_fields") or
            any(number(row.get(f)) is None for f in rights.OHLC)
            or not _match_ohlc({f: number(row[f]) for f in rights.OHLC}, official_index[row["date"]])
            for row in benchmark):
        raise ValueError("official_corporate_action_unexplained_benchmark")
    if any(row.get("date") in halt and (number(row.get("volume")) != 0 or row.get("ohlc_conflict_fields"))
           for row in yahoo_rows):
        raise ValueError("official_corporate_action_unverified_halt")
    active_days = set(official_stock)
    yahoo = rights._daily_rows((row for row in yahoo_rows if row.get("date") in active_days), active, "yfinance")
    event_date = str(action.effective_date)
    previous = max(day for day in official_stock if day < event_date)
    if not isclose(official_stock[previous]["close"], action.previous_close, rel_tol=0, abs_tol=0.005):
        raise ValueError("official_corporate_action_reference_close_mismatch")
    adjusted = []
    reduction_proof = None
    precision = None
    if action.distribution_terms is not None:
        terms = action.distribution_terms
        official_ratio = 1 + Decimal(terms.shares_per_thousand) / 1000
        ratio_radius = _rounding_radius(terms.shares_per_thousand, MAX_OFFICIAL_SHARE_ROUNDING) / 1000
        cash_radius = _rounding_radius(terms.cash_per_share, MAX_CASH_ROUNDING)
        precision = {"policy_version": PRECISION_VERSION,
                     "official_terms": {"shares_per_thousand": terms.shares_per_thousand,
                                        "cash_per_share": terms.cash_per_share},
                     "provider_share_ratio": None, "provider_cash_per_share": None,
                     "share_ratio_tolerance": None, "cash_per_share_tolerance": None}
    event_days = {event_date}
    if action.halt_start:
        event_days.add(str(action.halt_start))
    split_seen = cash_seen = False
    for row in yahoo_rows:
        day = row.get("date")
        split, cash = number(row.get("stock_splits")), number(row.get("dividends"))
        if day not in days:
            if (isinstance(day, str) and str(signal) < day < str(target)
                    and (number(row.get("volume")) != 0 or split not in (0, 1) or cash != 0)):
                raise ValueError("official_corporate_action_unverified_market_session")
            continue
        has_split, has_cash = split not in (0, 1), cash != 0
        split_matches = split is not None and isclose(split, action.share_ratio)
        cash_matches = cash is not None and isclose(cash, action.cash_per_share)
        if (has_split and not split_matches and action.reduction_shares_per_thousand is not None
                and day in event_days and not split_seen and has_cash and cash == action.cash_per_share
                and callable(getattr(provider, "capture_split_day", None))):
            raw_event, receipt = provider.capture_split_day(symbol, date.fromisoformat(day))
            reduction_proof = reduction_precision(raw_event, symbol, date.fromisoformat(day),
                                                  action.reduction_shares_per_thousand, split, cash)
            if reduction_proof and valid_split_receipt(raw_event, receipt, symbol, date.fromisoformat(day)):
                reduction_proof.update(source=receipt, chart=raw_event)
                split_matches = True
        if precision is not None:
            if has_split and split is not None:
                split_matches, tolerance = _distribution_match(split, official_ratio, ratio_radius,
                                                               MAX_PROVIDER_RATIO_ROUNDING)
                precision.update(provider_share_ratio=split, share_ratio_tolerance=str(tolerance))
                precision["provider_cash_per_share"] = cash
            if has_cash and cash is not None:
                cash_matches, tolerance = _distribution_match(cash, Decimal(terms.cash_per_share), cash_radius,
                                                              MAX_CASH_ROUNDING)
                precision.update(provider_cash_per_share=cash, cash_per_share_tolerance=str(tolerance))
        if (has_split and (day not in event_days or split_seen or split is None
                           or not split_matches)
                or has_cash and (day not in event_days or cash_seen or cash is None
                                 or not cash_matches)):
            raise ValueError("official_corporate_action_provider_event_mismatch")
        split_seen |= has_split
        cash_seen |= has_cash
    if action.reason == STOCK_DISTRIBUTION and not split_seen:
        raise ValueError("official_corporate_action_provider_event_mismatch")
    price_ratio = precision["provider_share_ratio"] if precision is not None else action.share_ratio
    factor = 1 / price_ratio
    if precision is not None:
        precision["price_share_ratio"] = price_ratio
    companion_factors = []
    companion_evidence = []
    seen_dates = {action.effective_date}
    for issue in sorted(action.companion_cash_issues, key=lambda issue: issue.effective_date):
        if issue.effective_date in seen_dates:
            return None
        seen_dates.add(issue.effective_date)
        if issue.effective_date not in sessions:
            raise ValueError("official_corporate_action_event_outside_sessions")
        issue_date = str(issue.effective_date)
        prev_day = max(d for d in official_stock if d < issue_date)
        if issue.previous_close <= 0 or not isclose(official_stock[prev_day]["close"], issue.previous_close,
                                                    rel_tol=0, abs_tol=0.005):
            raise ValueError("official_corporate_action_reference_close_mismatch")
        rate = issue.subscription_shares_per_thousand / 1000
        issue_factor = (issue.previous_close + issue.subscription_price * rate) / (1 + rate) / issue.previous_close
        companion_factors.append((issue_date, issue_factor))
        companion_evidence.append({
            "effective_date": issue_date, "previous_close": issue.previous_close,
            "subscription_price": issue.subscription_price,
            "subscription_shares_per_thousand": issue.subscription_shares_per_thousand, "source": issue.source,
        })
    explained = set()
    for day, observed in sorted(yahoo.items()):
        raw = official_stock[day]
        if observed.get("volume") == 0:
            raise ValueError("official_corporate_action_missing_trade")
        if _match_ohlc(observed, raw):
            continue
        expected_factor = factor if day < event_date else 1.0
        for issue_date, issue_factor in companion_factors:
            if day < issue_date:
                expected_factor *= issue_factor
        if expected_factor == 1.0 or not _match_ohlc(observed, raw, expected_factor, tolerance=0.00005):
            raise ValueError("official_corporate_action_unexplained_price")
        if day != str(signal):
            explained.add(day)
            if day < event_date:
                adjusted.append(day)
    flags = {row["date"] for row in marked_rows
             if str(signal) < row["date"] <= str(target) and row.get("ohlc_conflict_fields")}
    if not (adjusted or halt) or not flags.issubset(explained):
        raise ValueError("official_corporate_action_unexplained_conflict")
    price_sources = {
        row["official_price_report"]["source_url"]: row["official_price_report"]
        for row in (*official_stock.values(), *official_index.values())
    }
    return action.reason, {
        "evidence_version": REDUCTION_PRECISION_VERSION if reduction_proof else EVIDENCE_VERSION,
        "event": {"symbol": symbol, "effective_date": event_date, "share_ratio": action.share_ratio,
                  "type": "cash_reduction" if action.halt_start else "stock_distribution",
                  "previous_close": action.previous_close,
                  "cash_per_share": action.cash_per_share,
                  "halt_start": str(action.halt_start) if action.halt_start else None},
        "sources": [*sources, *price_sources.values()],
        **({"companion_cash_issues": companion_evidence} if companion_evidence else {}),
        "session_dates": [str(day) for day in sessions],
        "halt_dates": sorted(halt),
        "yahoo_adjusted_dates": adjusted,
        **({"reduction_precision": reduction_proof} if reduction_proof else {}),
        **({"distribution_precision": precision} if precision is not None else {}),
    }
