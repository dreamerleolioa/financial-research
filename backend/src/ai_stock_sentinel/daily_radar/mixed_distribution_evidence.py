"""Replay TWSE reports for a single mixed distribution in a signal-close window."""

from datetime import date, timedelta
from fractions import Fraction
from math import isclose
from urllib.parse import parse_qsl, urlsplit

from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.calibration.official_corporate_actions import (
    MAX_OFFICIAL_SHARE_ROUNDING,
    _decimal_text,
    _numeric,
    _rounding_radius,
)
from ai_stock_sentinel.calibration.research_prices import RecoveringResearchPriceProvider
from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_ABS_TOL, PRICE_REL_TOL, _quote
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint
from ai_stock_sentinel.phase1_avwap.provider import _twse_trade_date

PRICE_PATHS = {"/exchangeReport/STOCK_DAY", "/indicesReport/MI_5MINS_HIST"}
MARKET_PATHS = {twse.EX_RIGHTS: "資料日期", twse.REDUCTION: "恢復買賣日期", twse.FACE_VALUE: "恢復買賣日期"}


def _official_query(url):
    uri = urlsplit(url)
    query = parse_qsl(uri.query, keep_blank_values=True)
    params = dict(query)
    if (uri.scheme != "https" or uri.netloc != "www.twse.com.tw" or uri.fragment
            or len(params) != len(query) or params.get("response") != "json"):
        raise ValueError("invalid_mixed_distribution_source")
    return uri.path, params


def _terms_match_listing(row, detail):
    previous = Fraction(_decimal_text(row["除權息前收盤價"]))
    cash_field = "(每股配發現金股利)除息"
    free_field = "A. 按普通股股東持股比例每千股無償配股"
    issued_field = "C. (有償) 現金增資"
    price_field = "每股認購金額"
    shares_field = "按股東持股比例每千股認購"
    (terms,) = twse._report_rows(detail, [cash_field, free_field])
    cash = Fraction(_decimal_text(terms[cash_field], "元／股"))
    free_text = _decimal_text(terms[free_field], "股")
    free = Fraction(free_text)
    radius = Fraction(_rounding_radius(free_text, MAX_OFFICIAL_SHARE_ROUNDING))
    issued = Fraction(_decimal_text(terms.get(issued_field, "0 股"), "股"))
    total_sub_rate = Fraction(0)
    sub_price = Fraction(0)
    if issued > 0:
        stripped = {k.strip(): v for k, v in terms.items()}
        allocations = [Fraction(_decimal_text(stripped.get(k, "0 股"), "股"))
                       for k in ("a. 公開承銷", "b. 員工認購", "c. 原股東認購")]
        if sum(allocations) != issued or allocations[-1] <= 0:
            return False
        sub_price = Fraction(_decimal_text(terms[price_field], "元／股"))
        sub_shares = Fraction(_decimal_text(terms[shares_field], "股"))
        if sub_price <= 0 or sub_shares <= 0:
            return False
        total_sub_rate = (sub_shares / 1000) * (issued / allocations[-1])

    numerator = previous - cash + sub_price * total_sub_rate
    if numerator <= 0:
        return False
    ref_min = numerator / (1 + (free + radius) / 1000 + total_sub_rate)
    ref_max = numerator / (1 + (free - radius) / 1000 + total_sub_rate)
    listed_ref = Fraction(_decimal_text(row["除權息參考價"]))
    listed_combined = Fraction(_decimal_text(row["權值+息值"]))
    if (listed_ref * 100).denominator != 1 or (listed_combined * 1_000_000).denominator != 1:
        return False

    # Reversing half-up rounding of previous - reference excludes the lower endpoint.
    center = previous - listed_combined
    comb_lo, comb_hi = center - Fraction(1, 2_000_000), center + Fraction(1, 2_000_000)
    # A paid issue or rounded free-share count also permits a truncated reference.
    ref_lo = listed_ref - Fraction(1, 200)
    ref_hi = listed_ref + (Fraction(1, 100) if issued > 0 or radius > 0 else Fraction(1, 200))
    lo, hi = max(ref_min, comb_lo, ref_lo), min(ref_max, comb_hi, ref_hi)
    return lo < hi or (lo == hi and lo > comb_lo and hi < ref_hi)


def _action_reports(proof, code, dates):
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _dividend_cash_cell
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    start, end = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
    days = {start + timedelta(days=n) for n in range(1, (end-start).days + 1)}
    coverage = {path: {} for path in MARKET_PATHS}
    listing_url = listing_row = detail_url = None
    companion_details = {}
    companion_rights_rows = {}
    companion_dividend_rows = {}
    action = proof["action"]
    ex_date = date.fromisoformat(action["effective_date"])
    sources = {s["source_url"]: s for s in proof["sources"]}
    for url, payload in proof["action_reports"].items():
        path, params = _official_query(url)
        if path == twse.RIGHTS_DETAIL:
            if set(params) != {"response", "STK_NO", "T1"} or params["STK_NO"] != code:
                return None
            t1 = params["T1"]
            if len(t1) != 8 or not t1.isascii() or not t1.isdecimal():
                return None
            if t1 == ex_date.strftime("%Y%m%d"):
                if detail_url:
                    return None
                detail_url = url
            else:
                comp_day = date.fromisoformat(t1)
                if comp_day not in days or comp_day in companion_details or t1 != comp_day.strftime("%Y%m%d"):
                    return None
                companion_details[comp_day] = url
            continue
        if path not in MARKET_PATHS or set(params) != {"response", "startDate", "endDate"}:
            return None
        first, last = (date.fromisoformat(params[k]) for k in ("startDate", "endDate"))
        if first > last or first > end or start > last:
            return None
        seen = {}
        allow_empty = path in (twse.REDUCTION, twse.EX_RIGHTS) and "requested_subrange" not in sources.get(url, {})
        rows = twse._dated_rows(payload, params, MARKET_PATHS[path], [], allow_empty_status=allow_empty)
        for day, row in rows:
            if day not in days or str(row["股票代號"]).strip() != code:
                continue
            if day in seen or path != twse.EX_RIGHTS:
                return None
            notice = row.get("權/息")
            if day == ex_date:
                if notice != "權息":
                    return None
                seen[day] = twse.market_event_facts(path, row)
                listing_url, listing_row = url, row
            elif notice == "息":
                companion_dividend_rows[day] = row
                seen[day] = twse.market_event_facts(path, row)
            elif notice == "權":
                seen[day] = twse.market_event_facts(path, row)
                companion_rights_rows[day] = row
            else:
                return None
        # Covering snapshots can overlap. A missing notice on either side of
        # the intersection is a disagreement, just like different terms.
        for day in days:
            if first <= day <= last:
                observation = seen.get(day)
                if day in coverage[path] and coverage[path][day] != observation:
                    return None
                coverage[path][day] = observation
    if (not listing_url or not detail_url or any(observed.keys() != days for observed in coverage.values())
            or set(companion_details) != companion_rights_rows.keys() | companion_dividend_rows.keys()
            or not _terms_match_listing(listing_row, proof["action_reports"][detail_url])):
        return None
    for comp_day, comp_row in (companion_rights_rows | companion_dividend_rows).items():
        if (str(comp_day) not in dates[1:]
                or str(comp_row.get("詳細資料", "")).strip() != f"{code},{comp_day:%Y%m%d}"):
            return None
        prev_day = dates[dates.index(str(comp_day)) - 1]
        comp_prev = _numeric(comp_row["除權息前收盤價"])
        if comp_prev <= 0 or not isclose(proof["stock_closes"][prev_day], comp_prev,
                                         rel_tol=PRICE_REL_TOL, abs_tol=PRICE_ABS_TOL):
            return None
        comp_url = companion_details[comp_day]
        comp_payload = proof["action_reports"][comp_url]
        if comp_day in companion_dividend_rows:
            if twse._amount(_dividend_cash_cell(comp_payload, code), "元／股") <= 0:
                return None
            continue

        def _comp_capture(_path, _params, payload=comp_payload):
            return payload, {"source_url": comp_url}
        comp_terms = read_terms(f"{code}.TW", comp_day, comp_row, None, _comp_capture)
        if not comp_terms or comp_terms["kind"] != "cash_rights_issue":
            return None
    return {url: proof["action_reports"][url] for url in (listing_url, detail_url)}


def _prices_match(proof, symbol, dates, published_close):
    keys = {(path, day[:7].replace("-", "")) for path in PRICE_PATHS for day in dates}
    stock, benchmark = {}, {}
    for url, raw in proof["price_reports"].items():
        path, params = _official_query(url)
        month = params["date"][:6]
        if (path, month) not in keys:
            return False
        keys.remove((path, month))
        ticker, prices = ("TAIEX", benchmark) if path == "/indicesReport/MI_5MINS_HIST" else (symbol, stock)
        expected = {"response": "json", "date": month + "01"}
        if ticker != "TAIEX":
            expected["stockNo"] = symbol.split(".")[0]
        if (params != expected or raw["stat"] != "OK" or str(raw["date"])[:6] != month
                or not isinstance(raw["data"], list) or ("total" in raw and
                (type(raw["total"]) is not int or raw["total"] != len(raw["data"])))):
            return False
        raw_days = [str(_twse_trade_date(str(row["日期"]))) for row in twse._report_rows(raw, ["日期"])]
        if (len(raw_days) != len(set(raw_days)) or any(day[:7].replace("-", "") != month for day in raw_days)
                or any(day not in dates for day in raw_days if dates[0] <= day <= dates[-1])):
            return False
        for row in RecoveringResearchPriceProvider._twse_month_rows(ticker, raw):
            day = row["date"]
            if dates[0] <= day <= dates[-1]:
                if day in prices or _quote(row) is None:
                    return False
                prices[day] = row["close"]
    basis = proof.get("basis_evidence")
    scale = basis["scale"] if basis is not None else 1
    return (not keys and set(stock) == set(benchmark) == set(dates) and stock == proof["stock_closes"]
            and published_close is not None
            and isclose(stock[dates[0]] * scale, published_close, abs_tol=.00005 if basis else PRICE_ABS_TOL, rel_tol=PRICE_REL_TOL))


def verified_action_reports(proof, symbol, dates, published_close):
    """Only the selected listing/detail feed the shared distribution-terms parser."""
    from ai_stock_sentinel.daily_radar.terminal_integrity import _source

    reports = proof["action_reports"] | proof["price_reports"]
    receipts = {s["source_url"]: s for s in proof["sources"]}
    if (len(receipts) != len(proof["sources"]) or reports.keys() != receipts.keys()
            or any(not _source(src) or src["snapshot_sha256"] != fingerprint(reports[url])
                   for url, src in receipts.items())
            or not _prices_match(proof, symbol, dates, published_close)):
        return None
    return _action_reports(proof, symbol.split(".")[0], dates)
