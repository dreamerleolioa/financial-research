"""Durable comparison checkpoints. Only a complete consistent inventory can be sealed."""
from collections import Counter
from time import monotonic

from fastapi import HTTPException
from sqlalchemy import case, select, tuple_, update
from sqlalchemy.exc import DBAPIError

from ai_stock_sentinel.db.models import RadarGapReport as Report, RadarGapReportPage as Page
from ai_stock_sentinel.radar_gap_contract import baseline_digest, COMPARISON_VERSION
from .gap_report_sources import load_page_inputs, source_pages
from .jobs import has_pending_validation_calendar, has_runnable_validation_work
from .readiness import _empty_inventory, _count_inventory, _finish_inventory, inventory_items
from .forward_validation import FORWARD_VALIDATION_VERSION
from .research_validation import RESEARCH_VALIDATION_VERSION
from .observation_validation import OBSERVATION_DIAGNOSTIC_VERSION
from .constants import DAILY_RADAR_VALIDATION_WINDOWS
from .source_snapshots import fingerprint
from .trading_calendar import load_calendar
from .work_queue import database_now, insert

PAGE_SIZE = 200
MAX_BATCH_PAGES = 50
BATCH_SECONDS = 8.0
# Increment for changes to readiness or aggregation semantics without a domain version.
REPORT_POLICY_VERSION = 2


def _policy():
    return [REPORT_POLICY_VERSION, COMPARISON_VERSION, FORWARD_VALIDATION_VERSION,
            RESEARCH_VALIDATION_VERSION, OBSERVATION_DIAGNOSTIC_VERSION, list(DAILY_RADAR_VALIDATION_WINDOWS)]


def report_transaction(db, fn, *, repeatable=True):
    for attempt in range(2):
        try:
            if db.get_bind().dialect.name == 'postgresql':
                conn = db.connection(execution_options={'isolation_level': 'REPEATABLE READ'}) if repeatable else db.connection()
                conn.exec_driver_sql("SET LOCAL lock_timeout = '1500ms'")
                conn.exec_driver_sql("SET LOCAL statement_timeout = '65s'")
                if conn.dialect.server_version_info >= (17,):
                    conn.exec_driver_sql("SET LOCAL transaction_timeout = '75s'")
            else:
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            result = fn()
            db.commit()
            return result
        except DBAPIError as exc:
            db.rollback()
            code = getattr(exc.orig, 'pgcode', None)
            if code in ('55P03', '57014', '25P04') or exc.connection_invalidated:
                raise HTTPException(503, detail='gap_report_temporarily_unavailable') from exc
            if code != '40001' or attempt:
                raise
        except Exception:
            db.rollback()
            raise


def receipt(report):
    data = {'id': report.id, 'run_date': str(report.run_date), 'step': report.step,
            'state': {'new':'pending', 'reported':'complete', 'delivery':'complete', 'delivered':'complete'}.get(report.state, report.state), 'baseline_applicable': report.applicable,
            'baseline_digest': baseline_digest(report.baseline['as_of_date'], report.baseline['hashes'])}
    if report.state in ('delivery', 'delivered'):
        data['delivery_snapshot'] = True
    if report.last_change:
        data['last_change'] = report.last_change
    if report.result is not None:
        data['report'] = report.result
    return data


def _changed(report, signal, reasons):
    previous = report.last_change or {}
    report.last_change = {'signal_date': str(signal), 'sources': sorted(reasons),
                          'invalidations': previous.get('invalidations', 0) + 1}


def _report_calendar(db, day, *, start_date=None):
    proof = load_calendar(db, start_date=start_date or day, as_of_date=day)
    return proof, fingerprint(proof.payload() if proof else None)


def _sync(db, report, size):
    expected, _ = source_pages(db, report.run_date, size)
    _, calendar_revision = _report_calendar(db, report.run_date)
    changed = report.calendar_revision != calendar_revision
    report.calendar_revision = calendar_revision
    for page in db.scalars(select(Page).where(Page.report_id == report.id)):
        match = expected.pop((page.signal_date, page.page_number), None)
        if not match:
            _changed(report, page.signal_date, ['membership'])
            db.delete(page)
        elif match[1] != page.revision:
            _changed(report, page.signal_date, [k for k in match[1] if match[1][k] != page.revision.get(k)])
            page.candidate_ids, page.revision = match
            page.summary = None
        else:
            continue
        changed = True
    for (signal, ordinal), (ids, digest) in expected.items():
        db.add(Page(report_id=report.id, signal_date=signal, page_number=ordinal,
                    candidate_ids=ids, revision=digest))
    db.flush()
    return changed or bool(expected)


def _delivery_id(key, step):
    return fingerprint(['gap-report-delivery', key, step])


def _preserve_delivery(db, report, last_change):
    """Keep one immutable receipt before replacing an unacknowledged result."""
    key = _delivery_id(report.id, report.step)
    db.execute(insert(db, Report).values(id=key, run_date=report.run_date, baseline=report.baseline,
        applicable=report.applicable, state='delivery', step=report.step, result=report.result,
        last_change=last_change, updated_at=report.updated_at).on_conflict_do_nothing(index_elements=['id']))
    return db.get(Report, key)


def _refresh_registration(db, report, size):
    if report.state in ('complete', 'new', 'reported'):
        sealed_change = report.last_change
        changed = _sync(db, report, size)
        if changed or report.state == 'new':
            if report.state == 'complete':
                _preserve_delivery(db, report, sealed_change)
            if report.state in ('complete', 'reported'):
                report.step += 1
            report.state, report.result = 'pending', None
            report.updated_at = database_now(db)


def _insert_intent(db, day, content, applicable):
    key = fingerprint(['gap-comparison-pages-v1', COMPARISON_VERSION, 'TW', str(day), 365, applicable, content])
    db.execute(insert(db, Report).values(id=key, run_date=day, baseline=content, applicable=applicable,
        state='new', step=0, updated_at=database_now(db)).on_conflict_do_nothing(index_elements=['id']))
    report = db.get(Report, key)
    return report


def register_intent(db, day, baseline, applicable):
    """Write the small report header in the dated job's transaction."""
    hashes = sorted(set(baseline.hashes))
    if baseline.as_of_date > day or len(hashes) != len(baseline.hashes):
        raise HTTPException(422, detail='invalid_validation_gap_baseline')
    content = {'as_of_date': str(baseline.as_of_date), 'hashes': hashes, 'policy': _policy()}
    report = _insert_intent(db, day, content, applicable)
    if report.state == 'superseded':
        raise HTTPException(409, detail='gap_report_policy_changed')
    return report


def register(db, day, baseline, *, applicable=True):
    def start():
        header = register_intent(db, day, baseline, applicable)
        report = db.scalar(select(Report).where(Report.id == header.id).with_for_update())
        _refresh_registration(db, report, PAGE_SIZE)
        return receipt(report)
    return report_transaction(db, start)


def _due(limit):
    return select(Report).where(Report.state.in_(('new', 'pending', 'complete', 'delivery'))).order_by(
        Report.updated_at, Report.id).limit(limit)


def pending(db, limit=10):
    return [receipt(r) for r in db.scalars(_due(limit))]


def _has_new_calendar(db, report):
    proof, revision = _report_calendar(db, report.run_date)
    if proof is None:
        return False
    if revision != report.calendar_revision:
        return True
    # All sealed pages share the calendar chosen by source_pages for the earliest
    # signal. A wider proof can change that choice without changing the day's proof.
    first = db.execute(select(Page.signal_date, Page.revision).where(Page.report_id == report.id)
                       .order_by(Page.signal_date, Page.page_number).limit(1)).first()
    if first is None or first.signal_date == report.run_date:
        return False
    proof, revision = _report_calendar(db, report.run_date, start_date=first.signal_date)
    return proof is not None and revision != first.revision.get('calendar')


def _resume_candidates(db, limit):
    # Finish the ordered scan before policy changes or new snapshots can move its cursor.
    selected, recovering = [], []
    cursor = None
    while len(selected) < limit:
        remaining = limit - len(selected)
        query = _due(remaining)
        if cursor is not None:
            query = query.where(tuple_(Report.updated_at, Report.id) > cursor)
        batch = db.scalars(query.with_for_update(skip_locked=True)).all()
        for report in batch:
            if report.state == 'complete' and any(
                lane.get('calendar_ready') is not True
                for lane in ((report.result or {}).get('validation') or {}).values()
            ):
                if _has_new_calendar(db, report):
                    recovering.append(report)
                elif has_pending_validation_calendar(db, report.run_date):
                    continue
            selected.append(report)
        if len(batch) < remaining:
            break
        cursor = batch[-1].updated_at, batch[-1].id
    return selected, recovering


def resume_reports(db, limit=10):
    def resume():
        refs = {}
        selected, recovering = _resume_candidates(db, limit)
        for report in selected:
            policy = report.baseline['policy']
            if report.state != 'delivery' and policy != _policy():
                generation = policy[0] if type(policy[0]) is int else 0
                if generation >= REPORT_POLICY_VERSION:
                    # This release cannot evaluate its peer's policy. Keep it available.
                    report.updated_at = database_now(db)
                    continue
                if report.state == 'complete':
                    snapshot = _preserve_delivery(db, report, report.last_change)
                    refs[snapshot.id] = receipt(snapshot)
                report.state = 'superseded'
                report = _insert_intent(db, report.run_date, {**report.baseline, 'policy': _policy()}, report.applicable)
            if report.state in ('new', 'pending', 'complete', 'delivery'):
                refs[report.id] = receipt(report)
        # The driver lists reports once. Include the immutable copy in this run when
        # space permits. _refresh_registration preserves the same key on advance.
        for report in recovering:
            if len(refs) >= limit:
                break
            if report.id in refs:
                snapshot = _preserve_delivery(db, report, report.last_change)
                if snapshot.state == 'delivery':
                    refs[snapshot.id] = receipt(snapshot)
        return list(refs.values())
    return report_transaction(db, resume)


def _merge(aggregate, part):
    for basis, lane in part.items():
        target = aggregate[basis]
        for name in ('counts', 'reasons'):
            target[name].update(lane[name])
        for category in ('known', 'new'):
            target['comparison'][category] += lane['comparison'][category]
        target['gaps'].extend(lane['gaps'][:5 - len(target['gaps'])])
        flow, current = target['flow'], lane['flow']
        for field in ('matured_on_run_date', 'settled_from_that_date'):
            flow[field] += current[field]
        flow['pending_by_action'] = Counter(flow['pending_by_action']) + Counter(current['pending_by_action'])
        dates = list(filter(None, (flow['oldest_unresolved_target'], current['oldest_unresolved_target'])))
        flow['oldest_unresolved_target'] = min(dates, default=None)


def _fill_pages(db, report, pages, size, hashes, max_pages, deadline):
    """Return whether this snapshot is ready for the final source check."""
    day = report.run_date
    # Look ahead one row to detect the last batch without relying on autoflush.
    # Single-page callers still seal on a separate request.
    limit = max_pages + 1 if max_pages > 1 else 1
    pending = db.scalars(pages.where(Page.summary.is_(None)).limit(limit)).all()
    batch = pending[:max_pages]
    inputs = None
    for page in batch:
        if deadline is not None and monotonic() >= deadline:
            return False
        # Preloading belongs to the first page. A slow load must not starve every retry.
        if inputs is None:
            inputs = load_page_inputs(db, day, batch)
        subset, _ = source_pages(db, day, size, ids=page.candidate_ids, inputs=inputs)
        current = subset.get((page.signal_date, 0))
        if current is None or current[0] != page.candidate_ids:
            _sync(db, report, size)
            return False
        summary = _empty_inventory(day, None, hashes)
        items = inventory_items(db, as_of_date=day, candidate_ids=page.candidate_ids,
                                calendar=inputs.calendar, origins=inputs.origins, selected_counts=inputs.counts,
                                include_gap_revision=True)
        _count_inventory(summary, items, day, 5, hashes, None)
        if current[1] != page.revision:
            _changed(report, page.signal_date, [k for k in current[1] if current[1][k] != page.revision.get(k)])
        page.summary, page.revision = summary, current[1]
    return len(pending) < limit and (deadline is None or monotonic() < deadline)


def _advance(db, key, expected_step, size, max_pages=1, max_seconds=None, defer_if_runnable=False):
    if max_pages > 1 and max_seconds is None:
        max_seconds = BATCH_SECONDS
    deadline = None if max_seconds is None else monotonic() + max_seconds
    report = db.scalar(select(Report).where(Report.id == key).with_for_update())
    if report is None:
        raise HTTPException(404, detail='gap_report_not_found')
    if report.state in ('delivery', 'delivered'):
        return receipt(report)
    if report.state == 'superseded' or report.baseline['policy'] != _policy():
        raise HTTPException(409, detail='gap_report_policy_changed')
    if (defer_if_runnable and report.state in ('new', 'pending') and report.step == expected_step
            and (has_runnable_validation_work(db, report.run_date, database_now(db))
                 or has_pending_validation_calendar(db, report.run_date))):
        return receipt(report) | {'deferred': True}
    if report.state == 'new':
        _refresh_registration(db, report, size)
    if report.state in ('complete', 'reported'):
        _refresh_registration(db, report, size)
        return receipt(report)
    if report.step != expected_step:
        return receipt(report)
    day = report.run_date
    pages = select(Page).where(Page.report_id == key).order_by(Page.signal_date, Page.page_number)
    hashes = set(report.baseline['hashes'])
    if _fill_pages(db, report, pages, size, hashes, max_pages, deadline) and not _sync(db, report, size):
        summary = _empty_inventory(day, None, hashes)
        for part in db.scalars(pages.with_only_columns(Page.summary)):
            _merge(summary, part)
        _finish_inventory(summary, load_calendar(db, start_date=day, as_of_date=day), day)
        report.result = comparison_report(day, report.baseline['as_of_date'], hashes, summary)
        report.state = 'complete'
    report.step += 1
    report.updated_at = database_now(db)
    return receipt(report)


def advance(db, key, *, expected_step, page_size=None, max_pages=1, max_seconds=None, defer_if_runnable=False):
    if not 1 <= max_pages <= MAX_BATCH_PAGES:
        raise ValueError('invalid_gap_report_page_limit')
    # Commit admission independently of page computation. A timed-out transaction
    # must rotate behind dates the runner never attempted.
    def mark_attempt():
        db.execute(update(Report).where(Report.id == key, Report.state.not_in(('delivered', 'reported')))
                   .values(updated_at=database_now(db)))
    report_transaction(db, mark_attempt, repeatable=False)
    return report_transaction(db, lambda: _advance(db, key, expected_step, page_size or PAGE_SIZE,
                                                     max_pages, max_seconds, defer_if_runnable))


def acknowledge(db, key, step):
    def confirm():
        updated = db.execute(update(Report).where(Report.id.in_((key, _delivery_id(key, step))),
            Report.step == step, Report.state.in_(('complete', 'delivery')))
                             .values(state=case((Report.state == 'delivery', 'delivered'), else_='reported')))
        return {'acknowledged': updated.rowcount > 0}
    return report_transaction(db, confirm)


def comparison_report(run_date, as_of_date, hashes, validation):
    for lane in validation.values():
        reasons = lane['reasons']
        if len(reasons) > 32:
            top = sorted(reasons, key=lambda reason: (-reasons[reason], reason))[:32]
            lane['reasons'] = {reason: reasons[reason] for reason in top}
            lane['other_reason_count'] = lane['unresolved_count'] - sum(lane['reasons'].values())
    return {'version': COMPARISON_VERSION, 'market': 'TW', 'scope': 'validation',
            'requested_run_date': str(run_date), 'effective_run_date': str(run_date),
            'baseline_digest': baseline_digest(as_of_date, hashes), 'validation': validation}
