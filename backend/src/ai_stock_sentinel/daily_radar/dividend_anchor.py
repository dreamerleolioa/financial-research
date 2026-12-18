"""Verify a published signal's price units from its frozen technical inputs."""
from collections.abc import Mapping
from datetime import date
from math import isclose
from urllib.parse import urlsplit

from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.daily_radar import price_acceptance as prices
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

LEVELS = ("support_level", "resistance_level", "ma20")


def _snapshot_inputs(snapshot):
    def pick(data, keys):
        return {k: data.get(k) for k in keys} if isinstance(data, Mapping) else {}
    if not isinstance(snapshot, Mapping):
        return None
    replay = snapshot.get("replay_input")
    record = replay.get("record") if isinstance(replay, Mapping) else None
    if not isinstance(record, Mapping) or not isinstance(record.get("technical_profile"), Mapping):
        return None
    history = record.get("price_history")
    if not isinstance(history, list) or len(history) < 21:
        return None
    return {"symbol": record.get("symbol"), "date": record.get("record_date"),
            "history": history[-21:], "quality": (record.get("technical_profile") or {}).get("data_quality"),
            "ohlcv": pick(snapshot.get("ohlcv"), prices.OHLC_PRICE_FIELDS),
            "record_ohlcv": pick(record.get("ohlcv"), prices.OHLC_PRICE_FIELDS),
            "levels": pick(snapshot.get("indicators"), LEVELS), "record_levels": pick(record.get("indicators"), LEVELS)}


def _close(actual, expected):
    observed = number(actual)
    return observed is not None and isclose(observed, expected, rel_tol=1e-7, abs_tol=.00005)


def prove_history(candidate, snapshot, stock, index, scale):
    data = _snapshot_inputs(snapshot)
    if not data or data["symbol"] != candidate["symbol"] or data["date"] != candidate["record_date"]:
        return None
    history = data["history"]
    days = [r.get("date") for r in history if isinstance(r, dict)]
    stock_source = "tpex_trading_stock" if candidate["symbol"].endswith(".TWO") else "twse_stock_day"
    if (len(days) != 21 or not all(isinstance(d, str) for d in days) or days != sorted(set(days))
            or days[-1] != data["date"] or [r["date"] for r in stock] != days or [r["date"] for r in index] != days
            or any(r.get("price_source") != stock_source or not prices._quote(r) for r in stock)
            or any(r.get("price_source") != "twse_index_history" or not prices._quote(r) for r in index)):
        return None
    quality = data["quality"]
    if not isinstance(quality, Mapping):
        return None
    levels = data["levels"]
    projected = candidate["input_snapshot"]
    if (quality.get("ohlcv_aligned") is not True or quality.get("price_level_completed_bars_only") is not True
            or quality.get("price_level_basis") != "ohlc_high_low" or quality.get("data_date") != days[-1]
            or quality.get("price_level_data_date") != days[-2] or data["record_ohlcv"] != data["ohlcv"]
            or data["record_levels"] != levels or data["ohlcv"].get("close") != projected["ohlcv"].get("close")
            or any(levels.get(k) != projected["indicators"].get(k) for k in LEVELS)):
        return None
    if (any(not _close(data["ohlcv"].get(k), stock[-1][k] * scale) for k in prices.OHLC_PRICE_FIELDS)
            or any(not _close(r.get("close"), raw["close"] * scale) for r, raw in zip(history, stock))
            or not _close(levels.get("support_level"), min(r["low"] for r in stock[:-1]) * scale)
            or not _close(levels.get("resistance_level"), max(r["high"] for r in stock[:-1]) * scale)
            or not _close(levels.get("ma20"), sum(r["close"] for r in stock[-20:]) / 20 * scale)):
        return None
    return {"kind": "verified_ex_dividend_anchor", "scale": scale, "reference_dates": days,
            "candidate_history_sha256": fingerprint(data), "official_history_sha256": fingerprint([
                [r["date"], *[r[k] for k in prices.OHLC_PRICE_FIELDS]] for r in stock]),
            "official_sources": sorted({r["official_price_report"]["source_url"] for r in [*stock, *index]
                                        if r.get("official_price_report")})}


def distribution_scale_matches(scale, raw, terms, share_text):
    from ai_stock_sentinel.calibration.official_corporate_actions import MAX_OFFICIAL_SHARE_ROUNDING, _rounding_radius

    # read_terms omits the cash key on a verified pure rights notice.
    cash = number(terms.get("cash_per_share", 0 if terms.get("kind") == "stock_distribution" else None))
    free = number(terms.get("free_shares_per_thousand"))
    if (not scale or scale <= 0 or not raw or raw <= 0 or cash is None or not 0 <= cash < raw
            or free is None or free <= 0 or free != number(share_text)
            or terms.get("issued_shares") or terms.get("subscription_shares_per_thousand") or terms.get("subscription_price")):
        return False
    radius = float(_rounding_radius(share_text, MAX_OFFICIAL_SHARE_ROUNDING))
    low, high = 1 + (free - radius) / 1000, 1 + (free + radius) / 1000
    if cash == 0:
        return 1 / high - 1e-5 <= scale <= 1 / low + 1e-5
    # Each convention has its own interval; scales between them remain invalid.
    for numerator, offset in ((1 - cash / raw, 0), (1, cash / raw)):
        if numerator / high - offset - 1e-5 <= scale <= numerator / low - offset + 1e-5:
            return True
    return False


def distribution_share_text(payload, source, symbol, day):
    from ai_stock_sentinel.calibration import official_corporate_actions as actions
    from ai_stock_sentinel.calibration import twse_rights_recovery as twse
    from ai_stock_sentinel.calibration.research_prices import TPEX

    if not isinstance(payload, dict) or fingerprint(payload) != source.get("snapshot_sha256"):
        return None
    origin_path = urlsplit(source["source_url"])._replace(query="").geturl()
    if symbol.endswith(".TWO"):
        if origin_path != TPEX + actions.TPEX_DISTRIBUTIONS:
            return None
        field = "每仟股無償配股"
        rows = actions.tpex_report_rows(payload, ["代號", "除權息日期", field])
        own = [r for r in rows if str(r["代號"]).strip() == symbol.removesuffix(".TWO")
               and str(actions._roc_date(r["除權息日期"])) == day]
        return actions._decimal_text(own[0][field]) if len(own) == 1 else None
    if origin_path != twse.TWSE + twse.RIGHTS_DETAIL:
        return None
    field = "A. 按普通股股東持股比例每千股無償配股"
    row, = twse._report_rows(payload, [field])
    return actions._decimal_text(row[field], "股")


def recover(candidate, days, vendor, official, provider, load_snapshot):
    dates = list(map(str, days))
    needed = set(dates[1:])
    if (not candidate["symbol"].endswith((".TW", ".TWO")) or not needed.issubset(official.event_coverage or ())
            or set(dates).intersection(official.unavailable_dates | official.partial_stock_dates | official.unavailable_terms)
            or official.events is None or not prices._quotes_follow_calendar(official, dates)):
        return None
    events = [e for e in official.events if e["effective_date"] == dates[1]]
    if len(events) != 1 or events[0].get("family") != "rights":
        return None
    event = events[0]
    raw = number(official.stock.get(dates[0], {}).get("close"))
    if not raw or not _close(event.get("previous_close"), raw):
        return None
    if event.get("notice") in {"息", "除息"}:
        cash = prices._cash_dividends(events, needed)
        if not cash or not 0 < cash[dates[1]] < raw:
            return None
        scale = (raw - cash[dates[1]]) / raw
        extra = {"kind": "verified_ex_dividend_anchor", "ex_date": dates[1], "raw_close": raw,
                 "cash_per_share": cash[dates[1]]}
    elif event.get("notice") in {"權", "除權", "權息", "除權息"} and (
            terms := official.rights_terms.get(dates[1], {})).get("kind") == "stock_distribution":
        if (terms.get("symbol") != candidate["symbol"] or terms.get("date") != dates[1]
                or (event["notice"] in {"權", "除權"}) != (number(terms.get("cash_per_share", 0)) == 0)):
            return None
        anchor = number(candidate["input_snapshot"]["ohlcv"].get("close"))
        if anchor is None:
            return None
        scale = anchor / raw
        report = next((r for r in official.report_sources if r.source == terms.get("source")
                       and r.start_date <= dates[1] <= r.end_date), None)
        if report is None:
            return None
        share_text = distribution_share_text(report.payload, report.source, candidate["symbol"], dates[1])
        if not distribution_scale_matches(scale, raw, terms, share_text):
            return None
        extra = {"kind": "verified_ex_distribution_anchor", "ex_date": dates[1], "raw_close": raw,
                 "rights_terms": terms}
    elif event.get("notice") in {"權", "除權", "權息", "除權息"}:
        from ai_stock_sentinel.daily_radar.rights_prices import _issue
        issue = _issue(event, official.rights_terms.get(dates[1], {}), candidate["symbol"], raw)
        if issue is None:
            return None
        scale, term_proof = issue
        extra = {"kind": "verified_ex_rights_anchor", "ex_date": dates[1], "raw_close": raw,
                 "rights_terms": term_proof}
    else:
        return None
    if not _close(candidate["input_snapshot"]["ohlcv"].get("close"), raw * scale):
        return None
    snapshot = candidate["input_snapshot"]
    if not _snapshot_inputs(snapshot) and load_snapshot is not None:
        snapshot = load_snapshot(candidate["candidate_id"])
    inputs = _snapshot_inputs(snapshot)
    if not inputs:
        return None
    point = inputs["history"][0]
    first_date = point.get("date") if isinstance(point, dict) else None
    start = date.fromisoformat(first_date) if isinstance(first_date, str) else None
    if start is None or not 20 <= (days[0] - start).days <= 60:
        return None
    def history(ticker):
        return provider.official_research_history(ticker, start_date=start, end_date=days[0])
    stock = history(candidate["symbol"])
    if not stock or not prices.quotes_match(stock[-1], official.stock[dates[0]]):
        return None
    proof = prove_history(candidate, snapshot, stock, history("TAIEX"), scale)
    if not proof:
        return None
    proof.update(extra)
    return prices._signal_close_prices(candidate, days, vendor, official, anchor_evidence=proof)


def check_published_inputs(session, candidate_id, row):
    price_proof = (row.get("outcome") or {}).get(prices.PRICE_EVIDENCE) or {}
    from ai_stock_sentinel.daily_radar.signal_action_evidence import KEY

    action_proof = (row.get("outcome") or {}).get(KEY) or {}
    kinds = {"verified_ex_dividend_anchor", "verified_ex_rights_anchor", "verified_ex_distribution_anchor"}
    bases = [basis for proof in (price_proof, action_proof)
             if (basis := proof.get("basis_evidence")) and basis.get("kind") in kinds]
    if bases:
        from sqlalchemy import select
        from ai_stock_sentinel.db.models import DailyRadarCandidate
        snapshot = session.scalar(select(DailyRadarCandidate.input_snapshot).where(
            DailyRadarCandidate.id == candidate_id).with_for_update(read=True))
        published = fingerprint(_snapshot_inputs(snapshot))
        if any(basis.get("candidate_history_sha256") != published for basis in bases):
            from ai_stock_sentinel.daily_radar.validation_preparation import ValidationAcceptanceConflict
            raise ValidationAcceptanceConflict("signal_price_anchor_inputs_changed")
