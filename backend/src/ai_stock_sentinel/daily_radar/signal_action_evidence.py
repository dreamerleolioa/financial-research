"""Official evidence for a signal-close window excluded by an exchange action."""

from datetime import date, timedelta
from math import isclose
from urllib.parse import parse_qs, parse_qsl, urlsplit

from ai_stock_sentinel.calibration import official_corporate_actions as actions
from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.daily_radar.price_acceptance import PRICE_ABS_TOL, _quotes_follow_calendar, _window
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

KEY = "signal_close_action_evidence"
VERSION = "signal-close-exchange-action-v1"
MIXED_VERSION = "signal-close-mixed-distribution-v2"
REDUCTION_WITH_DIVIDENDS_VERSION = "signal-close-reduction-with-dividends-v2"


def _covers_sources(sources, reason, symbol, day, halt, dates):
    """Require an exchange notice, instrument-specific price data and TAIEX for every month."""
    from ai_stock_sentinel.daily_radar.terminal_integrity import _source

    listed = symbol.endswith(".TW")
    code = symbol.split(".")[0]
    host = "www.twse.com.tw" if listed else "www.tpex.org.tw"
    expected = (
        {twse.EX_RIGHTS, twse.REDUCTION, twse.FACE_VALUE}
        if listed
        else {actions.TPEX_DISTRIBUTIONS, actions.TPEX_REDUCTIONS}
    )
    remaining = {path: set(dates[1:]) for path in expected}
    stock_months = {d[:7].replace("-", "") for d in dates}
    index_months = {d[:7].replace("-", "") for d in dates}
    detail = not listed
    for source in sources:
        if not _source(source):
            return False
        url = urlsplit(source["source_url"])
        params = parse_qs(url.query)

        def get(key):
            values = params.get(key, [])
            return values[0] if len(values) == 1 else ""

        month = get("date").replace("/", "")[:6]
        if url.hostname == "www.twse.com.tw" and url.path == "/indicesReport/MI_5MINS_HIST":
            index_months.discard(month)
        if url.hostname != host:
            continue
        if listed and url.path == "/exchangeReport/STOCK_DAY" and get("stockNo") == code:
            stock_months.discard(month)
        if not listed and url.path == "/www/zh-tw/afterTrading/tradingStock" and get("code") == code:
            stock_months.discard(month)
        if url.path in remaining:
            first, last = (get(k).replace("/", "") for k in ("startDate", "endDate"))
            if len(first) == len(last) == 8 and first.isdecimal() and last.isdecimal():
                remaining[url.path] = {
                    d for d in remaining[url.path] if not first <= d.replace("-", "") <= last
                }
        if listed and get("STK_NO") == code:
            if (
                reason == actions.STOCK_DISTRIBUTION
                and url.path == twse.RIGHTS_DETAIL
                and get("T1") == day.replace("-", "")
            ):
                detail = True
            if (
                reason in actions.REDUCTION_TYPES
                and url.path == actions.TWSE_REDUCTION_DETAIL
                and len(get("FILE_DATE")) == 8
                and get("FILE_DATE").isdecimal()
                and get("FILE_DATE") <= halt.replace("-", "")
            ):
                detail = True
    return detail and not (stock_months or index_months or any(remaining.values()))


def _report_paths(symbol, reason):
    reduction = reason in actions.REDUCTION_TYPES
    if symbol.endswith(".TW"):
        return (
            (twse.REDUCTION, actions.TWSE_REDUCTION_DETAIL)
            if reduction
            else (twse.EX_RIGHTS, twse.RIGHTS_DETAIL)
        )
    return (actions.TPEX_REDUCTIONS if reduction else actions.TPEX_DISTRIBUTIONS,)


def _reported_action(proof, symbol, day, reason, dates):
    """Reparse the original notice and detail after checking their capture hashes."""
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _action_event
    from ai_stock_sentinel.daily_radar.rights_terms import read_terms

    paths = _report_paths(symbol, reason)
    listed = symbol.endswith(".TW")
    host = "www.twse.com.tw" if listed else "www.tpex.org.tw"
    sources = {s["source_url"]: s for s in proof["sources"]}
    reports = {}
    for url, payload in proof["action_reports"].items():
        uri = urlsplit(url)
        source = sources[url]
        if (
            uri.hostname != host
            or uri.path not in paths
            or uri.path in reports
            or source["snapshot_sha256"] != fingerprint(payload)
        ):
            return None
        reports[uri.path] = (payload, source, parse_qs(uri.query))
    if set(reports) != set(paths):
        return None

    def capture(path, params):
        raw, receipt, query = reports[path]
        if any(query.get(k) != [str(v)] for k, v in params.items()):
            raise ValueError("action_report_scope_mismatch")
        return raw, receipt

    listing = paths[0]
    payload, source, query = reports[listing]
    code = symbol.split(".")[0]
    effective = date.fromisoformat(day)
    reduction = reason in actions.REDUCTION_TYPES
    field = "恢復買賣日期" if reduction else ("資料日期" if listed else "除權息日期")
    if listed:
        params = {k: query[k][0] for k in ("startDate", "endDate")}
        capture(listing, params)
        rows = twse._dated_rows(payload, params, field, [])
        rows = [(d, r) for d, r in rows if str(r["股票代號"]).strip() == code]
    else:
        period = [date.fromisoformat(query[k][0].replace("/", "-")) for k in ("startDate", "endDate")]
        rows, _ = actions._tpex_events(
            capture, listing, period, code, field, "股票代號" if reduction else "代號", []
        )
    relevant = [(d, r) for d, r in rows if dates[0] < str(d) <= dates[-1]]
    if reduction:
        if len(relevant) != 1 or relevant[0][0] != effective:
            return None
        row = relevant[0][1]
    else:
        matching = [(d, r) for d, r in relevant if d == effective]
        if len(matching) != 1:
            return None
        if len(relevant) > 1:
            if proof.get("version") != MIXED_VERSION:
                return None
            if any(r.get("權/息") not in {"息", "權"} for d, r in relevant if d != effective):
                return None
        row = matching[0][1]
    if reduction:
        action = (
            actions._twse_reduction(code, effective, row, capture)[0]
            if listed
            else actions._tpex_reduction(symbol, effective, row)
        )
        return _action_event(symbol, action) if action else None
    notices = {"權", "除權", "權息"} if listed else {"權", "除權", "除權息"}
    if row["權/息"] not in notices or listed and row["詳細資料"] != f"{code},{effective:%Y%m%d}":
        return None
    terms = read_terms(symbol, effective, row, source, capture)
    if not terms or terms["kind"] != "stock_distribution":
        return None
    if "basis_evidence" in proof:
        from ai_stock_sentinel.daily_radar.dividend_anchor import distribution_scale_matches, distribution_share_text

        basis = proof["basis_evidence"]
        previous = actions._numeric(row["除權息前收盤價"])
        raw_terms, terms_source, _ = reports[twse.RIGHTS_DETAIL if listed else actions.TPEX_DISTRIBUTIONS]
        share_text = distribution_share_text(raw_terms, terms_source, symbol, day)
        if (day != dates[1] or reason != actions.STOCK_DISTRIBUTION
                or basis["kind"] != "verified_ex_distribution_anchor" or basis["rights_terms"] != terms
                or basis["ex_date"] != day or basis["raw_close"] != previous
                or not distribution_scale_matches(number(basis["scale"]), previous, terms, share_text)):
            return None
    return _distribution_action(symbol, day, actions._numeric(row["除權息前收盤價"]), terms)


def _distribution_action(symbol, day, previous_close, terms):
    return {
        "symbol": symbol,
        "effective_date": day,
        "cash_per_share": terms.get("cash_per_share", 0),
        "halt_start": None,
        "previous_close": previous_close,
        "share_ratio": 1 + terms["free_shares_per_thousand"] / 1000,
    }


def window_events(events, dates):
    scope = set(dates[1:])
    return [event for event in events or () if event["effective_date"] in scope
            or event.get("start_date", event["effective_date"]) <= dates[-1] < event["effective_date"]]


def reduction_with_cash_dividends(events, symbol):
    if not symbol or not symbol.endswith(".TW") or len(events) < 2:
        return False
    reductions = [e for e in events if e.get("family") == "reduction"]
    if len(reductions) != 1:
        return False
    reduction, = reductions
    resume = reduction["effective_date"]
    halt = (reduction.get("action") or {}).get("halt_start") or reduction.get("start_date") or resume
    return all(e.get("family") == "rights" and e.get("notice") == "息" and (number(e.get("cash_dividend")) or 0) > 0
               and not halt <= e["effective_date"] <= resume for e in events if e is not reduction)


def _select_terminal_event(events, scope, rights_terms, *, symbol=None):
    terminals = []
    companions = []
    seen = set()
    for event in events:
        effective = event["effective_date"]
        if effective not in scope or effective in seen:
            return None
        seen.add(effective)
        if event["family"] == "reduction":
            action = event.get("action") or {}
            if not isinstance(action, dict) or not isinstance(action.get("type"), str):
                return None
            reason = actions.REDUCTION_REASONS.get(action.get("type"))
            if reason is None or (reason == actions.LOSS_REDUCTION_HALT
                                  and not actions.valid_reduction_event(action, reason)):
                return None
            terminals.append((event, reason, action, {}))
        elif event["family"] == "rights":
            terms = rights_terms.get(effective) or {}
            if terms.get("kind") == "stock_distribution" and terms.get("free_shares_per_thousand") is not None:
                terminals.append((event, actions.STOCK_DISTRIBUTION, None, terms))
            elif (
                (event.get("notice") == "息" and (number(event.get("cash_dividend")) or 0) > 0)
                or (event.get("notice") == "權" and terms.get("kind") == "cash_rights_issue")
            ):
                companions.append((event, terms))
            else:
                return None
        else:
            return None
    if len(terminals) != 1:
        return None
    terminal, = terminals
    event, reason, _, terms = terminal
    if companions:
        if reason in actions.REDUCTION_TYPES:
            if (not reduction_with_cash_dividends(events, symbol)
                    or any(t.get("kind") in {"cash_rights_issue", "stock_distribution"} for _, t in companions)):
                return None
        elif not (symbol and symbol.endswith(".TW") and event.get("notice") == "權息"
                  and (number(terms.get("cash_per_share")) or 0) > 0):
            return None
    return terminal, companions


def classify_action(candidate, sessions, official, *, anchor_evidence=None):
    from ai_stock_sentinel.daily_radar.terminal_integrity import _source

    dates = list(map(str, sessions))
    scope = set(dates[1:])
    if (
        official.event_coverage is None
        or not scope.issubset(official.event_coverage)
        or official.events is None
        or official.unavailable_dates.intersection(dates)
        or any(dates[0] <= d <= dates[-1] for d in official.partial_stock_dates)
    ):
        return None
    events = window_events(official.events, dates)
    symbol = candidate["symbol"]
    selected = _select_terminal_event(events, scope, official.rights_terms, symbol=symbol)
    if selected is None:
        return None
    (event, reason, action, terms), companions = selected
    effective = event["effective_date"]
    if reason == actions.STOCK_DISTRIBUTION:
        action = _distribution_action(symbol, effective, event["previous_close"], terms)
    halt = action.get("halt_start")
    if reason in actions.REDUCTION_TYPES and (
            halt not in dates[1:] or halt >= effective or action.get("effective_date") != effective
            or event.get("start_date", halt) != halt):
        return None
    halted = {d for d in dates if halt and halt <= d < effective}
    if any(day in official.stock for day in halted) or not _quotes_follow_calendar(official, dates):
        return None
    active = [d for d in dates if d not in halted]
    stock = _window(official.stock, active)
    benchmark = _window(official.benchmark, dates)
    if not stock or not benchmark or not official.report_sources:
        return None
    anchor = number((candidate.get("input_snapshot", {}).get("ohlcv") or {}).get("close"))
    expected = stock[0]["close"] * (anchor_evidence["scale"] if anchor_evidence else 1)
    if anchor is None or not isclose(anchor, expected, abs_tol=.00005 if anchor_evidence else PRICE_ABS_TOL, rel_tol=1e-7):
        return None
    receipts = [
        r.source for r in official.report_sources if r.start_date <= dates[-1] and dates[0] <= r.end_date
    ]
    if terms:
        receipts.append(terms["source"])
    companion_issue_sources = []
    for _, comp_terms in companions:
        if comp_terms and comp_terms.get("source"):
            receipts.append(comp_terms["source"])
            if symbol.endswith(".TW") and comp_terms.get("kind") == "cash_rights_issue":
                companion_issue_sources.append(comp_terms["source"])
    receipts.extend(official.stock[d].get("official_price_report") for d in active)
    receipts.extend(official.benchmark[d].get("official_price_report") for d in dates)
    if not receipts or not all(_source(r) for r in receipts):
        return None
    distinct = {r["source_url"]: r for r in receipts}
    if any(r["snapshot_sha256"] != distinct[r["source_url"]]["snapshot_sha256"] for r in receipts):
        return None
    mixed = symbol.endswith(".TW") and reason == actions.STOCK_DISTRIBUTION and action["cash_per_share"] > 0
    proof = {
        "version": MIXED_VERSION if mixed else VERSION,
        "reason": reason,
        "action": action,
        "action_reports": {
            r.source["source_url"]: r.payload
            for r in official.report_sources
            if r.start_date <= effective <= r.end_date
            and r.payload is not None
            and urlsplit(r.source["source_url"]).path in _report_paths(symbol, reason)
        },
        "benchmark_dates": dates,
        "stock_closes": {r["date"]: r["close"] for r in stock},
        "sources": [distinct[k] for k in sorted(distinct)],
    }
    reduction_dividends = reason in actions.REDUCTION_TYPES and bool(companions)
    if mixed or reduction_dividends:
        from ai_stock_sentinel.daily_radar.mixed_distribution_evidence import MARKET_PATHS, PRICE_PATHS
        market_paths = MARKET_PATHS if mixed else {twse.REDUCTION, twse.EX_RIGHTS}
        main_detail = twse.RIGHTS_DETAIL if mixed else actions.TWSE_REDUCTION_DETAIL
        proof["action_reports"] = {
            r.source["source_url"]: r.payload for r in official.report_sources
            if r.start_date <= dates[-1] and dates[0] <= r.end_date
            and (urlsplit(r.source["source_url"]).path in market_paths
                 or r.detail and r.start_date == effective and urlsplit(r.source["source_url"]).path == main_detail)
        }
        companion_dividend_days = {ev["effective_date"] for ev, _ in companions if ev.get("notice") == "息"}
        dividend_sources = {}
        for report in official.report_sources:
            if (report.detail and report.start_date in companion_dividend_days and report.payload is not None
                    and urlsplit(report.source["source_url"]).path == twse.RIGHTS_DETAIL):
                proof["action_reports"][report.source["source_url"]] = report.payload
                dividend_sources[report.start_date] = report.source
        if dividend_sources.keys() != companion_dividend_days:
            return None
    if reduction_dividends:
        proof["version"] = REDUCTION_WITH_DIVIDENDS_VERSION
        proof["companion_cash_dividends"] = [
            {"effective_date": ev["effective_date"], "previous_close": ev.get("previous_close"),
             "cash_per_share": ev["cash_dividend"], "source": dividend_sources[ev["effective_date"]]}
            for ev, _ in sorted(companions, key=lambda pair: pair[0]["effective_date"])
        ]
    if mixed:
        for source in companion_issue_sources:
            url = source["source_url"]
            if url not in official.cash_issue_detail_payloads:
                return None
            proof["action_reports"][url] = official.cash_issue_detail_payloads[url]
        proof["price_reports"] = {url: official.price_reports.get(url) for url in distinct if urlsplit(url).path in PRICE_PATHS}
        proof["sources"] = [r for r in proof["sources"] if r["source_url"] in proof["action_reports"]
                            or r["source_url"] in proof["price_reports"]]
    if anchor_evidence:
        proof["basis_evidence"] = anchor_evidence
    proof["sha256"] = fingerprint(proof)
    if matches(proof, reason, symbol, dates, published_close=anchor):
        return reason, proof
    return None


def _replay_reduction_with_dividends(proof, symbol, dates, active):
    from ai_stock_sentinel.daily_radar.next_open_action_scope import _action_event
    from ai_stock_sentinel.daily_radar.terminal_integrity import valid_companion_cash_dividends

    code = symbol.split(".")[0]
    first, last = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
    window = {first + timedelta(days=i) for i in range(1, (last - first).days + 1)}
    fields = {twse.EX_RIGHTS: "資料日期", twse.REDUCTION: "恢復買賣日期"}
    inventory = {path: {} for path in fields}
    details = {}
    reports = proof["action_reports"]
    sources = {s["source_url"]: s for s in proof["sources"]}
    if (not valid_companion_cash_dividends(proof, proof["reason"], symbol, active[1:],
                                           proof["action"]["effective_date"], ())
            or len(sources) != len(proof["sources"])
            or any(url not in reports for url in sources if urlsplit(url).path in fields)):
        return False
    for url, raw in reports.items():
        uri = urlsplit(url)
        path = uri.path
        query = parse_qsl(uri.query, keep_blank_values=True)
        params = dict(query)
        source = sources[url]
        if (uri._replace(query="").geturl() != twse.TWSE + path or len(params) != len(query)
                or source["snapshot_sha256"] != fingerprint(raw)):
            return False
        if path in (twse.RIGHTS_DETAIL, actions.TWSE_REDUCTION_DETAIL):
            key = (path, frozenset(params.items()))
            if key in details:
                return False
            details[key] = raw, source
            continue
        if (path not in fields or set(params) - {"response"} != {"startDate", "endDate"}
                or params.get("response", "json") != "json"):
            return False
        start, end = (date.fromisoformat(params[k]) for k in ("startDate", "endDate"))
        observed = {d: None for d in window if start <= d <= end}
        for day, row in twse._dated_rows(raw, params, fields[path], [], allow_empty_status="requested_subrange" not in source):
            if day in observed and str(row["股票代號"]).strip() == code:
                if observed[day] is not None:
                    return False
                observed[day] = twse.market_event_facts(path, row)
        # Overlapping snapshots must also agree on the absence of an event.
        if any(inventory[path][d] != observed[d] for d in inventory[path].keys() & observed.keys()):
            return False
        inventory[path].update(observed)
    if any(rows.keys() != window for rows in inventory.values()):
        return False

    def capture(path, params):
        return details.pop((path, frozenset(params.items())))

    def notices(path):
        return [(day, row) for day, row in inventory[path].items() if row is not None]

    action, _ = actions._twse_reduction_with_dividends(code, notices(twse.REDUCTION), notices(twse.EX_RIGHTS), capture)
    if (details or not action or not action.companion_cash_dividends or _action_event(symbol, action) != proof["action"]
            or [d.evidence() for d in action.companion_cash_dividends] != proof["companion_cash_dividends"]):
        return False
    for dividend in action.companion_cash_dividends:
        day = str(dividend.effective_date)
        previous = active[active.index(day) - 1]
        if not isclose(proof["stock_closes"][previous], dividend.previous_close, rel_tol=0, abs_tol=PRICE_ABS_TOL):
            return False
    return True


def matches(proof, reason, symbol, dates, *, published_close=None):
    if (not isinstance(proof, dict) or proof.get("version") not in (VERSION, MIXED_VERSION, REDUCTION_WITH_DIVIDENDS_VERSION)
            or reason != proof.get("reason")):
        return False
    reduction_dividends = proof["version"] == REDUCTION_WITH_DIVIDENDS_VERSION
    if (reduction_dividends != ("companion_cash_dividends" in proof)
            or reduction_dividends and (reason not in actions.REDUCTION_TYPES or not symbol.endswith(".TW"))):
        return False
    if proof.get("sha256") != fingerprint({k: v for k, v in proof.items() if k != "sha256"}):
        return False
    action = proof.get("action")
    if not isinstance(action, dict):
        return False
    day, halt = action.get("effective_date"), action.get("halt_start")
    ratio, cash, previous = (
        number(action.get(k)) for k in ("share_ratio", "cash_per_share", "previous_close")
    )
    if (
        action.get("symbol") != symbol
        or len(dates) < 2
        or dates != sorted(set(dates))
        or day not in dates[1:]
        or proof.get("benchmark_dates") != dates
        or not proof.get("sources")
        or not isinstance(proof["sources"], list)
        or None in (ratio, cash, previous)
    ):
        return False
    if proof["version"] == MIXED_VERSION:
        if not (reason == actions.STOCK_DISTRIBUTION and symbol.endswith(".TW")
                and halt is None and ratio > 1 and 0 < cash < previous):
            return False
    elif reason in actions.REDUCTION_TYPES:
        if not (halt in dates[1:] and halt < day and actions.valid_reduction_event(action, reason)):
            return False
    elif reason != actions.STOCK_DISTRIBUTION or halt is not None or ratio <= 1 or (
        cash != 0 if symbol.endswith(".TW") else not (0 <= cash < previous)
    ):
        return False
    distribution = (reason == actions.STOCK_DISTRIBUTION and proof["version"] == VERSION
                    and (symbol.endswith(".TWO") or symbol.endswith(".TW") and cash == 0))
    if "basis_evidence" in proof and (day != dates[1] or not (distribution or proof["version"] == MIXED_VERSION)):
        return False
    active = [d for d in dates if not halt or not halt <= d < day]
    closes = proof.get("stock_closes") or {}
    try:
        if distribution and ("basis_evidence" in proof or published_close is not None):
            basis = proof.get("basis_evidence", {})
            if not isclose(closes[dates[0]] * (number(basis["scale"]) if basis else 1), number(published_close),
                           abs_tol=.00005 if basis else PRICE_ABS_TOL, rel_tol=1e-7):
                return False
        replay = proof
        if proof["version"] == MIXED_VERSION:
            from ai_stock_sentinel.daily_radar.mixed_distribution_evidence import verified_action_reports
            reports = verified_action_reports(proof, symbol, dates, number(published_close))
            if not reports:
                return False
            replay = proof | {"action_reports": reports}
        if reduction_dividends:
            if (not _replay_reduction_with_dividends(proof, symbol, dates, active)
                    or published_close is not None and not isclose(
                        closes[dates[0]], number(published_close), rel_tol=1e-7, abs_tol=PRICE_ABS_TOL)):
                return False
        elif _reported_action(replay, symbol, day, reason, dates) != action:
            return False
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, ArithmeticError):
        return False
    return (
        _covers_sources(proof["sources"], reason, symbol, day, halt, dates)
        and isinstance(closes, dict)
        and set(closes) == set(active)
        and all(number(v) is not None and number(v) > 0 for v in closes.values())
        and isclose(
            number(closes[active[active.index(day) - 1]]), previous, rel_tol=1e-7, abs_tol=PRICE_ABS_TOL
        )
    )


def matches_calendar(row, calendar, *, symbol, signal, cutoff, published_close=None):
    from ai_stock_sentinel.calibration.forward_validation import parse_date

    if (
        calendar is None
        or cutoff is None
        or row["window_days"] < 1
        or signal not in calendar.sessions
        or row.get("status") != "skipped"
    ):
        return False
    sessions = [d for d in calendar.sessions if signal < d <= cutoff][: row["window_days"]]
    return (
        len(sessions) == row["window_days"]
        and parse_date(row.get("target_date")) == sessions[-1]
        and matches(
            (row.get("outcome") or {}).get(KEY),
            row["skip_reason"],
            symbol,
            list(map(str, [signal, *sessions])), published_close=published_close,
        )
    )
