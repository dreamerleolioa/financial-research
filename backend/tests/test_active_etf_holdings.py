from __future__ import annotations

import gzip
import hashlib
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from ai_stock_sentinel import api
from ai_stock_sentinel.active_etf_holdings.provider import (
    ActiveEtfFundDescriptor,
    ActiveEtfFundSnapshot,
    ActiveEtfHoldingRow,
    ActiveEtfProviderError,
    MoneyDjActiveEtfProvider,
    parse_moneydj_holdings_html,
    parse_twse_active_equity_funds,
)
from ai_stock_sentinel.active_etf_holdings.router import (
    get_active_etf_holdings_provider,
)
from ai_stock_sentinel.active_etf_holdings.service import (
    get_active_etf_daily_response,
    refresh_active_etf_holdings,
)
from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.daily_radar.auth import require_daily_radar_internal_auth
from ai_stock_sentinel.db.models import (
    ActiveEtfFund,
    ActiveEtfHolding,
    ActiveEtfHoldingSnapshot,
    ActiveEtfSourceHolding,
    ActiveEtfSourceObservation,
    User,
)
from ai_stock_sentinel.db.session import Base, get_db
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "active_etf_holdings"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def etf_db_session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            ActiveEtfFund.__table__,
            ActiveEtfHoldingSnapshot.__table__,
            ActiveEtfHolding.__table__,
            ActiveEtfSourceObservation.__table__,
            ActiveEtfSourceHolding.__table__,
        ],
    )
    with Session(engine) as session:
        yield session


def _fund(code: str = "00985A", name: str = "主動野村台灣50") -> ActiveEtfFundDescriptor:
    return ActiveEtfFundDescriptor(
        fund_code=code,
        name=name,
        category="domestic",
        source_url=(
            "https://www.moneydj.com/ETF/X/Basic/Basic0007B.xdjhtm"
            f"?etfid={code}.TW&page=1"
        ),
    )


def _snapshot(
    data_date: date,
    rows: list[tuple[str, str, int, str]],
    *,
    fund: ActiveEtfFundDescriptor | None = None,
) -> ActiveEtfFundSnapshot:
    descriptor = fund or _fund()
    normalized = "|".join(f"{symbol}:{shares}:{weight}" for symbol, _, shares, weight in rows)
    return ActiveEtfFundSnapshot(
        fund=descriptor,
        data_date=data_date,
        fetched_at=datetime(data_date.year, data_date.month, data_date.day, 6, tzinfo=timezone.utc),
        holdings=tuple(
            ActiveEtfHoldingRow(
                symbol=symbol,
                name=name,
                shares=shares,
                weight_pct=Decimal(weight),
                position_order=index,
            )
            for index, (symbol, name, shares, weight) in enumerate(rows)
        ),
        skipped_instrument_count=0,
        payload_hash=(normalized + "-raw").ljust(64, "0")[:64],
        normalized_hash=normalized.ljust(64, "0")[:64],
        raw_payload=normalized.encode(),
        source_url=descriptor.source_url,
    )


class FakeProvider:
    source_provider = "moneydj"

    def __init__(
        self,
        snapshots: dict[str, ActiveEtfFundSnapshot],
        *,
        funds: list[ActiveEtfFundDescriptor] | None = None,
    ) -> None:
        self.snapshots = snapshots
        self.funds = funds or [snapshot.fund for snapshot in snapshots.values()]

    def fetch_registry(self) -> list[ActiveEtfFundDescriptor]:
        return self.funds

    def fetch_snapshot(
        self,
        fund: ActiveEtfFundDescriptor,
        *,
        expected_data_date: date | None = None,
    ) -> ActiveEtfFundSnapshot:
        value = self.snapshots[fund.fund_code]
        if isinstance(value, Exception):
            raise value
        return value


class FakeResponse:
    def __init__(
        self,
        *,
        payload=None,
        text: str = "",
        content: bytes | None = None,
        status_code: int = 200,
    ) -> None:
        self._payload = payload
        self.text = text
        self.content = content if content is not None else (text.encode() if text else b"")
        self.status_code = status_code

    def json(self):
        return self._payload


def test_parse_twse_registry_keeps_only_active_equity_funds() -> None:
    funds = parse_twse_active_equity_funds(
        {
            "status": "ok",
            "fields": ["證券代號", "證券簡稱", "管理方式", "ETF分類"],
            "data": [
                ["00985A", "主動野村台灣50", "主動式交易所交易基金", "domestic"],
                ["00984D", "主動聯博全球非投", "主動式交易所交易基金", "bfIncome"],
            ],
        }
    )

    assert [fund.fund_code for fund in funds] == ["00985A"]
    assert funds[0].category == "domestic"
    assert "etfid=00985A.TW" in funds[0].source_url


def test_parse_moneydj_snapshot_reads_equities_and_skips_futures() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()

    snapshot = parse_moneydj_holdings_html(
        html,
        fund=_fund(),
        fetched_at=datetime(2026, 8, 31, 5, tzinfo=timezone.utc),
    )

    assert snapshot.data_date == date(2026, 8, 28)
    assert snapshot.skipped_instrument_count == 1
    assert [(row.symbol, row.shares, row.weight_pct) for row in snapshot.holdings] == [
        ("2330.TW", 588000, Decimal("13.51")),
        ("2454.TW", 26000, Decimal("4.82")),
    ]
    assert len(snapshot.payload_hash) == 64
    assert len(snapshot.normalized_hash) == 64
    assert snapshot.normalized_hash == "a842f891b2a1e75b3dde9b72fdf4c5170020c893ed1f8c7c28135210d076a183"


def _parse_00404a(odd_lot_row: str) -> ActiveEtfFundSnapshot:
    html = f"""
    <h1>主動聯博動能50(00404A.TW)-全部持股</h1>
    <div>資料日期：2026/12/10</div>
    <table>
      <tr><th>持股名稱</th><th>投資比例(%)</th><th>持有股數 / 口數</th></tr>
      <tr><td><a href="?etfid=2330.TW">台積電(2330.TW)</a></td><td>13.51</td><td>588,000</td></tr>
      <tr><td><a href="?etfid=TOPIX.TF">TOPIX INDEX</a></td><td>0.02</td><td>2</td></tr>
      {odd_lot_row}
      <tr><td><a href="?etfid=2454.TW">聯發科(2454.TW)</a></td><td>4.82</td><td>26,000</td></tr>
    </table>
    """
    return parse_moneydj_holdings_html(
        html, fund=_fund("00404A", "主動聯博動能50"),
        fetched_at=datetime(2026, 12, 10, 8, tzinfo=timezone.utc),
    )


def test_moneydj_unweighted_equity_is_recorded_and_revisions_update_snapshot(
    etf_db_session: Session,
) -> None:
    row = '<tr><td><a href="?etfid=2890.TW">永豐金(2890.TW)</a></td><td>N/A</td><td>306</td></tr>'
    snapshot = _parse_00404a(row)
    expected = {"symbol": "2890.TW", "name": "永豐金", "shares": 306, "reason": "weight_not_available"}
    assert [asdict(equity) for equity in snapshot.unweighted_equities] == [expected]
    assert [(h.symbol, h.position_order) for h in snapshot.holdings] == [("2330.TW", 0), ("2454.TW", 1)]
    assert snapshot.skipped_instrument_count == 2
    provider = FakeProvider({"00404A": snapshot})
    assert refresh_active_etf_holdings(etf_db_session, provider=provider).snapshots_created == 1
    stored = etf_db_session.scalars(select(ActiveEtfHoldingSnapshot)).one()
    assert (stored.holding_count, stored.skipped_instrument_count) == (2, 2)
    assert stored.source_metadata["unweighted_equities"] == [expected]
    assert set(etf_db_session.scalars(select(ActiveEtfHolding.symbol))) == {"2330.TW", "2454.TW"}
    assert refresh_active_etf_holdings(etf_db_session, provider=provider).snapshots_reused == 1

    assert _parse_00404a(row.replace("N/A", " n/a ")).normalized_hash == snapshot.normalized_hash
    revised = _parse_00404a(row.replace("306", "307"))
    assert revised.normalized_hash != snapshot.normalized_hash
    provider.snapshots["00404A"] = revised
    assert refresh_active_etf_holdings(etf_db_session, provider=provider).snapshots_updated == 1
    assert stored.source_metadata["unweighted_equities"] == [{**expected, "shares": 307}]

    provider.snapshots["00404A"] = _parse_00404a("")
    assert refresh_active_etf_holdings(etf_db_session, provider=provider).snapshots_updated == 1
    assert "unweighted_equities" not in stored.source_metadata
    assert (stored.holding_count, stored.skipped_instrument_count) == (2, 1)


@pytest.mark.parametrize("weight", ["abc", "-1", "101", "", "--", "N/A%"])
def test_moneydj_rejects_invalid_equity_weights(weight: str) -> None:
    row = f'<tr><td><a href="?etfid=2890.TW">永豐金(2890.TW)</a></td><td>{weight}</td><td>306</td></tr>'
    with pytest.raises(ActiveEtfProviderError, match="^active_etf_holding_weight_invalid$"):
        _parse_00404a(row)


@pytest.mark.parametrize(
    ("symbol", "name", "shares", "error"),
    [
        ("2330.TW", "台積電", "306", "active_etf_duplicate_holding"),
        ("2454.TW", "聯發科", "306", "active_etf_duplicate_holding"),
        ("2890.TW", "", "306", "active_etf_holding_name_invalid"),
        ("2890.TW", "永豐金", "-1", "active_etf_holding_shares_invalid"),
    ],
)
def test_moneydj_validates_unweighted_equities(symbol: str, name: str, shares: str, error: str) -> None:
    row = f'<tr><td><a href="?etfid={symbol}">{name}({symbol})</a></td><td>N/A</td><td>{shares}</td></tr>'
    with pytest.raises(ActiveEtfProviderError, match=f"^{error}$"):
        _parse_00404a(row)


def test_parse_moneydj_snapshot_accepts_combined_shares_contracts_header() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text().replace(
        "<th>持有股數</th>",
        "<th>持有股數 / 口數</th>",
        1,
    )

    snapshot = parse_moneydj_holdings_html(html, fund=_fund())

    assert [(row.symbol, row.shares) for row in snapshot.holdings] == [
        ("2330.TW", 588000),
        ("2454.TW", 26000),
    ]
    assert snapshot.skipped_instrument_count == 1


def test_parse_moneydj_snapshot_reports_explicitly_unpublished_holdings() -> None:
    html = """
    <h1>(00409A.TW)-全部持股</h1>
    <div class="sdate3"></div>
    <table>
      <tr><th>持股名稱</th><th>投資比例(%)</th><th>持有股數</th></tr>
      <tr class="emptyrow"><td colspan="3">查無資料</td></tr>
    </table>
    """

    with pytest.raises(
        ActiveEtfProviderError,
        match="active_etf_holdings_not_published",
    ):
        parse_moneydj_holdings_html(
            html,
            fund=_fund("00409A", "主動復華全球50"),
        )


@pytest.mark.parametrize(
    ("rows", "error_code"),
    [
        (
            "<tr><td>ASML HOLDING NV</td><td>2.85</td><td>236</td></tr>"
            "<tr><td>SAP SE</td><td>1.76</td><td>310</td></tr>",
            "active_etf_holdings_no_supported_equities",
        ),
        (
            '<tr><td><a href="?etfid=TOPIX.TF">TOPIX INDEX</a></td>'
            "<td>-0.02</td><td>-2</td></tr>",
            "active_etf_holdings_no_supported_equities",
        ),
        ("", "active_etf_holdings_empty"),
        (
            '<tr><td><a href="?etfid=2890.TW">永豐金(2890.TW)</a></td><td>N/A</td><td>306</td></tr>',
            "active_etf_holdings_no_supported_equities",
        ),
        ("<tr><td>ASML HOLDING NV</td><td>2.85</td></tr>", "active_etf_holding_row_invalid"),
    ],
    ids=["unlinked-european-equities", "futures-only", "header-only", "unweighted-only", "incomplete-unlinked-row"],
)
def test_parse_moneydj_snapshot_classifies_tables_without_supported_holdings(
    rows: str,
    error_code: str,
) -> None:
    html = f"""
    <h1>(00422A.TW)-全部持股</h1>
    <div>資料日期：2026/12/08</div>
    <table>
      <tr><th>持股名稱</th><th>投資比例(%)</th><th>持有股數</th></tr>
      {rows}
    </table>
    """
    with pytest.raises(ActiveEtfProviderError, match=f"^{error_code}$"):
        parse_moneydj_holdings_html(
            html,
            fund=_fund("00422A", "主動摩根歐洲鑫收"),
            fetched_at=datetime(2026, 12, 8, 6, tzinfo=timezone.utc),
        )


def test_parse_moneydj_snapshot_ignores_unrelated_empty_table() -> None:
    holdings_html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()
    html = """
    <table>
      <tr><th>其他資料</th></tr>
      <tr class="emptyrow"><td>查無資料</td></tr>
    </table>
    """ + holdings_html

    snapshot = parse_moneydj_holdings_html(html, fund=_fund())

    assert snapshot.data_date == date(2026, 8, 28)


def test_parse_moneydj_snapshot_fails_closed_on_duplicate_equity() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text().replace(
        "FICDFN*1.TF&amp;back=00985A.TW\">台積電期貨(FICDFN*1.TF)",
        "2330.TW&amp;back=00985A.TW\">重複台積電(2330.TW)",
    )

    with pytest.raises(ActiveEtfProviderError, match="active_etf_duplicate_holding"):
        parse_moneydj_holdings_html(html, fund=_fund())


def test_parse_moneydj_snapshot_rejects_future_source_date() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text().replace(
        "資料日期：2026/08/28",
        "資料日期：2026/09/01",
    )

    with pytest.raises(ActiveEtfProviderError, match="active_etf_data_date_in_future"):
        parse_moneydj_holdings_html(
            html,
            fund=_fund(),
            fetched_at=datetime(2026, 8, 31, 5, tzinfo=timezone.utc),
        )


def test_parse_moneydj_snapshot_rejects_wrong_fund_page() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()

    with pytest.raises(ActiveEtfProviderError, match="active_etf_fund_identity_mismatch"):
        parse_moneydj_holdings_html(html, fund=_fund("00982A", "主動群益台灣強棒"))


def test_parse_moneydj_snapshot_uses_header_positions_instead_of_fixed_columns() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()
    html = html.replace(
        "<th>投資比例(%)</th><th>持有股數</th>",
        "<th>持有股數</th><th>投資比例(%)</th>",
    )
    for weight, shares in [("13.51", "588,000"), ("5.07", "110"), ("4.82", "26,000")]:
        html = html.replace(
            f"<td>{weight}</td>\n          <td>{shares}</td>",
            f"<td>{shares}</td>\n          <td>{weight}</td>",
        )

    snapshot = parse_moneydj_holdings_html(html, fund=_fund())

    assert [(row.symbol, row.shares, row.weight_pct) for row in snapshot.holdings] == [
        ("2330.TW", 588000, Decimal("13.51")),
        ("2454.TW", 26000, Decimal("4.82")),
    ]


def test_parse_moneydj_snapshot_fails_closed_on_incomplete_holding_row() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text().replace(
        "<td>588,000</td>",
        "",
        1,
    )

    with pytest.raises(ActiveEtfProviderError, match="active_etf_holding_row_invalid"):
        parse_moneydj_holdings_html(html, fund=_fund())


def test_parse_moneydj_snapshot_rejects_shares_above_json_safe_integer() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text().replace(
        "588,000",
        "9,007,199,254,740,992",
        1,
    )

    with pytest.raises(ActiveEtfProviderError, match="active_etf_holding_shares_invalid"):
        parse_moneydj_holdings_html(html, fund=_fund())


def test_moneydj_provider_uses_twse_registry_and_public_holdings_page() -> None:
    calls: list[str] = []
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()

    def fake_get(url: str, **kwargs):
        calls.append(url)
        if "activeList" in url:
            return FakeResponse(
                payload={
                    "status": "ok",
                    "fields": ["證券代號", "證券簡稱", "管理方式", "ETF分類"],
                    "data": [["00985A", "主動野村台灣50", "主動式交易所交易基金", "domestic"]],
                }
            )
        return FakeResponse(text=html)

    provider = MoneyDjActiveEtfProvider(request_get=fake_get)
    registry = provider.fetch_registry()
    snapshot = provider.fetch_snapshot(registry[0])

    assert snapshot.fund.fund_code == "00985A"
    assert len(calls) == 2
    assert "activeList" in calls[0]
    assert "etfid=00985A.TW" in calls[1]


def test_moneydj_provider_preserves_exact_response_bytes() -> None:
    html = (FIXTURE_ROOT / "moneydj_00985a.html").read_text()
    raw_payload = b"upstream-prefix:" + html.encode("utf-8")
    provider = MoneyDjActiveEtfProvider(
        request_get=lambda *args, **kwargs: FakeResponse(text=html, content=raw_payload)
    )

    snapshot = provider.fetch_snapshot(_fund())

    assert snapshot.raw_payload == raw_payload
    assert snapshot.payload_hash == hashlib.sha256(raw_payload).hexdigest()


def test_refresh_is_idempotent_and_daily_response_compares_per_fund_snapshots(
    etf_db_session: Session,
) -> None:
    first = _snapshot(
        date(2026, 8, 27),
        [
            ("2330.TW", "台積電", 100, "50.00"),
            ("2454.TW", "聯發科", 50, "30.00"),
            ("2303.TW", "聯電", 40, "10.00"),
            ("2317.TW", "鴻海", 30, "5.00"),
            ("2881.TW", "富邦金", 20, "3.00"),
            ("2891.TW", "中信金", 10, "2.00"),
        ],
    )
    first_result = refresh_active_etf_holdings(
        etf_db_session,
        provider=FakeProvider({"00985A": first}),
        max_workers=1,
    )
    second = _snapshot(
        date(2026, 8, 28),
        [
            ("2330.TW", "台積電", 120, "51.00"),
            ("2303.TW", "聯電", 48, "10.20"),
            ("2317.TW", "鴻海", 36, "5.10"),
            ("2881.TW", "富邦金", 24, "3.10"),
            ("2891.TW", "中信金", 12, "2.10"),
            ("3711.TW", "日月光投控", 20, "4.00"),
        ],
    )
    second_provider = FakeProvider({"00985A": second})
    second_result = refresh_active_etf_holdings(
        etf_db_session,
        provider=second_provider,
        max_workers=1,
    )
    repeated_result = refresh_active_etf_holdings(
        etf_db_session,
        provider=second_provider,
        max_workers=1,
    )

    response = get_active_etf_daily_response(etf_db_session)

    assert first_result.snapshots_created == 1
    assert second_result.snapshots_created == 1
    assert repeated_result.snapshots_reused == 1
    assert repeated_result.verified_snapshots == 0
    assert repeated_result.single_source_snapshots == 1
    assert etf_db_session.scalar(select(func.count()).select_from(ActiveEtfHoldingSnapshot)) == 2
    observations = list(etf_db_session.scalars(select(ActiveEtfSourceObservation)))
    assert len(observations) == 2
    assert all(gzip.decompress(row.raw_payload_gzip) for row in observations)
    assert response is not None
    assert response.data_date == date(2026, 8, 28)
    assert response.funds[0].source_provider == "moneydj"
    assert "etfid=00985A.TW" in response.funds[0].source_url
    assert response.summary.additions == 1
    assert response.summary.increases == 5
    assert response.summary.removals == 1
    assert response.summary.decreases == 0
    assert response.funds[0].common_scale_ratio == Decimal("1.2000")
    assert all(
        change.likely_fund_scale_change
        for change in response.changes
        if change.action == "increased"
    )
    assert next(change for change in response.changes if change.symbol == "3711.TW").action == "added"
    assert next(change for change in response.changes if change.symbol == "2454.TW").action == "removed"
    assert all(change.source_provider == "moneydj" for change in response.changes)
    assert all(change.verification_status == "single_source" for change in response.changes)
    assert all(change.source_count == 1 for change in response.changes)


def test_refresh_preserves_successes_and_reports_failed_funds(
    etf_db_session: Session,
) -> None:
    good_fund = _fund()
    failed_fund = _fund("00982A", "主動群益台灣強棒")

    class PartialProvider(FakeProvider):
        def fetch_snapshot(self, fund: ActiveEtfFundDescriptor) -> ActiveEtfFundSnapshot:
            if fund.fund_code == "00982A":
                raise ActiveEtfProviderError("active_etf_holdings_table_missing")
            return self.snapshots[fund.fund_code]

    result = refresh_active_etf_holdings(
        etf_db_session,
        provider=PartialProvider(
            {"00985A": _snapshot(date(2026, 8, 28), [("2330.TW", "台積電", 100, "10")])},
            funds=[good_fund, failed_fund],
        ),
        max_workers=1,
    )

    assert result.status == "partial"
    assert result.snapshots_created == 1
    assert result.errors[0].fund_code == "00982A"
    assert result.errors[0].code == "active_etf_snapshot_fetch_failed"


@pytest.mark.parametrize(
    ("provider_code", "expected_code"),
    [
        ("active_etf_holdings_not_published", "active_etf_holdings_not_published"),
        ("active_etf_holdings_no_supported_equities", "active_etf_holdings_no_supported_equities"),
        ("active_etf_holdings_empty", "active_etf_snapshot_fetch_failed"),
    ],
)
def test_refresh_classifies_provider_errors(
    etf_db_session: Session,
    provider_code: str,
    expected_code: str,
) -> None:
    good_fund = _fund()
    other_fund = _fund("00409A", "主動復華全球50")

    class PartialProvider(FakeProvider):
        def fetch_snapshot(self, fund: ActiveEtfFundDescriptor) -> ActiveEtfFundSnapshot:
            if fund.fund_code == "00409A":
                raise ActiveEtfProviderError(provider_code)
            return self.snapshots[fund.fund_code]

    result = refresh_active_etf_holdings(
        etf_db_session,
        provider=PartialProvider(
            {"00985A": _snapshot(date(2026, 8, 28), [("2330.TW", "台積電", 100, "10")])},
            funds=[good_fund, other_fund],
        ),
        max_workers=1,
    )

    assert result.status == "partial"
    assert result.snapshots_created == 1
    assert result.errors[0].fund_code == "00409A"
    assert result.errors[0].code == expected_code


def test_single_source_snapshot_is_retained_and_publishes_changes(
    etf_db_session: Session,
) -> None:
    first = _snapshot(
        date(2026, 8, 27),
        [("2330.TW", "台積電", 100, "10")],
    )
    second = _snapshot(
        date(2026, 8, 28),
        [("2330.TW", "台積電", 120, "11")],
    )
    refresh_active_etf_holdings(
        etf_db_session,
        provider=FakeProvider({"00985A": first}),
        max_workers=1,
    )
    result = refresh_active_etf_holdings(
        etf_db_session,
        provider=FakeProvider({"00985A": second}),
        max_workers=1,
    )

    response = get_active_etf_daily_response(etf_db_session)

    assert result.single_source_snapshots == 1
    assert response is not None
    assert response.covered_funds == 1
    assert response.funds[0].status == "ready"
    assert response.funds[0].verification_reason == "moneydj_only"
    assert response.funds[0].previous_date == date(2026, 8, 27)
    assert response.changes[0].action == "increased"
    assert response.changes[0].verification_status == "single_source"
    assert response.changes[0].source_count == 1
    assert response.consensus[0].symbol == "2330.TW"
    assert response.consensus[0].fund_count == 1


def test_unchanged_daily_snapshot_is_ready_with_zero_changes(
    etf_db_session: Session,
) -> None:
    holdings = [("2330.TW", "台積電", 100, "10")]
    for data_date in (date(2026, 8, 27), date(2026, 8, 28)):
        refresh_active_etf_holdings(
            etf_db_session,
            provider=FakeProvider({"00985A": _snapshot(data_date, holdings)}),
            max_workers=1,
        )

    response = get_active_etf_daily_response(etf_db_session)

    assert response is not None
    assert response.data_date == date(2026, 8, 28)
    assert response.covered_funds == 1
    assert response.funds[0].status == "ready"
    assert response.funds[0].change_count == 0
    assert response.changes == []


def test_daily_response_normalizes_legacy_verification_to_moneydj_only(
    etf_db_session: Session,
) -> None:
    first = _snapshot(
        date(2026, 8, 27),
        [("2330.TW", "台積電", 100, "10")],
    )
    second = _snapshot(
        date(2026, 8, 28),
        [("2330.TW", "台積電", 120, "11")],
    )
    for snapshot in (first, second):
        refresh_active_etf_holdings(
            etf_db_session,
            provider=FakeProvider({"00985A": snapshot}),
            max_workers=1,
        )
    current = etf_db_session.scalar(
        select(ActiveEtfHoldingSnapshot).where(
            ActiveEtfHoldingSnapshot.fund_code == "00985A",
            ActiveEtfHoldingSnapshot.data_date == second.data_date,
        )
    )
    assert current is not None
    current.verification_status = "conflict"
    current.source_count = 2
    current.verification_details = {
        "reason": "holding_mismatch",
        "sources": [
            {
                "source_provider": "moneydj",
                "data_date": "2026-08-28",
            },
            {
                "source_provider": "issuer_official",
                "data_date": "2026-08-28",
            },
        ],
    }
    etf_db_session.add(
        ActiveEtfSourceObservation(
            fund_code="00985A",
            data_date=second.data_date,
            fetched_at=second.fetched_at,
            source_provider="issuer_official",
            source_url="https://issuer.example/holdings",
            payload_hash="f" * 64,
            normalized_hash="e" * 64,
            parser_version="legacy-official-v1",
            raw_payload_gzip=gzip.compress(b"legacy-official"),
            raw_size_bytes=15,
            holding_count=1,
            skipped_instrument_count=0,
        )
    )
    etf_db_session.commit()

    response = get_active_etf_daily_response(etf_db_session)

    assert response is not None
    assert response.covered_funds == 1
    assert response.funds[0].status == "ready"
    assert response.funds[0].verification_status == "single_source"
    assert response.funds[0].source_count == 1
    assert response.funds[0].verification_reason == "moneydj_only"
    assert [source.source_provider for source in response.funds[0].sources] == ["moneydj"]
    assert response.changes[0].verification_status == "single_source"
    assert response.changes[0].source_count == 1


def test_refresh_rejects_explicit_empty_fund_selection(etf_db_session: Session) -> None:
    provider = FakeProvider(
        {"00985A": _snapshot(date(2026, 8, 28), [("2330.TW", "台積電", 100, "10")])}
    )

    with pytest.raises(ActiveEtfProviderError, match="active_etf_requested_funds_empty"):
        refresh_active_etf_holdings(
            etf_db_session,
            provider=provider,
            fund_codes=[],
            max_workers=1,
        )


def test_registry_sync_fails_closed_before_disabling_on_large_coverage_drop(
    etf_db_session: Session,
) -> None:
    funds = [_fund(f"{9800 + index:05d}A", f"測試基金 {index}") for index in range(5)]
    for fund in funds:
        etf_db_session.add(
            ActiveEtfFund(
                fund_code=fund.fund_code,
                name=fund.name,
                market="TW",
                source_provider="moneydj",
                source_url=fund.source_url,
                enabled=True,
            )
        )
    etf_db_session.commit()
    remaining = funds[:3]

    with pytest.raises(ActiveEtfProviderError, match="active_etf_registry_coverage_dropped"):
        refresh_active_etf_holdings(
            etf_db_session,
            provider=FakeProvider(
                {
                    fund.fund_code: _snapshot(
                        date(2026, 8, 28),
                        [("2330.TW", "台積電", 100, "10")],
                        fund=fund,
                    )
                    for fund in remaining
                },
                funds=remaining,
            ),
            max_workers=1,
        )

    assert etf_db_session.scalar(
        select(func.count()).select_from(ActiveEtfFund).where(ActiveEtfFund.enabled.is_(True))
    ) == 5


def test_daily_response_excludes_stale_funds_from_date_and_builds_consensus(
    etf_db_session: Session,
) -> None:
    first_fund = _fund()
    second_fund = _fund("00982A", "主動群益台灣強棒")
    funds = [first_fund, second_fund]
    refresh_active_etf_holdings(
        etf_db_session,
        provider=FakeProvider(
            {
                fund.fund_code: _snapshot(
                    date(2026, 8, 27),
                    [("2330.TW", "台積電", 100, "10")],
                    fund=fund,
                )
                for fund in funds
            },
            funds=funds,
        ),
        max_workers=1,
    )
    refresh_active_etf_holdings(
        etf_db_session,
        provider=FakeProvider(
            {
                first_fund.fund_code: _snapshot(
                    date(2026, 8, 28),
                    [("2330.TW", "台積電", 120, "11")],
                    fund=first_fund,
                ),
                second_fund.fund_code: _snapshot(
                    date(2026, 8, 28),
                    [("2330.TW", "台積電", 110, "10.5")],
                    fund=second_fund,
                ),
            },
            funds=funds,
        ),
        max_workers=1,
    )

    response = get_active_etf_daily_response(etf_db_session)

    assert response is not None
    assert response.covered_funds == 2
    assert response.consensus[0].symbol == "2330.TW"
    assert response.consensus[0].direction == "increase"
    assert response.consensus[0].fund_count == 2

    second_snapshot = etf_db_session.scalar(
        select(ActiveEtfHoldingSnapshot).where(
            ActiveEtfHoldingSnapshot.fund_code == second_fund.fund_code,
            ActiveEtfHoldingSnapshot.data_date == date(2026, 8, 28),
        )
    )
    assert second_snapshot is not None
    etf_db_session.delete(second_snapshot)
    etf_db_session.commit()

    partial_response = get_active_etf_daily_response(etf_db_session)

    assert partial_response is not None
    assert partial_response.covered_funds == 1
    assert partial_response.consensus[0].symbol == "2330.TW"
    assert partial_response.consensus[0].fund_count == 1
    stale_fund = next(fund for fund in partial_response.funds if fund.fund_code == "00982A")
    assert stale_fund.status == "missing"
    assert stale_fund.latest_data_date == date(2026, 8, 27)


@pytest.fixture()
def etf_client(etf_db_session: Session, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    snapshot = _snapshot(
        date(2026, 8, 28),
        [("2330.TW", "台積電", 100, "10.00")],
    )
    provider = FakeProvider({"00985A": snapshot})
    api.app.dependency_overrides[get_db] = lambda: etf_db_session
    api.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    api.app.dependency_overrides[require_daily_radar_internal_auth] = lambda: None
    api.app.dependency_overrides[get_active_etf_holdings_provider] = lambda: provider
    try:
        yield TestClient(api.app)
    finally:
        api.app.dependency_overrides.pop(get_db, None)
        api.app.dependency_overrides.pop(get_current_user, None)
        api.app.dependency_overrides.pop(require_daily_radar_internal_auth, None)
        api.app.dependency_overrides.pop(get_active_etf_holdings_provider, None)


def test_active_etf_internal_refresh_and_authenticated_read_endpoint(
    etf_client: TestClient,
) -> None:
    refreshed = etf_client.post("/internal/active-etf-holdings/refresh", json={})
    daily = etf_client.get("/active-etf-holdings/daily")

    assert refreshed.status_code == 200
    assert refreshed.json()["snapshots_created"] == 1
    assert daily.status_code == 200
    assert daily.json()["data_date"] == "2026-08-28"
    assert daily.json()["funds"][0]["status"] == "no_baseline"
    assert daily.json()["funds"][0]["source_provider"] == "moneydj"


def test_active_etf_daily_endpoint_returns_stable_not_found_error(
    etf_client: TestClient,
) -> None:
    response = etf_client.get("/active-etf-holdings/daily")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "active_etf_holdings_not_found"
