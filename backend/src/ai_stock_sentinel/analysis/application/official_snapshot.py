"""Post-close analysis snapshots from verified Taiwanese market archives."""
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ai_stock_sentinel.clock import today_taipei
from ai_stock_sentinel.daily_radar.market_bar_repository import DEFAULT_MARKET_BAR_DATASET, get_taiwan_daily_bars
from ai_stock_sentinel.daily_radar.official_adjusted_bars import (
    compute_official_adjusted_bars, load_official_corporate_actions_archives,
)
from ai_stock_sentinel.daily_radar.signal_quote import archive_time
from ai_stock_sentinel.daily_radar.trading_calendar import CalendarEvidenceIndex, stored_calendars
from ai_stock_sentinel.db.models import TaiwanDailyBar
from ai_stock_sentinel.models import StockSnapshot
from ai_stock_sentinel.taiwan_symbols import is_supported_taiwan_symbol


def _final_bars(market):
    return (
        TaiwanDailyBar.market == market, TaiwanDailyBar.is_final.is_(True),
        TaiwanDailyBar.dataset == DEFAULT_MARKET_BAR_DATASET, TaiwanDailyBar.adjustment_mode == "unadjusted",
    )


def has_local_taiwan_symbol(
    db: Session, symbol: str, *, today: date | None = None, max_age_days: int = 30,
) -> bool:
    if not is_supported_taiwan_symbol(symbol):
        return False
    today = today or today_taipei()
    try:
        with db.begin_nested():
            found = db.scalar(select(TaiwanDailyBar.symbol).where(
                *_final_bars(symbol.split(".")[1]), TaiwanDailyBar.symbol == symbol,
                TaiwanDailyBar.trade_date.between(today - timedelta(days=max_age_days), today),
            ).limit(1))
            return found == symbol
    except SQLAlchemyError:
        return False


def build_official_taiwan_snapshot(db: Session, symbol: str, *, today: date) -> StockSnapshot | None:
    if not is_supported_taiwan_symbol(symbol):
        return None
    market = symbol.split(".")[1]
    # On weekdays yesterday's close is never a substitute for today's pending report.
    weekend = today.weekday() >= 5
    date_filter = TaiwanDailyBar.trade_date <= today if weekend else TaiwanDailyBar.trade_date == today
    try:
        with db.begin_nested():
            latest = db.scalar(select(func.max(TaiwanDailyBar.trade_date)).where(
                *_final_bars(market), date_filter,
            ))
            if type(latest) is not date or latest.weekday() >= 5:
                return None
            if (today - latest).days > 7:
                return None
            if weekend:
                friday = today - timedelta(days=today.weekday() - 4)
                if latest < friday:
                    index = CalendarEvidenceIndex(stored_calendars(db, as_of_date=today))
                    official = index.for_signal(latest)
                    if (official is None or official.through < friday or friday in official.sessions
                            or not official.sessions or official.sessions[-1] != latest):
                        return None
            rows = get_taiwan_daily_bars(db, symbols=[symbol], start_date=latest-timedelta(days=365), end_date=latest)
            if len(rows) < 60 or rows[-1].trade_date != latest:
                return None
            archive = load_official_corporate_actions_archives(db, markets=(market,)).get(market)
            bars, _ = compute_official_adjusted_bars(symbol, rows, archive)
            if not bars:
                return None
            last = bars[-1]
            dates = [str(bar.trade_date) for bar in bars]
            return StockSnapshot(
                symbol=symbol, name=last.name or symbol, currency="TWD", current_price=float(last.close),
                previous_close=float(bars[-2].close), day_open=float(last.open), day_high=float(last.high),
                day_low=float(last.low), volume=last.volume, fetched_at=archive_time(last.fetched_at),
                recent_opens=[float(b.open) for b in bars], recent_open_dates=dates,
                recent_highs=[float(b.high) for b in bars], recent_high_dates=dates,
                recent_lows=[float(b.low) for b in bars], recent_low_dates=dates,
                recent_closes=[float(b.close) for b in bars], recent_close_dates=dates,
                recent_volumes=[b.volume for b in bars], recent_volume_dates=dates,
                data_dates={"ohlcv": str(latest)}, history_source="official_adjusted_bars",
                history_adjustment="official_corporate_actions", volume_source="history_fallback",
                exchange="TWSE" if market == "TW" else "TPEX", exchange_timezone="Asia/Taipei",
            )
    except (SQLAlchemyError, TypeError, ValueError, ArithmeticError):
        return None
