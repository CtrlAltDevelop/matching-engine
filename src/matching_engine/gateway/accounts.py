"""Per-account routes, mounted only when ``ME_ACCOUNT_API`` is set.

The gateway has no authentication: the account in the path or query is taken
on trust. Enable these only behind something that authenticates the caller and
checks which account they may see or act on.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, WebSocket, status

from matching_engine.book import RestingOrder
from matching_engine.domain import MAX_INT64, CancelAll, CancelAllAfter, NewOrder, Side
from matching_engine.events import CancelTimerSet, OrderCancelled, Trade
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.orders import ClientOrderId, order_id_of
from matching_engine.gateway.schemas import (
    SECOND_NS,
    CancelAfterRequest,
    CancelAfterResponse,
    FillsResponse,
    FillView,
    MassCancelResponse,
    OpenOrdersResponse,
    OrderState,
    QueueResponse,
    render_event,
)
from matching_engine.gateway.worker import MarketUnavailableError, MarketWorker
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
async def cancel_all(
    request: Request,
    symbol: Symbol,
    account: Account,
    side: Side | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
) -> MassCancelResponse:
    """Cancel everything the account has open on this market, atomically.

    ``side`` and an inclusive price range narrow it down; a price range leaves
    parked stops alone.
    """
    worker = market_or_404(request, symbol)
    try:
        low, high = (0 if p is None else worker.spec.to_ticks(p) for p in (min_price, max_price))
        if high and low > high:
            raise ValueError("min_price is above max_price")
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    try:
        sc, events = await worker.submit(lambda _seq: CancelAll(account, side, low, high))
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
    return _state(market_or_404(request, symbol), order_id, account)


@router.get("/markets/{symbol}/client-orders/{client_order_id}")
async def status_by_client_id(
    request: Request, symbol: Symbol, client_order_id: ClientOrderId, account: Account
) -> OrderState:
    worker = market_or_404(request, symbol)
    return _state(worker, order_id_of(worker, account, client_order_id), account)


@router.get("/markets/{symbol}/orders/{order_id}/queue")
async def queue_position(
    request: Request,
    symbol: Symbol,
    order_id: Annotated[int, Path(ge=1, le=MAX_INT64)],
    account: Account,
) -> QueueResponse:
    worker = market_or_404(request, symbol)
    book = worker.engine.book
    order = book.orders.get(order_id)
    if order is None or order.account != account:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no resting order {order_id} for this account"
        )
    orders, lots = book.queue_ahead(order)
    return QueueResponse(
        order_id=order_id,
        seq=worker.engine.last_seq,
        orders_ahead=orders,
        quantity_ahead=worker.spec.qty(lots),
    )


@router.get("/markets/{symbol}/fills")
async def fills(
    request: Request,
    symbol: Symbol,
    account: Account,
    limit: Annotated[int, Query(ge=1, le=1_000)] = 100,
    after: Annotated[int, Query(ge=0)] = 0,
) -> FillsResponse:
    """The account's newest fills, oldest first, from the trades the market still remembers."""
    worker = market_or_404(request, symbol)
    trades = worker.history.fills_of(account, limit, after)
    return FillsResponse(
        symbol=worker.spec.symbol,
        account=account,
        fills=[fill for t in trades for fill in _fills(worker.spec, t, account)],
    )


@router.post("/markets/{symbol}/cancel-after")
async def cancel_after(
    request: Request, symbol: Symbol, account: Account, body: CancelAfterRequest
) -> CancelAfterResponse:
    """A dead man's switch: cancel everything unless this is called again in time."""
    worker = market_or_404(request, symbol)
    deadline = worker.now() + body.seconds * SECOND_NS if body.seconds else 0
    try:
        sc, events = await worker.submit(lambda _seq: CancelAllAfter(account, deadline))
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if not isinstance(events[0], CancelTimerSet):  # queued for longer than it was set for
        raise HTTPException(status.HTTP_409_CONFLICT, "the deadline had already passed")
    return CancelAfterResponse(account=account, seq=sc.seq, deadline=deadline or None)


def _fills(spec: MarketSpec, t: Trade, account: int) -> list[FillView]:
    """One side of a trade, or both if the account traded with itself."""
    maker_side = Side.SELL if t.taker_side is Side.BUY else Side.BUY
    sides = []
    if t.maker_account == account:
        sides.append((t.maker_order_id, maker_side, "maker"))
    if t.taker_account == account:
        sides.append((t.taker_order_id, t.taker_side, "taker"))
    return [
        FillView(
            trade_id=t.trade_id,
            seq=t.seq,
            ts=t.ts,
            order_id=order_id,
            side=side,
            liquidity="maker" if liquidity == "maker" else "taker",
            price=spec.price(t.price),
            qty=spec.qty(t.qty),
        )
        for order_id, side, liquidity in sides
    ]


def _state(worker: MarketWorker, order_id: int, account: int) -> OrderState:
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
    events: Literal["fills", "all"] = "fills",
) -> None:
    """One account's fills and triggered stops, live only: nothing is replayed.

    ``events=all`` adds everything else that happens to its orders: accepted,
    amended, reduced, rejected and cancelled, with the reason.

    With ``cancel_on_disconnect`` the account's orders on this market are
    cancelled when its last such socket closes, for whatever reason.
    """
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    await ws.accept()
    subscriber, hello = worker.hub.subscribe_account(
        account, worker.engine, lifecycle=events == "all"
    )
    if cancel_on_disconnect:
        worker.guard(account)
    try:
        await stream(ws, subscriber, hello)
    finally:
        worker.hub.unsubscribe(subscriber)
        if cancel_on_disconnect:
            worker.release(account)
