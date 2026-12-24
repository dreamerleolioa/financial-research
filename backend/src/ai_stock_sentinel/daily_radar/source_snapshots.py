"""Immutable transport evidence shared across Radar requests.

A captured response is not coverage proof. Every consumer still runs its exact
schema/date/symbol/completeness checks before using prices or declaring no event.
"""
import calendar
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
from importlib.metadata import version
from urllib.parse import urlencode, urlsplit

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ai_stock_sentinel.db.models import RadarSourceSnapshot
from ai_stock_sentinel.daily_radar.constants import SOURCE_SNAPSHOT_TTL
from ai_stock_sentinel.daily_radar.twse_margin_roster import roster_confirmation_boundary

PARSER_VERSION = "radar-source-capture-v1"
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
HISTORICAL_OFFICIAL_REPORT_TTL = timedelta(hours=6)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def snapshots_enabled():
    return os.getenv("DAILY_RADAR_SOURCE_SNAPSHOTS_ENABLED", "false").lower() == "true"


def store_for_session(db):
    if snapshots_enabled() and isinstance(db, Session):
        return SourceSnapshotStore(db.get_bind())
    return None


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class SourceSnapshotStore:
    def __init__(self, bind, *, clock=None, ttl=SOURCE_SNAPSHOT_TTL):
        self.bind, self.clock, self.ttl = bind, clock or (lambda: datetime.now(timezone.utc)), ttl
        self.seen = {}
        self.captured_count = 0
        self.dependencies = {}
        self._cmode_fence = None

    def capture(self, *, provider, url, params, fetch, parser_version=PARSER_VERSION, reuse=True):
        parsed = urlsplit(url)
        from ai_stock_sentinel.daily_radar.disclosed_rights import URL as mops_rights_url
        mops = provider == "mops_rights" and url == mops_rights_url
        if (parsed.scheme != "https" or not mops and parsed.hostname not in {
                "www.twse.com.tw", "www.tpex.org.tw", "query1.finance.yahoo.com"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.port not in (None, 443)):
            raise ValueError("research_source_snapshot_url_invalid")
        if any(any(secret in str(key).lower() for secret in ("token", "authorization", "password", "api_key"))
               for key in params):
            raise ValueError("research_source_snapshot_secret_parameter")
        request = {"provider": provider, "url": url, "params": params, "parser_version": parser_version}
        return self._capture_request(request, fetch=fetch, reuse=reuse)

    @staticmethod
    def _sdk_request(operation, params):
        if operation not in {"research-unadjusted-history", "technical-adjusted-history", "forward-adjusted-history"}:
            raise ValueError("research_source_snapshot_operation_invalid")
        return {"provider": "yfinance", "operation": operation, "params": params,
                **({"open_provenance_version": 1} if operation == "forward-adjusted-history" else {}),
                "sdk_version": version("yfinance"), "parser_version": PARSER_VERSION}

    def lookup_sdk(self, *, operation, params):
        request = self._sdk_request(operation, params)
        if (exact := self._lookup(request)) is not None:
            return exact
        if operation not in {"research-unadjusted-history", "forward-adjusted-history"}:
            return None
        now = _utc(self.clock())
        with Session(self.bind) as db:
            rows = db.scalars(select(RadarSourceSnapshot).where(
                RadarSourceSnapshot.sdk_operation == operation, RadarSourceSnapshot.sdk_symbol == params["symbol"],
                RadarSourceSnapshot.sdk_start_date <= date.fromisoformat(params["start_date"]),
                RadarSourceSnapshot.sdk_end_date >= date.fromisoformat(params["end_date"]),
                RadarSourceSnapshot.captured_at <= now, RadarSourceSnapshot.expires_at > now,
            ).order_by(RadarSourceSnapshot.captured_at.desc(), RadarSourceSnapshot.id.desc()))
            for row in rows:
                recorded = row.request
                args = recorded.get("params") or {}
                if (recorded.get("sdk_version") == request["sdk_version"]
                        and recorded.get("parser_version") == request["parser_version"]
                        and recorded.get("open_provenance_version") == request.get("open_provenance_version")
                        and recorded.get("operation") == operation and args.get("symbol") == params["symbol"]
                        and args.get("auto_adjust") is params["auto_adjust"] and args.get("actions") is params["actions"]
                        and args.get("start_date", "9999") <= params["start_date"]
                        and args.get("end_date", "0000") >= params["end_date"]):
                    result = self._read(row)
                    self.seen[row.request_hash] = deepcopy(result[1])
                    return result
        return None

    def capture_sdk(self, *, operation, params, fetch, reuse=True):
        return self._capture_request(self._sdk_request(operation, params), fetch=fetch, reuse=reuse)

    def capture_operation(self, *, operation, params, fetch):
        if operation not in {'background-chip-context', 'technical-refresh-payload', 'market-index-context', 'avwap-history'}:
            raise ValueError('radar_provider_operation_invalid')
        policy = {key: os.getenv(key, '') for key in ('DAILY_RADAR_TW_OHLCV_PROVIDER_MODE',
            'DAILY_RADAR_BACKGROUND_PROVIDER_MODE', 'DAILY_RADAR_LENDING_PROVIDER_MODE', 'DAILY_RADAR_AVWAP_PROVIDER_MODE')}
        if operation == 'technical-refresh-payload' and params['symbol'].endswith('.TW'):
            policy['technical_price_basis'] = 'post-session-rights-v1'
        if (operation == 'background-chip-context' and params.get('context_type') == 'full_margin'
                and params['symbol'].endswith('.TW')):
            policy['twse_margin_eligibility'] = 'reconciled-twse-margin-v2'
            if _utc(self.clock()) < roster_confirmation_boundary(date.fromisoformat(params['run_date'])):
                policy['twse_margin_report_phase'] = 'intraday'
        request = {'provider': 'radar-provider-chain', 'operation': operation, 'params': params,
            'policy': policy, 'parser_version': PARSER_VERSION,
            'sdk_version': version('yfinance') if operation in {'technical-refresh-payload', 'market-index-context'} else None}
        return self._capture_request(request, fetch=fetch)

    @staticmethod
    def current_snapshot(db, request, now):
        return db.scalar(select(RadarSourceSnapshot).where(
            RadarSourceSnapshot.request_hash == fingerprint(request),
            RadarSourceSnapshot.captured_at <= now, RadarSourceSnapshot.expires_at > now,
        ).order_by(RadarSourceSnapshot.captured_at.desc(), RadarSourceSnapshot.id.desc()).limit(1))

    def _lookup(self, request):
        with Session(self.bind) as db:
            cached = self.current_snapshot(db, request, _utc(self.clock()))
            if cached is not None:
                result = self._read(cached)
                self.seen[cached.request_hash] = deepcopy(result[1])
                return result
        return None

    def lookup_archived_tpex_cmode(self, target_date: date, *, limit: int | None = None, batch_size: int = 25):
        """The undated endpoint rolls daily. Only its embedded date can select historical evidence."""
        from ai_stock_sentinel.calibration.research_prices import TPEX, TPEX_CMODE_PATH

        self._cmode_fence = None
        if limit is not None and limit <= 0:
            return None
        if type(batch_size) is not int or batch_size <= 0:
            raise ValueError("cmode_batch_size_invalid")
        request_hash = fingerprint({"provider": "tpex", "url": TPEX + TPEX_CMODE_PATH,
                                    "params": {}, "parser_version": PARSER_VERSION})
        expected = f"{target_date.year - 1911:03d}{target_date:%m%d}"
        query = select(RadarSourceSnapshot).where(
            RadarSourceSnapshot.request_hash == request_hash,
        ).order_by(RadarSourceSnapshot.captured_at.desc(), RadarSourceSnapshot.id.desc())

        def matches(row):
            return isinstance(row.payload, list) and any(
                isinstance(item, dict) and item.get("Date") == expected for item in row.payload)

        def older_than(cursor):
            return query.where(or_(
                RadarSourceSnapshot.captured_at < cursor.captured_at,
                and_(RadarSourceSnapshot.captured_at == cursor.captured_at, RadarSourceSnapshot.id < cursor.id),
            ))

        def find_older(db, latest):
            if limit is None and db.bind.dialect.name == "postgresql":
                row = db.scalar(older_than(latest).where(
                    RadarSourceSnapshot.payload.contains([{"Date": expected}])).limit(1))
                return row if row is not None and matches(row) else None

            # An explicit limit counts the head and every inspected report, including non-matches.
            cursor, scanned = latest, 1
            while limit is None or scanned < limit:
                size = batch_size if limit is None else min(batch_size, limit - scanned)
                page = db.scalars(older_than(cursor).limit(size).execution_options(yield_per=1))
                count = 0
                for row in page:
                    if matches(row):
                        return row
                    cursor = row
                    count += 1
                if count < size:
                    break
                scanned += count
            return None

        with Session(self.bind) as db:
            latest = db.scalar(query.limit(1))
            if latest is None:
                return None
            if matches(latest):
                result = self._read(latest)
                self.seen[request_hash] = deepcopy(result[1])
                return result
            if limit == 1 or (row := find_older(db, latest)) is None:
                return None
            result = self._read(row)
            receipt = deepcopy(result[1])
            self._cmode_fence = (receipt, self._read(latest)[1])
            self.seen[request_hash] = receipt
            return result

    def prepare_cmode_fence(self):
        """Fence the observed request head, then recheck the specific archived receipt at acceptance."""
        if self._cmode_fence is None:
            return None
        archived, head = self._cmode_fence
        self._cmode_fence = None
        key = head["request_hash"]
        # A live fallback after a non-halt archive already has its own observed head.
        if self.seen.get(key) != archived:
            return None
        self.seen[key] = head
        return archived

    def verify_cmode_archive(self, db, receipt):
        from ai_stock_sentinel.daily_radar.work_queue import LostLease

        row = db.get(RadarSourceSnapshot, receipt["snapshot_id"], populate_existing=True, with_for_update={"read": True})
        if row is None or self._read(row)[1] != receipt:
            raise LostLease("radar_source_revision_changed")
        self.seen[receipt["request_hash"]] = receipt

    def _capture_request(self, request, *, fetch, reuse=True):
        if reuse and (cached := self._lookup(request)) is not None:
            return cached
        from ai_stock_sentinel.daily_radar.work_queue import durable_enabled
        if durable_enabled() and request.get("operation") != "technical-adjusted-history":
            from ai_stock_sentinel.daily_radar.source_work import capture_source
            return capture_source(self, request=request, fetch=fetch, reuse=reuse)
        # No archive transaction remains open while calling the provider.
        payload = fetch()
        return self.record(request, payload)

    @staticmethod
    def encode_payload(payload):
        if not isinstance(payload, (dict, list)):
            raise ValueError("research_source_snapshot_payload_invalid")
        encoded = canonical_json(payload).encode()
        if len(encoded) > MAX_PAYLOAD_BYTES:
            raise ValueError("research_source_snapshot_too_large")
        return encoded

    def effective_ttl(self, request, captured_at):
        from ai_stock_sentinel.calibration.research_prices import INDEX_URL, STOCK_URL, TAIPEI, TPEX, TPEX_STOCK_PATH

        if (self.ttl != SOURCE_SNAPSHOT_TTL or request.get("provider") not in {"twse", "tpex"}
                or request.get("url") not in {STOCK_URL, INDEX_URL, TPEX + TPEX_STOCK_PATH}):
            return self.ttl
        value = request.get("params", {}).get("date")
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}|[0-9]{4}/[0-9]{2}/[0-9]{2}", value):
            return self.ttl
        try:
            end = date.fromisoformat(value.replace("/", ""))
        except ValueError:
            return self.ttl
        end = end.replace(day=calendar.monthrange(end.year, end.month)[1])
        cutoff = captured_at.astimezone(TAIPEI).date() - timedelta(days=5)
        return HISTORICAL_OFFICIAL_REPORT_TTL if end <= cutoff else self.ttl

    def record(self, request, payload, *, db=None):
        encoded = self.encode_payload(payload)
        captured_at = _utc(self.clock())
        # Use the receipt's precision so the stored expiry and source lease agree.
        captured_at = captured_at.replace(microsecond=captured_at.microsecond // 1000 * 1000)
        def write(db):
            projection = {}
            if request.get("operation") in {"research-unadjusted-history", "forward-adjusted-history"}:
                params = request["params"]
                projection = {"sdk_operation": request["operation"], "sdk_symbol": params["symbol"],
                    "sdk_start_date": date.fromisoformat(params["start_date"]),
                    "sdk_end_date": date.fromisoformat(params["end_date"])}
            row = RadarSourceSnapshot(request_hash=fingerprint(request), request=request,
                payload=deepcopy(payload), payload_hash=sha256(encoded).hexdigest(),
                captured_at=captured_at, expires_at=captured_at + self.effective_ttl(request, captured_at), **projection)
            db.add(row)
            db.flush()
            return self._read(row)
        if db is None:
            with Session(self.bind, expire_on_commit=False) as owner, owner.begin():
                result = write(owner)
            self.remember(result)
        else:
            result = write(db)
        return result

    def remember(self, result):
        self.captured_count += 1
        self.seen[result[1]["request_hash"]] = deepcopy(result[1])

    @staticmethod
    def _read(row):
        if fingerprint(row.payload) != row.payload_hash or fingerprint(row.request) != row.request_hash:
            raise ValueError("research_source_snapshot_integrity_invalid")
        request = row.request
        source = {"snapshot_id": row.id, "snapshot_sha256": row.payload_hash,
            "request_hash": row.request_hash,
            "captured_at": _utc(row.captured_at).isoformat(timespec="milliseconds"),
            "expires_at": _utc(row.expires_at).isoformat(timespec="milliseconds"),
            "parser_version": request["parser_version"], "capture_state": "captured"}
        if "url" in request:
            # JSONB reorders object keys. Keep the canonical response-first URL
            # required by existing official-calendar proof validation.
            items = sorted(request["params"].items(), key=lambda item: (item[0] != "response", item[0]))
            source["source_url"] = request["url"] + "?" + urlencode(items)
        else:
            source.update(provider=request["provider"], source_operation=request["operation"],
                          sdk_version=request.get("sdk_version"))
        return deepcopy(row.payload), source
