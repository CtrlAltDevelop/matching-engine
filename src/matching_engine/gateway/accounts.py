"""Per-account routes, mounted only when ``ME_ACCOUNT_API`` is set.

The gateway has no authentication: the account in the path or query is taken
on trust. Enable these only behind something that authenticates the caller and
checks which account they may see or act on.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request, WebSocket, status

from matching_engine.book import RestingOrder
from matching_engine.domain import MAX_INT64, CancelAll, NewOrder
from matching_engine.events import OrderCancelled
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.schemas import (
    MassCancelResponse,
    OpenOrdersResponse,
    OrderState,
    render_event,
)
from matching_engine.gateway.worker import MarketUnavailableError
from matching_engine.market import MarketSpec

router = APIRouter()

Account = Annotated[int, Query(ge=1, le=MAX_INT64)]


@router.get("/markets/{symbol}/orders")
async def open_orders(request: Request, symbol: Symbol, account: Account) -> OpenOrdersResponse:
    """Resting orders in book priority order, then parked stops in arrival order."""
    worker = market_or_404(request, symbol)
    spec, engine = worker.spec, worker.engine
    orders = [_resting(spec, o) for o in engine.book.orders_of(account)]
    orders += [_parked(spec, o) for o in engine.stops.of(account)]
    return OpenOrdersResponse(symbol=spec.symbol, seq=engine.last_seq, orders=orders)


@router.delete("/markets/{symbol}/orders")
async def cancel_all(request: Request, symbol: Symbol, account: Account) -> MassCancelResponse:
    """Cancel everything the account has open on this market, atomically."""
    worker = market_or_404(request, symbol)
    try:
        sc, events = await worker.submit(lambda _seq: CancelAll(account))
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return MassCancelResponse(
        seq=sc.seq,
        cancelled=[e.order_id for e in events if isinstance(e, OrderCancelled)],
        events=[render_event(worker.spec, e) for e in events],
    )


@router.get("/markets/{symbol}/orders/{order_id}")
async def order_status(
    request: Request,
    symbol: Symbol,
    order_id: Annotated[int, Path(ge=1, le=MAX_INT64)],
    account: Account,
) -> OrderState:
    """One order. 404 also covers another account's order and one too old to remember."""
    worker = market_or_404(request, symbol)
    spec, engine = worker.spec, worker.engine
    resting = engine.book.orders.get(order_id)
    if resting is not None and resting.account == account:
        return _resting(spec, resting)
    parked = engine.stops.get(order_id)
    if parked is not None and parked.account == account:
        return _parked(spec, parked)
    closed = worker.closed.get(order_id) if worker.closed else None
    if closed is not None and closed.account == account:
        return OrderState(
            order_id=order_id, status=closed.status, quantity=spec.qty(closed.remaining)
        )
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"no order {order_id} for this account")


def _resting(spec: MarketSpec, order: RestingOrder) -> OrderState:
    return OrderState(
        order_id=order.order_id,
        status="resting",
        side=order.side,
        price=spec.price(order.price),
        quantity=spec.qty(order.remaining + order.hidden),
    )


def _parked(spec: MarketSpec, order: NewOrder) -> OrderState:
    return OrderState(
        order_id=order.order_id,
        status="pending",
        side=order.side,
        price=spec.price(order.price) if order.price else None,
        stop_price=spec.price(order.stop_price) if order.stop_price else None,
        quantity=spec.qty(order.qty),
    )


@router.websocket("/markets/{symbol}/accounts/{account}/ws")
async def account_feed(
    ws: WebSocket,
    symbol: str,
    account: Annotated[int, Path(ge=1, le=MAX_INT64)],
    cancel_on_disconnect: bool = False,
) -> None:
    """One account's fills and triggered stops, live only: nothing is replayed.

    With ``cancel_on_disconnect`` the account's orders on this market are
    cancelled when its last such socket closes, for whatever reason.
    """
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    await ws.accept()
    subscriber, hello = worker.hub.subscribe_account(account, worker.engine)
    if cancel_on_disconnect:
        worker.guard(account)
    try:
        await stream(ws, subscriber, hello)
    finally:
        worker.hub.unsubscribe(subscriber)
        if cancel_on_disconnect:
            worker.release(account)
