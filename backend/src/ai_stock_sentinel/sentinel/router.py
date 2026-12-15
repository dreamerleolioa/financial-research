from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ai_stock_sentinel.auth.dependencies import get_current_user
from ai_stock_sentinel.db.models import User, UserWatchlist
from ai_stock_sentinel.db.session import get_db
from ai_stock_sentinel.sentinel.evaluator import evaluate_sentinel_symbols, resolve_latest_sentinel_trade_date
from ai_stock_sentinel.sentinel.schemas import (
    MAX_SENTINEL_SYMBOLS, SentinelAddRequest, SentinelDeleteResponse, SentinelItemOut, SentinelListResponse,
)
from ai_stock_sentinel.taiwan_symbols import normalize_taiwan_symbol, taiwan_stock_symbol_predicate, validate_taiwan_symbol


router = APIRouter(prefix="/sentinel", tags=["sentinel"])
_PIN_SYMBOL = func.upper(func.trim(UserWatchlist.symbol))


def _owned_taiwan_pins(user_id: int):
    return (UserWatchlist.user_id == user_id) & taiwan_stock_symbol_predicate(UserWatchlist.symbol)


def _pin_fields(pin: UserWatchlist) -> dict:
    return {"sort_order": pin.sort_order, "created_at": pin.created_at}


@router.get("")
def list_sentinel(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
) -> SentinelListResponse:
    pins = db.scalars(select(UserWatchlist).where(_owned_taiwan_pins(current_user.id))
                      .order_by(UserWatchlist.sort_order, UserWatchlist.id))
    by_symbol: dict[str, UserWatchlist] = {}
    for pin in pins:
        by_symbol.setdefault(normalize_taiwan_symbol(pin.symbol), pin)
    day = resolve_latest_sentinel_trade_date(db)
    values = evaluate_sentinel_symbols(db, symbols=list(by_symbol), as_of_date=day)
    items = [SentinelItemOut(**_pin_fields(pin), **values[symbol]) for symbol, pin in by_symbol.items()]
    return SentinelListResponse(count=len(items), as_of_date=day, items=items)


@router.post("", status_code=201, response_model=SentinelItemOut)
def add_sentinel(
    payload: SentinelAddRequest, response: Response,
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
) -> SentinelItemOut | JSONResponse:
    try:
        symbol = validate_taiwan_symbol(payload.symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    user_id = current_user.id
    # Two distinct symbols can race for the last slot. Serialize the count and
    # insert on the parent row, even when the user has no pins yet.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE user_watchlist SET id=id WHERE 0"))
    else:
        db.scalar(select(User.id).where(User.id == user_id).with_for_update())
    owned = _owned_taiwan_pins(user_id)
    lookup = (select(UserWatchlist).where(owned, _PIN_SYMBOL == symbol)
              .order_by(UserWatchlist.sort_order, UserWatchlist.id).limit(1))
    pin = db.scalar(lookup)
    if pin is not None:
        response.status_code = 200
    else:
        count, last_order = db.execute(select(
            func.count(func.distinct(_PIN_SYMBOL)), func.max(UserWatchlist.sort_order),
        ).where(owned)).one()
        if count >= MAX_SENTINEL_SYMBOLS:
            db.rollback()
            return JSONResponse(status_code=409, content={
                "code": "SENTINEL_LIMIT_REACHED",
                "message": f"最多只能釘選 {MAX_SENTINEL_SYMBOLS} 檔標的，請先移除既有釘選再新增。",
            })
        pin = UserWatchlist(user_id=user_id, symbol=symbol, sort_order=(last_order or 0) + 1)
        db.add(pin)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            pin = db.scalar(lookup)
            if pin is None:
                raise
            response.status_code = 200

    fields = _pin_fields(pin)
    db.commit()  # Release the per-user lock before reading market history.
    day = resolve_latest_sentinel_trade_date(db)
    values = evaluate_sentinel_symbols(db, symbols=[symbol], as_of_date=day)
    return SentinelItemOut(**fields, **values[symbol])


@router.delete("/{symbol}")
def delete_sentinel(
    symbol: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
) -> SentinelDeleteResponse:
    normalized = normalize_taiwan_symbol(symbol)
    deleted = db.scalar(delete(UserWatchlist).where(
        _owned_taiwan_pins(current_user.id), _PIN_SYMBOL == normalized,
    ).returning(UserWatchlist.id))
    if deleted is None:
        raise HTTPException(status_code=404, detail="找不到此釘選標的。")
    db.commit()
    return SentinelDeleteResponse(symbol=normalized)
