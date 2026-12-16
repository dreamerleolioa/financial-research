"""Market-wide monthly reports. Writers own the transaction, readers never rerun calibration."""
from __future__ import annotations

import re
from calendar import monthrange
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ai_stock_sentinel.db.models import SharedBackgroundContext

TRACK_DAILY_RADAR = "daily_radar_rule_review"
TRACK_GENERAL_ANALYSIS = "general_analysis_calibration"
CONTEXT_DAILY_RADAR = "monthly_rule_review"
CONTEXT_GENERAL_ANALYSIS = "monthly_analysis_calibration"
MONTHLY_STORE_VERSION = "monthly-calibration-store-v1"
_CONTEXTS = {
    TRACK_DAILY_RADAR: CONTEXT_DAILY_RADAR,
    TRACK_GENERAL_ANALYSIS: CONTEXT_GENERAL_ANALYSIS,
}


def market_symbol(market: str) -> str:
    market = market.strip().upper()
    symbol = f"__MARKET_{market}__"
    if len(symbol) <= 20:
        return symbol
    # Market codes may themselves be 20 characters. Keep the full code in the replay key.
    return f"__{sha256(market.encode()).hexdigest()[:16]}__"


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _ratio(value: Any) -> float | None:
    return value if type(value) in (int, float) and 0 <= value <= 1 else None


def _consensus(rows: list, key: str) -> str | None:
    # Do not promote an individual rule or parameter's decision to the entire report.
    values = {_text(_mapping(row).get(key)) for row in rows}
    return values.pop() if len(values) == 1 else None


def extract_monthly_summary(track: str, report_json: dict[str, Any]) -> dict[str, Any]:
    report = _mapping(report_json)
    cohort = _mapping(report.get("cohort"))
    selected = [m for m in _items(cohort.get("selected_months")) if _text(m)]
    training = [m for m in _items(cohort.get("training_months")) if _text(m)]
    holdout = _text(cohort.get("holdout_month"))
    candidates = _items(report.get("candidate_configs"))
    eligible = report.get("auto_change_eligible")
    reasons = {
        reason for candidate in candidates
        if _mapping(candidate).get("auto_change_eligible") is False
        and (reason := _text(candidate.get("eligibility_reason"))) and reason != "eligible"
    }
    if track == TRACK_DAILY_RADAR:
        coverage = _mapping(report.get("replay_coverage"))
        replay = coverage.get("coverage")
        action = _consensus(_items(report.get("rule_recommendations")), "automated_recommendation")
    elif track == TRACK_GENERAL_ANALYSIS:
        coverage = _mapping(report.get("coverage"))
        replay = coverage.get("replay_coverage")
        action = None
    else:
        raise ValueError("Unknown monthly calibration track")

    # Both builders count distinct samples across windows and gate every selected month.
    samples = coverage.get("selected_samples")
    by_month = {
        month: _ratio(row.get("validated_coverage"))
        for row in _items(report.get("completeness_watermarks"))
        if (month := _text(_mapping(row).get("month")))
    }
    validated = [by_month.get(month) for month in selected]
    return {
        "report_version": _text(_mapping(report.get("metadata")).get("report_version")),
        "automation_eligible": eligible if isinstance(eligible, bool) else None,
        "recommended_action": action,
        "decision_status": _consensus(candidates, "eligibility_reason"),
        "evaluated_months": selected,
        "training_months": training,
        "holdout_months": [holdout] if holdout else [],
        "sample_count": samples if type(samples) is int and samples >= 0 else None,
        "validated_coverage": min(validated) if validated and None not in validated else None,
        "replay_coverage": _ratio(replay),
        "blocking_reasons": sorted(reasons),
    }


def save_monthly_calibration_report(
    db: Session, *, track: str, market: str, year: int, month: int,
    report_json: dict[str, Any], report_markdown: str, generated_at: datetime | None = None,
) -> None:
    market = market.strip().upper()
    report_month = f"{year:04d}-{month:02d}"
    generated_at = generated_at or datetime.now(UTC)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)
    summary = extract_monthly_summary(track, report_json)
    context_type = _CONTEXTS[track]
    payload = {
        "version": MONTHLY_STORE_VERSION,
        "track": track,
        "market": market,
        "report_month": report_month,
        "generated_at": generated_at.astimezone(UTC).isoformat(),
        "report_version": summary["report_version"],
        "summary": summary,
        "report_json": report_json,
        "report_markdown": report_markdown,
    }
    fields = {
        "as_of_date": date(year, month, monthrange(year, month)[1]),
        "applicable_consumers": ["daily_radar", "calibration"],
        "freshness": "fresh",
        "missing_reason": None,
        "source": {"track": track, "report_version": summary["report_version"]},
        "payload": payload,
        "updated_at": datetime.now(UTC),
    }
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(SharedBackgroundContext).values(
        symbol=market_symbol(market), context_type=context_type,
        replay_key=f"{context_type}:{market}:{report_month}", **fields,
    )
    db.execute(statement.on_conflict_do_update(
        index_elements=["symbol", "context_type", "replay_key"],
        set_={key: statement.excluded[key] for key in fields},
    ))


def read_monthly_calibration_reports(
    db: Session, *, market: str = "TW", month: str | None = None, limit: int = 12,
) -> dict[str, Any]:
    if month is not None and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Expected report month in YYYY-MM format")
    if not 1 <= limit <= 24:
        raise ValueError("Expected limit between 1 and 24")
    market = market.strip().upper()
    context = SharedBackgroundContext
    filters = (context.symbol == market_symbol(market), context.context_type.in_(_CONTEXTS.values()))
    # Fetch only month-end dates for the selector, never the full history of large reports.
    with db.no_autoflush:
        dates = db.scalars(select(context.as_of_date).where(
            *filters, context.as_of_date.is_not(None),
        ).distinct().order_by(context.as_of_date.desc()).limit(limit))
        available = [day.isoformat()[:7] for day in dates]
        selected = (month or available[0]) if available else None
        result = {"available_months": available, "selected_month": selected,
                  TRACK_DAILY_RADAR: None, TRACK_GENERAL_ANALYSIS: None}
        if selected:
            keys = {f"{kind}:{market}:{selected}": track for track, kind in _CONTEXTS.items()}
            for key, payload in db.execute(select(context.replay_key, context.payload).where(
                *filters, context.replay_key.in_(keys),
            )):
                result[keys[key]] = {k: v for k, v in payload.items() if k != "version"}
        return result
