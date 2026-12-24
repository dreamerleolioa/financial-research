"""Reopen eligible corporate-action reviews while respecting recorded price dependencies."""
from calendar import monthrange
from datetime import date, timedelta

from sqlalchemy import and_, select

from ai_stock_sentinel.calibration import official_corporate_actions as actions
from ai_stock_sentinel.calibration import twse_rights_recovery as twse
from ai_stock_sentinel.calibration.forward_validation import number
from ai_stock_sentinel.calibration.research_prices import INDEX_URL, STOCK_URL, TPEX, TPEX_STOCK_PATH
from ai_stock_sentinel.db.models import RadarSourceSnapshot, RadarWorkItem
from ai_stock_sentinel.daily_radar import signal_action_evidence
from ai_stock_sentinel.daily_radar.mixed_distribution_evidence import MARKET_PATHS, _official_query
from ai_stock_sentinel.daily_radar.rights_terms import read_terms, supported_cash_issue_window
from ai_stock_sentinel.daily_radar.source_snapshots import PARSER_VERSION, SourceSnapshotStore, fingerprint
from ai_stock_sentinel.daily_radar.source_work import provider_gate_identity
from ai_stock_sentinel.daily_radar.work_queue import aware

MIXED_ISSUE_POLICY = "twse-mixed-paid-issue-v1"
PREVIOUS_REVIEW_RULES_POLICY = "radar-review-rules-v2"
V3_POLICY = "radar-review-rules-v3"
V4_POLICY = "radar-review-rules-v4"
V5_POLICY = "radar-review-rules-v5"
REVIEW_RULES_POLICY = "radar-review-rules-v6"
REVIEW_RULES_POLICIES = (PREVIOUS_REVIEW_RULES_POLICY, V3_POLICY, V4_POLICY, V5_POLICY, REVIEW_RULES_POLICY)
REVIEW_RULES_REASONS = {
    "official_corporate_action_in_window", "adjustment_factor_unverified", "signal_price_anchor_mismatch",
    "official_validation_price_missing", "validation_price_source_unavailable",
}


class _UnrecordedReport(ValueError):
    pass


def _recorded_capture(db, result):
    proofs = {p['request_hash']: p for p in result.get('source_observations') or () if p.get('request_hash')}

    def capture(provider, url, params):
        key = fingerprint({'provider': provider, 'url': url, 'params': params, 'parser_version': PARSER_VERSION})
        if key not in proofs:
            raise _UnrecordedReport
        proof = proofs[key]
        snapshot = db.get(RadarSourceSnapshot, proof['snapshot_id']) if proof.get('snapshot_id') else None
        if snapshot is None or snapshot.request_hash != key or snapshot.payload_hash != proof.get('snapshot_sha256'):
            raise ValueError('rights_report_not_in_review')
        return SourceSnapshotStore._read(snapshot)

    return capture


def _recorded_terms_reader(db, result, symbol, signal, target):
    capture = _recorded_capture(db, result)

    def twse_report(path, params):
        return capture('twse', twse.TWSE + path, params)

    def tpex_report(path, params):
        return capture('tpex', TPEX + path, params)

    def terms_for(event, *, missing=None):
        if event.get("notice") not in {"權", "權息", "除權", "除權息"}:
            return None
        try:
            day = date.fromisoformat(event['effective_date'])
            if symbol.endswith('.TW'):
                return read_terms(symbol, day, {'權/息': event['notice']}, None, twse_report)
            # The original collector requested each exchange report by window-clipped month.
            period = (max(signal, day.replace(day=1)), min(target, day.replace(day=monthrange(day.year, day.month)[1])))
            rows, receipt = actions._tpex_events(tpex_report, actions.TPEX_DISTRIBUTIONS, period,
                symbol.split('.')[0], '除權息日期', '代號', ['權/息'])
            matching = [r for d, r in rows if d == day and r['權/息'] == event['notice']]
            if len(matching) == 1:
                return read_terms(symbol, day, matching[0], receipt, None)
        except _UnrecordedReport:
            return missing
        except (ValueError, KeyError, TypeError):
            return None

    return terms_for


def _recorded_cash_issue(db, result, symbol, signal, target):
    terms_for = _recorded_terms_reader(db, result, symbol, signal, target)
    try:
        return any(supported_cash_issue_window(
            row['outcome'].get('official_event_review', {}).get('events'), str(signal), str(target), terms_for,
        ) for row in result.get('after', []))
    except (ValueError, KeyError, TypeError):
        return False


def _review_window_events(outcome, signal, target, symbol=None):
    events = (outcome.get("official_event_review") or {}).get("events") or []
    if any(not e.get("effective_date") or e.get("start_date", e["effective_date"]) <= target < e["effective_date"]
           for e in events):
        return []
    inside = [e for e in events if signal < e["effective_date"] <= target]
    if (len({e["effective_date"] for e in inside}) != len(inside)
            or any(e.get("family") not in {"rights", "reduction"} for e in inside)
            or len(inside) > 1 and any(e["family"] == "reduction" for e in inside)
            and not signal_action_evidence.reduction_with_cash_dividends(inside, symbol)):
        return []
    return inside


def _recorded_settleable_action(db, result, symbol, signal, target):
    if _recorded_cash_issue(db, result, symbol, signal, target):
        return True
    terms_for = _recorded_terms_reader(db, result, symbol, signal, target)
    for row in result.get('after', []):
        inside = _review_window_events(row.get("outcome") or {}, str(signal), str(target), symbol)
        if not inside:
            continue
        scope = {e["effective_date"] for e in inside}
        terms = {e["effective_date"]: terms_for(e) for e in inside if e["family"] == "rights"}
        if signal_action_evidence._select_terminal_event(inside, scope, terms, symbol=symbol) is not None:
            return True
    return False


def _v3_action_replay(inside, symbol, lane, signal, target, terms_for):
    if symbol.endswith(".TWO") and any(e.get("notice") == "除權息" for e in inside):
        return supported_cash_issue_window(inside, signal, target, lambda e: terms_for(e, missing=e))
    if not symbol.endswith(".TW") or len(inside) < 2:
        return False
    if any(e["family"] == "reduction" for e in inside):
        return True  # _review_window_events already verified the companions.
    if lane != "next_open" or sum(e.get("notice") == "權息" for e in inside) != 1:
        return False
    dist_event = next(e for e in inside if e.get("notice") == "權息")
    dist_terms = terms_for(dist_event, missing={"kind": "stock_distribution"})
    if not dist_terms or dist_terms.get("kind") != "stock_distribution":
        return False
    for event in inside:
        if event.get("notice") == "權息":
            continue
        if event.get("notice") != "權":
            return False
        # Old reviews can lack the detail entirely. A captured, contradictory
        # detail is evidence against replaying this window.
        terms = terms_for(event, missing={"kind": event.get("kind", "cash_rights_issue")})
        if not terms or terms.get("kind") != "cash_rights_issue":
            return False
    return any(event["effective_date"] > dist_event["effective_date"] for event in inside)


def _entry_action_replay(db, scope, inside, signal, target, terms_for):
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar

    # The entry candle already trades ex-rights.
    # A later paid issue is supported on TWSE, ordinary held dividends on either exchange.
    events = sorted(inside, key=lambda event: event["effective_date"])
    entry, *held = events
    if entry["family"] != "rights" or entry.get("notice") not in {"權", "權息", "除權", "除權息", "息", "除息"}:
        return False
    if any(event["family"] != "rights" for event in held):
        return False
    paid = [event for event in held if event.get("notice") not in {"息", "除息"} or not event.get("cash_dividend")]
    if paid and (len(held) != 1 or not scope["symbol"].endswith(".TW") or paid[0].get("notice") != "權"):
        return False
    if not scope.get("as_of_date") or not scope.get("calendar_revision") or not scope.get("window_days"):
        return False
    calendar = load_calendar(db, start_date=signal, as_of_date=date.fromisoformat(scope["as_of_date"]))
    if calendar is None:
        return False
    days = [str(day) for day in calendar.sessions if signal <= day <= target]
    if (len(days) != scope["window_days"] + 1 or days[0] != str(signal) or days[-1] != str(target)
            or fingerprint(days) != scope["calendar_revision"] or entry["effective_date"] != days[1]
            or any(event["effective_date"] not in days[2:] for event in held)):
        return False
    if paid:
        terms = terms_for(paid[0], missing={"kind": paid[0].get("kind", "cash_rights_issue")})
        if not terms or terms.get("kind") != "cash_rights_issue":
            return False
    if entry.get("notice") not in {"息", "除息"}:
        terms = terms_for(entry, missing={"kind": entry.get("kind", "stock_distribution")})
        if not terms or terms.get("kind") != "stock_distribution":
            return False
    return True


def _v2_reduction_gap(result, event, symbol, start, end):
    # Legacy reviews may retain only the action identity. Contradictory
    # recorded terms cannot be repaired by collecting a missing month.
    action = event.get("action") or {}
    if (not isinstance(action, dict) or not isinstance(action.get("type"), str)
            or action["type"] not in actions.REDUCTION_REASONS
            or action.get("symbol", symbol) != symbol or action.get("effective_date") != event["effective_date"]
            or not isinstance(action.get("halt_start"), str)
            or not str(start) < action["halt_start"] < event["effective_date"] <= str(end)
            or action["halt_start"] != event.get("start_date", action["halt_start"])):
        return False
    fields = ("share_ratio", "cash_per_share", "previous_close")
    reason = actions.REDUCTION_REASONS[action["type"]]
    if reason == actions.LOSS_REDUCTION_HALT or any(k in action for k in fields):
        if (not actions.valid_reduction_event(action, reason)
                or number(action["cash_per_share"]) >= number(action["previous_close"])):
            return False

    # A snapshot may cover several clipped months, or only part of the first
    # or last one. Require continuous coverage for each separate market report.
    ranges = {path: [] for path in MARKET_PATHS}
    for source in result.get("source_observations") or ():
        try:
            path, params = _official_query(source.get("source_url") or "")
            if path in ranges and set(params) == {"response", "startDate", "endDate"}:
                first, last = (date.fromisoformat(params[k]) for k in ("startDate", "endDate"))
                ranges[path].append((first.toordinal(), last.toordinal()))
        except (KeyError, TypeError, ValueError):
            continue
    for periods in ranges.values():
        through = start.toordinal() - 1
        for first, last in sorted(periods):
            if first > through + 1:
                break
            through = max(through, last)
        if through < end.toordinal():
            return True
    return False


def _recorded_pure_distribution(db, scope, result):
    """An anchor refusal can lack official_event_review. Reparse only its archived reports."""
    from ai_stock_sentinel.daily_radar.trading_calendar import load_calendar

    symbol = scope["symbol"]
    code = symbol.split(".")[0]
    signal, target = map(date.fromisoformat, (scope["signal_date"], scope["expected_target_date"]))
    entry = signal + timedelta(days=1)
    if scope.get("calendar_revision") and scope.get("as_of_date"):
        calendar = load_calendar(db, start_date=signal, as_of_date=date.fromisoformat(scope["as_of_date"]))
        if calendar is not None:
            days = [d for d in calendar.sessions if signal <= d <= target]
            if (len(days) < 2 or days[0] != signal or days[-1] != target
                    or scope.get("window_days", len(days) - 1) != len(days) - 1
                    or fingerprint(list(map(str, days))) != scope["calendar_revision"]):
                return False
            entry = days[1]
    if entry > target:
        return False

    capture = _recorded_capture(db, result)
    notices = []
    if symbol.endswith(".TW"):
        # A cached TWT49U snapshot can cover a wider range than this window.
        for source in result.get("source_observations") or ():
            url = source.get("source_url", "")
            if not url.startswith(twse.TWSE + twse.EX_RIGHTS + "?"):
                continue
            path, params = _official_query(url)
            if (set(params) != {"response", "startDate", "endDate"}
                    or not params["startDate"] <= entry.strftime("%Y%m%d") <= params["endDate"]):
                continue
            raw, _ = capture("twse", twse.TWSE + path, params)
            rows = twse._dated_rows(raw, params, "資料日期", ["權/息", "詳細資料"])
            matching = [r for d, r in rows if d == entry and str(r["股票代號"]).strip() == code]
            if len(matching) != 1 or str(matching[0]["詳細資料"]).strip() != f"{code},{entry:%Y%m%d}":
                return False
            notices.append(matching[0]["權/息"])
    elif symbol.endswith(".TWO"):
        period = (max(signal, entry.replace(day=1)), min(target, entry.replace(day=monthrange(entry.year, entry.month)[1])))
        rows, _ = actions._tpex_events(lambda path, params: capture("tpex", TPEX + path, params),
                                     actions.TPEX_DISTRIBUTIONS, period, code, "除權息日期", "代號", ["權/息"])
        notices = [r["權/息"] for day, r in rows if day == entry]
    if len(set(notices)) != 1 or notices[0] not in {"權", "除權"}:
        return False
    terms_for = _recorded_terms_reader(db, result, symbol, signal, target)
    terms = terms_for({"notice": notices[0], "effective_date": str(entry)})
    return bool(terms and terms["kind"] == "stock_distribution" and terms.get("cash_per_share", 0) == 0)


def _review_rules_replay_due(db, window, scope, result, *, reviewed_v2, reviewed_v3, reviewed_v4=False):
    history = (scope.get("review_rules_policy"), result.get("review_rules_policy"), scope.get("review_rules_policy_scheduled"))
    if REVIEW_RULES_POLICY in history:
        return False
    if window.reason == "adjustment_factor_unverified":
        return window.lane == "signal_close" and scope.get("symbol", "").endswith((".TW", ".TWO"))
    if V5_POLICY in history:
        return False
    if reviewed_v4 or V4_POLICY in history:
        if (window.lane != "signal_close" or window.reason != "signal_price_anchor_mismatch"
                or not result.get("source_observations")):
            return False
        try:
            return _recorded_pure_distribution(db, scope, result)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            return False
    symbol = scope.get("symbol", "")
    if window.reason == "official_validation_price_missing":
        return symbol.endswith(".TWO") and window.lane in {"signal_close", "next_open"}
    if window.reason == "validation_price_source_unavailable":
        return window.lane == "signal_close" and symbol.endswith(".TW")
    if window.reason == "signal_price_anchor_mismatch":
        if window.lane != "signal_close":
            return False
        if not reviewed_v2 and symbol.endswith(".TW"):
            return True
        # Some legacy inventories have only a reason, with no collection of
        # the affected basis. A v3 receipt or a recorded price refusal identifies it.
        collected = reviewed_v3 or any(row.get("skip_reason") == window.reason for row in result.get("after", []))
        return collected and symbol.endswith((".TW", ".TWO"))
    if window.reason != "official_corporate_action_in_window":
        return False
    signal, target = scope.get("signal_date"), scope.get("expected_target_date")
    start, end = date.fromisoformat(signal), date.fromisoformat(target)
    terms_for = _recorded_terms_reader(db, result, symbol, start, end)
    for row in result.get("after", []):
        outcome = row.get("outcome") or {}
        inside = _review_window_events(outcome, signal, target, symbol)
        if not inside:
            continue
        if window.lane == "signal_close" and symbol.endswith(".TW"):
            reduction = next((e for e in inside if e["family"] == "reduction"), None)
            # Before empty TWT49U slices were accepted, v2 could skip the
            # remaining reports in that month without recording collection_gap.
            gap = result.get("collection_gap")
            legacy_gap = (reduction and reviewed_v2 and not reviewed_v3 and gap is None
                          and _v2_reduction_gap(result, reduction, symbol, start, end))
            if (reduction and (gap == "validation_price_source_unavailable" or legacy_gap)
                    and _recorded_settleable_action(db, result | {"after": [row]}, symbol, start, end)):
                return True
        if window.lane == "next_open" and _entry_action_replay(db, scope, inside, start, end, terms_for):
            return True
        if not reviewed_v3 and _v3_action_replay(inside, symbol, window.lane, signal, target, terms_for):
            return True
        if reviewed_v2:
            continue
        if len(inside) > 1:
            if not symbol.endswith(".TW") or not any(e.get("notice") == "權息" for e in inside):
                continue
            if window.lane == "signal_close":
                if _recorded_settleable_action(db, result | {"after": [row]}, symbol, start, end):
                    return True
            elif window.lane == "next_open":
                # Legacy reviews may predate detail capture. Only one mixed notice
                # with separate paid issues can be the next-open distribution replay.
                companions = [e for e in inside if e.get("notice") != "權息"]
                if len(companions) == len(inside) - 1 and all(
                    e.get("notice") == "權" and (terms_for(e) or {}).get("kind") in {None, "cash_rights_issue"}
                    for e in companions
                ):
                    return True
            continue
        event, = inside
        notice = event.get("notice")
        if window.lane == "next_open":
            diags = outcome.get("event_validation_diagnostics")
            if ((event["family"] == "reduction" or notice in {"權", "除權", "權息", "除權息"})
                    and isinstance(diags, list)
                    and any(d.get("reason") == "official_corporate_action_unexplained_benchmark" for d in diags)):
                return True
            if symbol.endswith(".TW") and notice == "權" and diags == []:
                return True
        elif window.lane == "signal_close":
            if event["family"] == "reduction" or (symbol.endswith(".TWO") and notice == "除權息"):
                return True
            if symbol.endswith(".TW") and (notice == "權息"
                    or notice == "權" and (terms_for(event) or {}).get("kind") == "stock_distribution"):
                return True
    return False


def _mixed_issue_replay_due(db, scope, result):
    if (scope.get("mixed_issue_policy") == MIXED_ISSUE_POLICY or result.get("mixed_issue_policy") == MIXED_ISSUE_POLICY
            or not scope.get("symbol", "").endswith(".TW") or not result.get("source_observations")):
        return False
    signal, target = scope.get("signal_date"), scope.get("expected_target_date")
    for row in result.get("after", []):
        inside = _review_window_events(row.get("outcome") or {}, signal, target, scope["symbol"])
        mixed_count = sum(e.get("family") == "rights" and e.get("notice") == "權息" for e in inside)
        if not mixed_count:
            continue
        if mixed_count == 1 and all(e.get("family") == "rights" and (e.get("notice") == "權息" or
               (e.get("notice") == "息" and isinstance(e.get("cash_dividend"), (int, float))
                and e["cash_dividend"] > 0)) for e in inside):
            return True
        if _recorded_cash_issue(db, result | {"after": [row]}, scope["symbol"], date.fromisoformat(signal), date.fromisoformat(target)):
            return True
    return False


def _price_retry_at(db, waits, symbol, signal, target, now):
    if not waits:
        return None
    first_month, last_month = signal.strftime('%Y%m'), target.strftime('%Y%m')
    captures = db.scalars(select(RadarWorkItem).where(
        RadarWorkItem.stage == 'source-capture', RadarWorkItem.work_key.in_(waits)))
    retry_times = []
    gates = set()
    for capture in captures:
        request = capture.scope['request']
        url, params = request.get('url'), request['params']
        month = params.get('date', '').replace('/', '')[:6]
        if not first_month <= month <= last_month:
            continue
        if (url == INDEX_URL or (url == STOCK_URL and symbol == f"{params.get('stockNo')}.TW")
                or (url == TPEX + TPEX_STOCK_PATH and symbol == f"{params.get('code')}.TWO")):
            # The broker checks the exact snapshot before reserving either row.
            # Its expiry and the capture's fetch deadline can differ.
            cached = SourceSnapshotStore.current_snapshot(db, request, now)
            if cached is not None:
                retry_times.append(now)
                continue
            deadline = capture.lease_expires_at if capture.state == "running" else capture.retry_at
            retry_times.append(aware(deadline) if deadline else now)
            # Older captures can predate the persisted gate dependency.
            gates.add(fingerprint(provider_gate_identity(request)))
    if not retry_times:
        return None
    # A cache miss is still subject to a live provider-wide cooldown.
    if gates:
        for gate in db.scalars(select(RadarWorkItem).where(RadarWorkItem.work_key.in_(gates),
                RadarWorkItem.stage == 'provider-gate', RadarWorkItem.state.in_(('running', 'waiting_provider')))):
            deadline = gate.lease_expires_at if gate.state == 'running' else gate.retry_at
            if deadline is not None:
                retry_times.append(aware(deadline))
    return max(now, *retry_times)


def reopen_reviewed_action(db, window, now):
    scope, result = window.scope, window.result or {}
    if not all(scope.get(k) for k in ('symbol', 'signal_date', 'expected_target_date')):
        return
    waits = result.get('source_dependencies') or {}
    policies = (scope.get('review_rules_policy'), result.get('review_rules_policy'))
    history = (*policies, scope.get('review_rules_policy_scheduled'))
    reviewed_v4 = V5_POLICY in history or V4_POLICY in history
    reviewed_v3 = reviewed_v4 or V3_POLICY in history
    reviewed_v2 = reviewed_v3 or PREVIOUS_REVIEW_RULES_POLICY in history
    review_rules = _review_rules_replay_due(db, window, scope, result, reviewed_v2=reviewed_v2,
                                            reviewed_v3=reviewed_v3, reviewed_v4=reviewed_v4)
    mixed_issue = (REVIEW_RULES_POLICY not in policies and not reviewed_v2
                   and window.reason == 'official_corporate_action_in_window'
                   and _mixed_issue_replay_due(db, scope, result))
    price_wait = (window.reason == 'official_corporate_action_in_window' and window.lane == 'signal_close'
                  and bool(waits) and not scope.get('rights_price_wait_replayed'))
    if not mixed_issue and not review_rules and not price_wait:
        return
    symbol = scope['symbol']
    signal, target = map(date.fromisoformat, (scope['signal_date'], scope['expected_target_date']))
    retry_at = _price_retry_at(db, waits, symbol, signal, target, now)
    if (retry_at is not None and window.reason == 'official_corporate_action_in_window'
            and window.lane == 'signal_close' and not _recorded_settleable_action(db, result, symbol, signal, target)):
        retry_at = None
    if not mixed_issue and not review_rules and retry_at is None:
        return

    # Decide the retry time before taking one lock. A busy review stays parked.
    if review_rules:
        unconsumed = and_(
            RadarWorkItem.scope['review_rules_policy'].as_string().is_distinct_from(REVIEW_RULES_POLICY),
            RadarWorkItem.scope['review_rules_policy_scheduled'].as_string().is_distinct_from(REVIEW_RULES_POLICY),
        )
    elif mixed_issue:
        unconsumed = RadarWorkItem.scope['mixed_issue_policy'].as_string().is_distinct_from(MIXED_ISSUE_POLICY)
    else:
        unconsumed = RadarWorkItem.scope['rights_price_wait_replayed'].as_boolean().is_(None)
    locked = db.scalar(select(RadarWorkItem).where(
        RadarWorkItem.id == window.id, RadarWorkItem.state == 'needs_review',
        RadarWorkItem.reason == window.reason,
        RadarWorkItem.attempt_count == window.attempt_count, unconsumed,
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if locked is None:
        return
    updates = {}
    if mixed_issue:
        updates['mixed_issue_policy'] = MIXED_ISSUE_POLICY
    if review_rules:
        updates['review_rules_policy_scheduled'] = REVIEW_RULES_POLICY
    if retry_at is None:
        locked.scope = locked.scope | updates
        locked.state, locked.reason, locked.retry_at = 'pending', None, now
    else:
        updates['rights_price_wait_replayed'] = True
        locked.scope = locked.scope | updates
        locked.state, locked.reason, locked.retry_at = 'waiting_provider', 'validation_price_source_unavailable', retry_at
