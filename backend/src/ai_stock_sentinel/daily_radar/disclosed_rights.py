"""Recognize a vendor's trailing pre-rights adjustment using a dated MOPS filing or exchange reports."""
from datetime import timedelta
from decimal import Decimal
from math import isclose

from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.calibration.official_corporate_actions import _roc_date
from ai_stock_sentinel.daily_radar import price_acceptance as prices

URL = "https://mopsov.twse.com.tw/mops/web/ajax_t108sb27"
HEADER = ("公司代號 公司名稱 股利所屬期間 權利分派基準日 股票股利 現金股利 現金增資總股數(股) "
          "現金增資認股比率(%) 現金增資認購價(元/股) 參加分派總股數 公告日期 公告時間 普通股每股面額").split()
SUBHEADER = ("盈餘轉增資配股(元/股) 法定盈餘公積、資本公積轉增資配股(元/股) 除權交易日 "
             "盈餘分配之股東現金股利(元/股) 法定盈餘公積、資本公積發放之現金(元/股) 特別股配發現金股利(元/股) "
             "除息交易日 現金股利發放日").split()


def report_payload(response, *, stock_code):
    from bs4 import BeautifulSoup
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    output = []
    recognized = False
    for table in soup.select("table.hasBorder"):
        rows = table.find_all("tr")
        headers = [[cell.get_text(strip=True) for cell in row.find_all("th")] for row in rows[:2]]
        if headers != [HEADER, SUBHEADER]:
            continue
        recognized = True
        for row in rows[2:]:
            cells = [cell.get_text(strip=True) for cell in row.find_all("td")]
            if cells:
                if len(cells) != 19:
                    raise ValueError("invalid_mops_rights_disclosure")
                if cells[0] == stock_code:
                    output.append(cells)
    if not recognized:
        raise ValueError("invalid_mops_rights_disclosure")
    return {"rows": output}


def subscription_terms(rows, symbol, target):
    ex_date = target + timedelta(days=1)
    applicable = []
    for cells in rows:
        if len(cells) != 19 or cells[0] != symbol.removesuffix(".TW"):
            continue
        if _roc_date(cells[16]) > target:
            continue
        if cells[10] and _roc_date(cells[10]) == ex_date:
            return None
        if not cells[6] or _roc_date(cells[6]) != ex_date:
            continue
        applicable.append(cells)
    if len(applicable) != 1:
        return None
    cells, = applicable
    ratio_text = cells[13].replace(",", "")
    ratio, price = number(ratio_text), number(cells[14].replace(",", ""))
    if (any(cells[i] and number(cells[i]) != 0 for i in (4, 5, 7, 8, 9)) or cells[10] or cells[11]
            or not ratio or ratio <= 0 or not price or price <= 0
            or not (issued := number(cells[12].replace(",", ""))) or issued <= 0):
        return None
    return {"ex_date": str(ex_date), "disclosed_on": str(_roc_date(cells[16])), "ratio": float(Decimal(ratio_text) / 100),
            "subscription_price": price}


def dated_subscription_filing(symbol, day, capture):
    reports = []
    ex_date = day + timedelta(days=1)
    for cutoff in (day.replace(day=1) - timedelta(days=1), day):
        report, receipt = capture(symbol, cutoff)
        for row in report["rows"]:
            if len(row) != 19 or row[0] != symbol.removesuffix(".TW"):
                continue
            if any(row[i] and _roc_date(row[i]) == ex_date for i in (6, 10)):
                if not cutoff.replace(day=1) <= _roc_date(row[16]) <= cutoff:
                    return None
        reports.append((report["rows"], receipt))
    terms = subscription_terms([row for rows, _ in reports for row in rows], symbol, day)
    if terms:
        return terms, next(receipt for rows, receipt in reports if subscription_terms(rows, symbol, day))
    return None


def subscription_factor(terms, close):
    ratio = terms["ratio"]
    return (close + terms["subscription_price"] * ratio) / ((1 + ratio) * close)


def _matches(row, raw, factor):
    return all(isclose(row[k], raw[k] * factor, rel_tol=1e-7, abs_tol=.00005) for k in prices.OHLC_PRICE_FIELDS)


def _next_day_filing(symbol, target, capture):
    report, receipt = capture(symbol, target)
    terms = subscription_terms(report["rows"], symbol, target)
    if not terms:
        prev_cutoff = target.replace(day=1) - timedelta(days=1)
        prev_report, prev_receipt = capture(symbol, prev_cutoff)
        ex_date = target + timedelta(days=1)
        code = symbol.removesuffix(".TW")
        for row in prev_report["rows"]:
            if len(row) != 19 or row[0] != code:
                continue
            if any(row[i] and _roc_date(row[i]) == ex_date for i in (6, 10)):
                if not prev_cutoff.replace(day=1) <= _roc_date(row[16]) <= prev_cutoff:
                    return None
        terms = subscription_terms([*prev_report["rows"], *report["rows"]], symbol, target)
        if not terms:
            return None
        receipt = prev_receipt
    return terms, receipt


def _exchange_subscription(symbol, target, provider):
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _events
    from ai_stock_sentinel.daily_radar.publication_close_reports import Reports
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    reports = Reports(provider)
    notices = {}

    def record_notice(ticker, day, row, receipt):
        notices[str(day)] = (day, row, receipt)

    events = _events(symbol, target + timedelta(days=1), target + timedelta(days=14), reports, record_rights=record_notice)
    if not events:
        return None
    first = min(events, key=lambda event: event["effective_date"])
    ex_date = first["effective_date"]
    if (first["family"] != "rights" or first["notice"] not in {"權", "除權"}
            or any(event is not first and event["start_date"] <= ex_date for event in events)):
        return None
    terms = read_terms(symbol, *notices[ex_date], reports.capture_twse_report)
    if not terms or terms["kind"] != "cash_rights_issue":
        return None
    sources = [{k: report["proof"][k] for k in ("source_url", "snapshot_sha256")}
               for report in reports.reports.values()]
    return ({"ex_date": ex_date, "previous_close": first["previous_close"],
             "ratio": terms["subscription_shares_per_thousand"] / 1000,
             "subscription_price": terms["subscription_price"], "exchange_reports": sources}, terms["source"])


def recover(candidate, sessions, vendor, official, capture=None, *, provider=None):
    symbol = candidate["symbol"]
    capture_name = "capture_twse_report" if symbol.endswith(".TW") else "capture_tpex_report"
    has_exchange = callable(getattr(provider, capture_name, None))
    if not has_exchange and not (symbol.endswith(".TW") and capture):
        return None
    dates = list(map(str, sessions))
    days = set(dates[1:])
    if (not symbol.endswith((".TW", ".TWO")) or not days.issubset(official.event_coverage or ())
            or set(dates).intersection(official.unavailable_dates | official.partial_stock_dates | official.unavailable_terms)
            or official.events is None or any(e["effective_date"] in days for e in official.events)
            or not prices._quotes_follow_calendar(official, dates)):
        return None
    stock = prices._window(official.stock, dates)
    benchmark = prices._window(official.benchmark, dates)
    index = prices._provider_index(vendor, set(dates))
    if not stock or not benchmark or not index or set(index) != set(dates):
        return None
    anchor = number(candidate["input_snapshot"]["ohlcv"].get("close"))
    if anchor is None or not isclose(anchor, stock[0]["close"], rel_tol=1e-7, abs_tol=.00005):
        return None
    source = [index[d] for d in dates]
    versions = {(r.get("source_capture") or {}).get("snapshot_sha256") for r in source}
    if (len(versions) != 1 or None in versions or any(not prices._quote(r) or not prices._observed_forward_open(r)
                                                       for r in source)):
        return None
    first_changed = next((i for i, (r, raw) in enumerate(zip(source, stock)) if not _matches(r, raw, 1)), None)
    if not first_changed or any(_matches(source[i], stock[i], 1) for i in range(first_changed, len(dates))):
        return None

    def verified_lock(filing):
        if not filing:
            return None
        terms, receipt = filing
        factor = subscription_factor(terms, terms.get("previous_close", stock[-1]["close"]))
        if not all(_matches(source[i], stock[i], factor) for i in range(first_changed, len(dates))):
            return None
        evidence = {"kind": "disclosed_post_window_rights", **terms, "first_adjusted_date": dates[first_changed],
                    "vendor_factor": factor, "source": receipt["source_url"], "snapshot_sha256": receipt["snapshot_sha256"]}
        return prices._price_lock(candidate, "signal_close", stock, benchmark, official, vendor=source,
                                  factors=[1.0] * len(stock), basis_evidence=evidence)

    from ai_stock_sentinel.calibration.research_prices import ResearchSourceError
    from ai_stock_sentinel.daily_radar.source_work import SourceDependencyBusy
    from ai_stock_sentinel.daily_radar.work_queue import LostLease

    lookups = []
    if symbol.endswith(".TW") and capture is not None:
        # Keep the MOPS lookup limited to the same constant suffix as the legacy path.
        observed_factor = source[-1]["close"] / stock[-1]["close"]
        if all(_matches(source[i], stock[i], observed_factor) for i in range(first_changed, len(dates))):
            lookups.append((_next_day_filing, capture))
    if has_exchange:
        lookups.append((_exchange_subscription, provider))

    transient_error = None
    for lookup, source_provider in lookups:
        try:
            filing = lookup(symbol, sessions[-1], source_provider)
        except (LostLease, SourceDependencyBusy):
            raise
        except (OSError, ResearchSourceError) as exc:
            if isinstance(exc, OSError) or exc.retryable:
                transient_error = exc
            continue
        except ValueError:
            continue
        if locked := verified_lock(filing):
            return locked
    if transient_error is not None:
        raise transient_error
    return None


def mixed_issue_disclosure(symbol, day, terms, capture):
    """Reconcile the TWSE six-decimal dividend with the company's full declaration."""
    from decimal import ROUND_DOWN
    from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

    matches = []
    previous_month = day.replace(day=1) - timedelta(days=1)
    for cutoff in (previous_month, day):
        report, receipt = capture(symbol, cutoff)
        if fingerprint(report) != receipt['snapshot_sha256']:
            return None
        for row in report['rows']:
            if len(row) != 19 or row[0] != symbol.removesuffix('.TW'):
                continue
            if not row[6] or _roc_date(row[6]) != day:
                if row[10] and _roc_date(row[10]) == day:
                    return None
                continue
            if not cutoff.replace(day=1) <= _roc_date(row[16]) <= cutoff:
                return None
            matches.append((row, receipt))
    if len(matches) != 1:
        return None
    row, receipt = matches[0]
    if (not row[10] or _roc_date(row[10]) != day or _roc_date(row[16]) > day
            or any(Decimal(row[i] or '0') != 0 for i in (4, 5, 9))
            or Decimal(row[12].replace(',', '')) != Decimal(str(terms['issued_shares']))
            or Decimal(row[13]) * 10 != Decimal(str(terms['subscription_shares_per_thousand']))
            or Decimal(row[14]) != Decimal(str(terms['subscription_price']))):
        return None
    components = [Decimal(row[i] or '0') for i in (7, 8)]
    if any(not value.is_finite() or value < 0 for value in components):
        return None
    cash = sum(components)
    if cash <= 0 or cash.quantize(Decimal('.000001'), rounding=ROUND_DOWN) != Decimal(str(terms['cash_per_share'])):
        return None
    return {'declared_cash_per_share': str(cash), 'source_url': receipt['source_url'],
            'snapshot_sha256': receipt['snapshot_sha256']}
