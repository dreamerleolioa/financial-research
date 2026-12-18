"""Prove stock distributions and capital-reduction halts for next-open skips."""

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from itertools import combinations
from math import isclose, prod
import re
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import numpy as np

from ai_stock_sentinel.calibration import twse_rights_recovery as rights
from ai_stock_sentinel.calibration.forward_validation import number


PROVENANCE_KEY = "official_corporate_action"
STOCK_DISTRIBUTION = "stock_distribution_in_window"
CASH_REDUCTION_HALT = "cash_reduction_halt_in_window"
LOSS_REDUCTION_HALT = "loss_reduction_halt_in_window"
REDUCTION_TYPES = {CASH_REDUCTION_HALT: "cash_reduction", LOSS_REDUCTION_HALT: "loss_reduction"}
REDUCTION_REASONS = {kind: reason for reason, kind in REDUCTION_TYPES.items()}
TERMINAL_REASONS = frozenset({STOCK_DISTRIBUTION, *REDUCTION_TYPES})
RESUMPTION_PRICE_FIELDS = (
    "恢復買賣參考價", "恢復買賣參考價格", "恢復買賣開始交易參考價格", "恢復買賣開始交易參考價",
    "開始交易參考價", "開始交易參考價格", "減資恢復買賣開始日參考價格",
)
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
ADJUSTED_PRICE_TOLERANCE = 0.00005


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
class CompanionCashDividend:
    effective_date: date
    previous_close: float
    cash_per_share: float
    cash_terms: str
    source: dict
    detail: dict

    def evidence(self):
        return {"effective_date": str(self.effective_date), "previous_close": self.previous_close,
                "cash_per_share": self.cash_per_share, "source": self.source}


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
    companion_cash_dividends: tuple[CompanionCashDividend, ...] = ()

    def event(self, symbol):
        kind = "stock_distribution" if self.reason == STOCK_DISTRIBUTION else REDUCTION_TYPES[self.reason]
        return {"type": kind, "symbol": symbol, "effective_date": str(self.effective_date),
                "share_ratio": self.share_ratio, "cash_per_share": self.cash_per_share,
                "previous_close": self.previous_close, "halt_start": str(self.halt_start) if self.halt_start else None}


def _valid_reduction_cash(reason, cash):
    return cash is not None and (
        (reason == LOSS_REDUCTION_HALT and cash == 0) or (reason == CASH_REDUCTION_HALT and cash > 0))


def valid_reduction_event(event, reason):
    ratio, cash, previous = (number(event.get(k)) for k in ("share_ratio", "cash_per_share", "previous_close"))
    return (reason in REDUCTION_TYPES and event.get("type") == REDUCTION_TYPES[reason]
            and ratio is not None and 0 < ratio < 1 and previous is not None and previous > 0
            and _valid_reduction_cash(reason, cash))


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
              ["除權息前收盤價", "權/息", "詳細資料"], path=rights.EX_RIGHTS, source=source, allow_empty_status=True)
              if str(row["股票代號"]).strip() == code]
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
        action, details = _twse_reduction_with_dividends(code, reductions, events, capture)
        return (action, [*sources, *details]) if action else (None, [])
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


def _twse_reduction_with_dividends(code, reductions, events, capture):
    if (len(reductions) != 1 or len({day for day, _ in events}) != len(events)
            or any(row.get("權/息") != "息" or row.get("詳細資料") != f"{code},{day:%Y%m%d}" for day, row in events)):
        return None, []
    resume, notice = reductions[0]
    action, source = _twse_reduction(code, resume, notice, capture)
    if action is None:
        return None, []
    if not events:
        return action, [source]
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _dividend_cash_cell
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    dividends = []
    for day, row in sorted(events, key=lambda item: item[0]):
        detail, receipt = capture(rights.RIGHTS_DETAIL, {"response": "json", "STK_NO": code, "T1": day.strftime("%Y%m%d")})
        if not isinstance(receipt, dict) or receipt.get("snapshot_sha256") != fingerprint(detail):
            return None, []
        try:
            cash_terms = _decimal_text(_dividend_cash_cell(detail, code), "元／股")
            previous = _numeric(row["除權息前收盤價"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, []
        cash = float(cash_terms)
        if cash <= 0:
            return None, []
        dividends.append(CompanionCashDividend(day, previous, cash, cash_terms, receipt, detail))
    return replace(action, companion_cash_dividends=tuple(dividends)), [source, *(d.source for d in dividends)]


def _twse_reduction(code, resume, notice, capture):
    if notice["減資原因"] not in {"退還股款", "彌補虧損"}:
        return None, None
    identifier, filed = (field.strip() for field in str(notice["詳細資料"]).split(","))
    if identifier != code or len(filed) != 8 or not filed.isascii() or not filed.isdecimal():
        raise ValueError("official_corporate_action_identity_mismatch")
    detail, source = capture(TWSE_REDUCTION_DETAIL, {"response": "json", "STK_NO": code, "FILE_DATE": filed})
    stop, shares, refund = "停止買賣日期：", "每壹仟股換發新股票：", "每股退還股款："
    dividend = "原股每股配發現金股利："
    other = {"減資並(有償)現金增資：": "股",
             "每股認購金額：": "元/股", "按股東持股比例每千股認購：": "股"}
    rows = rights._report_rows(detail, ["股票代號：", stop, shares, refund, dividend, *other])
    if len(rows) != 1 or str(rows[0]["股票代號："]).strip() != code:
        raise ValueError("official_corporate_action_identity_mismatch")
    row = rows[0]
    stop_date = _roc_date(row[stop])
    if filed > stop_date.strftime("%Y%m%d") or any(rights._amount(row[f], unit) for f, unit in other.items()):
        return None, None
    if notice["減資原因"] == "彌補虧損":
        allocation = ("a. 公開承銷：", "b. 員工認購：", "c. 原股東認購：")
        if (any(Decimal(_decimal_text(row[key], "元/股")) for key in (refund, dividend))
                or any(Decimal(_decimal_text(row[key], "股")) for key in allocation if key in row)):
            return None, None
        return _reported_loss_reduction(resume, stop_date, row[shares], notice["停止買賣前收盤價格"], notice), source
    action = _cash_reduction(resume, stop_date, rights._amount(row[shares], "股") / 1000,
                            rights._amount(row[refund], "元/股"), notice["停止買賣前收盤價格"])
    cash = float(Decimal(str(action.cash_per_share)) + Decimal(_decimal_text(row[dividend], "元/股")))
    return replace(action, cash_per_share=cash, reduction_shares_per_thousand=_decimal_text(row[shares], "股")), source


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
    if row["減資原因"] not in {"現金減資", "彌補虧損"}:
        return None
    detail = _DetailCells(str(row["詳細資料"])).terms()
    if (detail["股票代號/股票名稱:"].split("/")[0].strip() != code
            or _roc_date(detail["恢復買賣日期:"]) != resume):
        raise ValueError("official_corporate_action_identity_mismatch")
    if any(detail[key] != "NA" for key in ("現金增資總股數:", "現金增資認購價:", "現金增資配股率:")):
        return None
    stop = _roc_date(detail["停止買賣日期:"])
    shares = detail["每壹仟股換發新股票:"]
    if row["減資原因"] == "彌補虧損":
        if Decimal(_decimal_text(detail["每股退還股款:"], "元/股")) != 0:
            return None
        return _reported_loss_reduction(resume, stop, shares, row["最後交易日之收盤價格"], row)
    ratio = rights._amount(shares, "股") / 1000
    refund = rights._amount(detail["每股退還股款:"], "元/股")
    return _cash_reduction(resume, stop, ratio, refund, row["最後交易日之收盤價格"])


def _cash_reduction(resume, stop, ratio, refund, previous_close):
    if not 0 < ratio < 1 or refund <= 0 or stop >= resume:
        raise ValueError("official_corporate_action_invalid_terms")
    return Action(CASH_REDUCTION_HALT, resume, ratio, refund, _numeric(previous_close), stop)


def _loss_reduction(effective, halt_start, share_ratio, previous_close):
    previous = _numeric(previous_close)
    if halt_start >= effective or not 0 < share_ratio < 1 or previous <= 0:
        raise ValueError("official_corporate_action_invalid_terms")
    return Action(LOSS_REDUCTION_HALT, effective, share_ratio, 0.0, previous, halt_start=halt_start)


def _check_reference(quoted, expected):
    quote = _numeric(quoted)
    if quote <= 0 or abs(quote - expected) > 0.01 + 1e-10:
        raise ValueError("reference_price_mismatch")


def _resumption_price(row):
    quotes = {_numeric(row[k]) for k in RESUMPTION_PRICE_FIELDS if k in row}
    if len(quotes) != 1:
        raise ValueError("invalid_resumption_price")
    return quotes.pop()


def _reported_loss_reduction(resume, stop, shares, previous_close, notice):
    terms = _decimal_text(shares, "股")
    action = _loss_reduction(resume, stop, float(Decimal(terms) / 1000), previous_close)
    _check_reference(_resumption_price(notice), action.previous_close / action.share_ratio)
    return replace(action, reduction_shares_per_thousand=terms)


def reduction_precision(payload, symbol, day, shares, split, cash, *, reason=CASH_REDUCTION_HALT):
    """Compare the original Yahoo unit and shortest binary32 decimal, before division."""
    zone = ZoneInfo("Asia/Taipei")
    try:
        chart = payload["chart"]
        record, = chart["result"]
        if (chart["error"] is not None or record["meta"]["symbol"] != symbol
                or record["meta"]["exchangeTimezoneName"] != zone.key):
            return None
        events = record["events"]
        expected = {"splits"} if reason == LOSS_REDUCTION_HALT else {"splits", "dividends"}
        if not _valid_reduction_cash(reason, number(cash)) or set(events) != expected:
            return None
        (split_key, event), = events["splits"].items()
        stamp = event["date"]
        if (record["timestamp"] != [stamp] or split_key != str(stamp)
                or datetime.fromtimestamp(stamp, zone).date() != day):
            return None
        if reason == CASH_REDUCTION_HALT:
            (refund_key, refund), = events["dividends"].items()
            if refund_key != split_key or refund["date"] != stamp or number(refund["amount"]) != cash:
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
        reason = REDUCTION_REASONS[event.get("type", "cash_reduction")]
        verified = reduction_precision(raw, event["symbol"], day, proof["official_shares_per_thousand"],
                                       Decimal(str(proof["numerator"])) / 1000, event["cash_per_share"], reason=reason)
        return verified is not None and proof == verified | {"chart": raw, "source": source}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


def valid_precision_version(proof, event, reason):
    if reason in REDUCTION_TYPES:
        # Older cash precision receipts may omit the type. Loss evidence must identify itself.
        if (event.get("type", "cash_reduction") != REDUCTION_TYPES[reason]
                or not _valid_reduction_cash(reason, number(event.get("cash_per_share")))):
            return False
    if proof.get("evidence_version") == REDUCTION_PRECISION_VERSION:
        return reason in REDUCTION_TYPES and verified_reduction_precision(proof.get("reduction_precision"), event)
    return proof.get("evidence_version") == EVIDENCE_VERSION and "reduction_precision" not in proof


def _match_ohlc(row, reference, factor=1, tolerance=0.005):
    return all(isclose(row[field], reference[field] * factor, rel_tol=1e-7, abs_tol=tolerance)
               for field in rights.OHLC)


def _matching_companion_states(observed, raw, base_factor, later_factors, previous_states):
    # A lock expires on its issue date. Indistinguishable products can leave several possible sets of locks.
    required_states = {state.intersection(later_factors) for state in previous_states}
    if frozenset() in required_states and _match_ohlc(observed, raw, tolerance=ADJUSTED_PRICE_TOLERANCE):
        return {frozenset()}
    matches = set()
    for required in required_states:
        factor = base_factor * prod(later_factors[day] for day in required)
        if _match_ohlc(observed, raw, factor, tolerance=ADJUSTED_PRICE_TOLERANCE):
            matches.add(required)
            continue  # Any additional locks can still start on the next session.
        pending = [day for day in later_factors if day not in required]
        for count in range(1, len(pending) + 1):
            for added in combinations(pending, count):
                candidate = factor * prod(later_factors[day] for day in added)
                if _match_ohlc(observed, raw, candidate, tolerance=ADJUSTED_PRICE_TOLERANCE):
                    matches.add(required.union(added))
    return matches


def _verified_companion_dividends(action, sessions, halt, official_stock, yahoo_rows):
    evidence, allowed_cash = {}, {}
    for dividend in action.companion_cash_dividends:
        day = str(dividend.effective_date)
        if day in evidence or dividend.effective_date == action.effective_date:
            return None
        if dividend.effective_date not in sessions or day in halt:
            raise ValueError("official_corporate_action_event_outside_sessions")
        previous = max(d for d in official_stock if d < day)
        if dividend.previous_close <= 0 or not isclose(official_stock[previous]["close"], dividend.previous_close,
                                                       rel_tol=0, abs_tol=0.005):
            raise ValueError("official_corporate_action_reference_close_mismatch")
        cash = Decimal(dividend.cash_terms)
        allowed_cash[day] = [cash]
        if dividend.effective_date < action.effective_date:
            allowed_cash[day].append(cash / Decimal(str(action.share_ratio)))
        evidence[day] = dividend.evidence()

    # Each active ex-date needs its own dividend, independently of the refund reported for the halt.
    for row in yahoo_rows:
        day = row.get("date")
        if day not in evidence:
            continue
        amounts = allowed_cash.pop(day, ())
        observed = number(row.get("dividends"))
        if (number(row.get("stock_splits")) not in (0, 1) or observed is None
                or not any(_distribution_match(observed, cash, Decimal(0), MAX_CASH_ROUNDING)[0] for cash in amounts)):
            raise ValueError("official_corporate_action_provider_event_mismatch")
    if allowed_cash:
        raise ValueError("official_corporate_action_provider_event_mismatch")
    return evidence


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
    dividend_evidence = {}
    if action.companion_cash_dividends:
        dividend_evidence = _verified_companion_dividends(action, sessions, halt, official_stock, yahoo_rows)
        if dividend_evidence is None:
            return None
    active_days = set(official_stock)
    yahoo = rights._daily_rows((row for row in yahoo_rows if row.get("date") in active_days), active, "yfinance")
    event_date = str(action.effective_date)
    previous = max(day for day in official_stock if day < event_date)
    if not isclose(official_stock[previous]["close"], action.previous_close, rel_tol=0, abs_tol=0.005):
        raise ValueError("official_corporate_action_reference_close_mismatch")
    companion_factors = {}
    companion_evidence = []
    for issue in sorted(action.companion_cash_issues, key=lambda issue: issue.effective_date):
        issue_date = str(issue.effective_date)
        if issue_date == event_date or issue_date in companion_factors:
            return None
        if issue.effective_date not in sessions:
            raise ValueError("official_corporate_action_event_outside_sessions")
        prev_day = max(d for d in official_stock if d < issue_date)
        if issue.previous_close <= 0 or not isclose(official_stock[prev_day]["close"], issue.previous_close,
                                                    rel_tol=0, abs_tol=0.005):
            raise ValueError("official_corporate_action_reference_close_mismatch")
        previous_close = Decimal(str(issue.previous_close))
        subscription_price = Decimal(str(issue.subscription_price))
        rate = Decimal(str(issue.subscription_shares_per_thousand)) / 1000
        companion_factors[issue_date] = (previous_close + subscription_price * rate) / ((1 + rate) * previous_close)
        companion_evidence.append({
            "effective_date": issue_date, "previous_close": issue.previous_close,
            "subscription_price": issue.subscription_price,
            "subscription_shares_per_thousand": issue.subscription_shares_per_thousand, "source": issue.source,
        })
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
        if day in dividend_evidence:
            continue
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
                and day in event_days and not split_seen and cash == action.cash_per_share
                and (has_cash or action.reason == LOSS_REDUCTION_HALT)
                and callable(getattr(provider, "capture_split_day", None))):
            raw_event, receipt = provider.capture_split_day(symbol, date.fromisoformat(day))
            reduction_proof = reduction_precision(raw_event, symbol, date.fromisoformat(day),
                                                  action.reduction_shares_per_thousand, split, cash, reason=action.reason)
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
                official_cash = Decimal(terms.cash_per_share)
                cash_matches, tolerance = _distribution_match(cash, official_cash, cash_radius, MAX_CASH_ROUNDING)
                if not cash_matches and day == event_date:
                    later_issues = [f for issue_date, f in companion_factors.items() if event_date < issue_date]
                    if later_issues:
                        later_product = prod(later_issues)
                        tolerance = MAX_CASH_ROUNDING
                        cash_matches = abs(Decimal(str(cash)) - official_cash * later_product) <= tolerance
                precision.update(provider_cash_per_share=cash, cash_per_share_tolerance=str(tolerance))
        # Yahoo can post the paired refund and reverse split on a zero-volume session inside the proved halt.
        event_day = day in event_days or (bool(dividend_evidence) and day in halt and has_split and has_cash)
        if (has_split and (not event_day or split_seen or split is None
                           or not split_matches)
                or has_cash and (not event_day or cash_seen or cash is None
                                 or not cash_matches)):
            raise ValueError("official_corporate_action_provider_event_mismatch")
        split_seen |= has_split
        cash_seen |= has_cash
    if action.reason == STOCK_DISTRIBUTION:
        requires_cash = action.cash_per_share > 0 and any(event_date < day for day in companion_factors)
        if not split_seen or (requires_cash and not cash_seen):
            raise ValueError("official_corporate_action_provider_event_mismatch")
    price_ratio = precision["provider_share_ratio"] if precision is not None else action.share_ratio
    factor = 1 / price_ratio
    if precision is not None:
        precision["price_share_ratio"] = price_ratio
    explained = set()
    applied_states = {frozenset()}
    for day, observed in sorted(yahoo.items()):
        raw = official_stock[day]
        if observed.get("volume") == 0:
            raise ValueError("official_corporate_action_missing_trade")
        matches_raw = _match_ohlc(observed, raw)
        base_factor = factor if day < event_date else 1.0
        later_factors = {issue_date: float(f) for issue_date, f in companion_factors.items() if day < issue_date}
        if later_factors:
            applied_states = _matching_companion_states(observed, raw, base_factor, later_factors, applied_states)
            matches = bool(applied_states)
        else:
            matches = matches_raw or _match_ohlc(observed, raw, base_factor, tolerance=ADJUSTED_PRICE_TOLERANCE)
        if not matches:
            raise ValueError("official_corporate_action_unexplained_price")
        if not matches_raw and day != str(signal):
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
        "event": action.event(symbol),
        "sources": [*sources, *price_sources.values()],
        **({"companion_cash_issues": companion_evidence} if companion_evidence else {}),
        **({"companion_cash_dividends": list(dividend_evidence.values()),
            "companion_cash_dividend_reports": {d.source["source_url"]: d.detail for d in action.companion_cash_dividends}}
           if dividend_evidence else {}),
        "session_dates": [str(day) for day in sessions],
        "halt_dates": sorted(halt),
        "yahoo_adjusted_dates": adjusted,
        **({"reduction_precision": reduction_proof} if reduction_proof else {}),
        **({"distribution_precision": precision} if precision is not None else {}),
    }
