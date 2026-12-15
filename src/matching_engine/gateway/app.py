"""FastAPI application: REST order entry, book views and a WebSocket feed per market."""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import msgspec
from fastapi import (
    APIRouter,
    FastAPI,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    WebSocket,
    status,
)

from matching_engine import __version__
from matching_engine.domain import MAX_INT64, CancelOrder, NewOrder, Side
from matching_engine.events import (
    Event,
    OrderCancelled,
    OrderRejected,
    OrderReplaced,
    RejectReason,
)
from matching_engine.gateway import accounts, admin, metrics
from matching_engine.gateway.config import Settings
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.history import MINUTE_NS
from matching_engine.gateway.limits import market_limits
from matching_engine.gateway.marketdata import MarketDataHub
from matching_engine.gateway.schemas import (
    INTERVAL_MINUTES,
    BookOrder,
    BookResponse,
    CancelResponse,
    CandlesResponse,
    CandleView,
    DepthResponse,
    Interval,
    MarketInfo,
    OrderRequest,
    OrderResponse,
    PublicTrade,
    ReplaceRequest,
    ReplaceResponse,
    TradesResponse,
    order_outcome,
    render_depth,
    render_event,
)
from matching_engine.gateway.worker import MarketUnavailableError, MarketWorker
from matching_engine.journal import Journal

router = APIRouter()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        workers = open_markets(settings)
        for worker in workers.values():
            worker.start()
        app.state.workers = workers
        try:
            yield
        finally:
            for worker in workers.values():
                await worker.stop()

    app = FastAPI(
        title="Matching Engine Gateway",
        version=__version__,
        summary="Price-time priority order entry and market data.",
        lifespan=lifespan,
    )
    app.include_router(router)
    if settings.account_api:
        app.include_router(accounts.router)
    if settings.admin_token:
        app.state.admin_token = settings.admin_token
        app.include_router(admin.router)
    return app


def open_markets(settings: Settings) -> dict[str, MarketWorker]:
    """Recover every configured market from its own directory."""
    workers = {}
    limits = market_limits(settings)  # before any market is opened, so a bad limit is clean
    for spec in settings.markets:
        journal = Journal(settings.data_dir / spec.symbol, fsync=settings.fsync)
        engine, report = journal.recover()
        hub = MarketDataHub(
            spec, depth_levels=settings.depth_levels, subscriber_queue=settings.subscriber_queue
        )
        workers[spec.symbol] = MarketWorker(
            spec,
            journal,
            engine,
            report,
            hub,
            batch_max=settings.batch_max,
            queue_max=settings.queue_max,
            snapshot_every=settings.snapshot_every,
            track_closed=settings.account_api,
            limits=limits[spec.symbol],
        )
    return workers


@router.get("/healthz")
async def health(request: Request) -> dict[str, str]:
    failed = [s for s, w in request.app.state.workers.items() if w.failure is not None]
    if failed:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"failed: {failed}")
    return {"status": "ok"}


@router.get("/metrics")
async def prometheus(request: Request) -> Response:
    body = metrics.render(request.app.state.workers.values())
    return Response(body, headers={"content-type": metrics.CONTENT_TYPE})


@router.get("/markets")
async def list_markets(request: Request) -> list[MarketInfo]:
    infos = []
    for worker in request.app.state.workers.values():
        spec, book = worker.spec, worker.engine.book
        bid, ask = book.best_bid(), book.best_ask()
        infos.append(
            MarketInfo(
                symbol=spec.symbol,
                tick_size=str(spec.tick_size),
                lot_size=str(spec.lot_size),
                last_seq=worker.engine.last_seq,
                best_bid=None if bid is None else spec.price(bid),
                best_ask=None if ask is None else spec.price(ask),
                mode=worker.engine.mode,
            )
        )
    return infos


@router.post("/markets/{symbol}/orders")
async def place_order(request: Request, symbol: Symbol, body: OrderRequest) -> OrderResponse:
    worker = market_or_404(request, symbol)
    try:
        template = body.to_command(worker.spec, order_id=0)
        # A retry must get its first answer, even if the price has since moved away.
        known = worker.engine.client_orders.get((template.account, template.client_order_id))
        if known is None or not _is_retry(known.order, template):
            reference = template.stop_price or worker.engine.last_trade_price
            worker.limits.check(template.qty, template.price, reference)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    try:
        # The order id is the sequence number, assigned inside the worker.
        sc, events = await worker.submit(
            lambda seq: msgspec.structs.replace(template, order_id=seq)
        )
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    order = msgspec.structs.replace(template, order_id=sc.seq)
    seq, duplicate = sc.seq, False
    if order.client_order_id and _repeats_a_client_id(events):
        original = worker.engine.client_orders.get((order.account, order.client_order_id))
        if original is not None and _is_retry(original.order, order):
            order, events, duplicate = original.order, original.events, True
            seq = events[0].seq
    outcome, filled = order_outcome(order, events)
    return OrderResponse(
        order_id=order.order_id,
        seq=seq,
        duplicate=duplicate,
        status=outcome,
        filled_quantity=worker.spec.qty(filled),
        events=[render_event(worker.spec, e) for e in events],
    )


def _is_retry(first: NewOrder, again: NewOrder) -> bool:
    """Whether ``again`` asks for what ``first`` did, order id aside.

    Accounts are not authenticated and ids can be guessable, so knowing an id
    alone must not return another caller's order.
    """
    return first == msgspec.structs.replace(again, order_id=first.order_id)


def _repeats_a_client_id(events: list[Event]) -> bool:
    first = events[0]
    return (
        isinstance(first, OrderRejected) and first.reason is RejectReason.DUPLICATE_CLIENT_ORDER_ID
    )


@router.delete("/markets/{symbol}/orders/{order_id}")
async def cancel_order(
    request: Request,
    symbol: Symbol,
    order_id: Annotated[int, Path(ge=1, le=MAX_INT64)],
    account: Annotated[int, Query(ge=1, le=MAX_INT64)],
) -> CancelResponse:
    worker = market_or_404(request, symbol)
    try:
        sc, events = await worker.submit(lambda _seq: CancelOrder(order_id, account))
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    cancelled = any(isinstance(e, OrderCancelled) for e in events)
    return CancelResponse(
        order_id=order_id,
        seq=sc.seq,
        status="cancelled" if cancelled else "rejected",
        events=[render_event(worker.spec, e) for e in events],
    )


@router.patch("/markets/{symbol}/orders/{order_id}")
async def replace_order(
    request: Request,
    symbol: Symbol,
    order_id: Annotated[int, Path(ge=1, le=MAX_INT64)],
    account: Annotated[int, Query(ge=1, le=MAX_INT64)],
    body: ReplaceRequest,
) -> ReplaceResponse:
    worker = market_or_404(request, symbol)
    try:
        command = body.to_command(worker.spec, order_id, account)
        # An amend that keeps its price (to shrink it, say) is not a new price to check.
        resting = worker.engine.book.orders.get(order_id)
        price = 0 if resting is not None and resting.price == command.price else command.price
        worker.limits.check(command.qty, price, worker.engine.last_trade_price)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    try:
        sc, events = await worker.submit(lambda _seq: command)
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    replaced = any(isinstance(e, OrderReplaced) for e in events)
    return ReplaceResponse(
        order_id=order_id,
        seq=sc.seq,
        status="replaced" if replaced else "rejected",
        events=[render_event(worker.spec, e) for e in events],
    )


@router.get("/markets/{symbol}/depth")
async def depth(
    request: Request, symbol: Symbol, levels: Annotated[int, Query(ge=1, le=1_000)] = 20
) -> DepthResponse:
    worker = market_or_404(request, symbol)
    return render_depth(worker.spec, worker.engine.last_seq, worker.engine.book.depth(levels))


@router.get("/markets/{symbol}/book")
async def book(
    request: Request, symbol: Symbol, limit: Annotated[int, Query(ge=1, le=10_000)] = 1_000
) -> BookResponse:
    """L3: resting orders in priority order, up to ``limit`` per side. Accounts stay private."""
    worker = market_or_404(request, symbol)
    spec, entries = worker.spec, worker.engine.book.entries
    orders = [
        BookOrder(
            order_id=e.order_id, side=e.side, price=spec.price(e.price), quantity=spec.qty(e.qty)
        )
        for side in Side
        for e in itertools.islice(entries(side), limit)
    ]
    return BookResponse(symbol=spec.symbol, seq=worker.engine.last_seq, orders=orders)


@router.get("/markets/{symbol}/trades")
async def trades(
    request: Request, symbol: Symbol, limit: Annotated[int, Query(ge=1, le=1_000)] = 100
) -> TradesResponse:
    """The newest trades since the gateway started, oldest first."""
    worker = market_or_404(request, symbol)
    spec = worker.spec
    return TradesResponse(
        symbol=spec.symbol,
        trades=[
            PublicTrade(
                trade_id=t.trade_id,
                seq=t.seq,
                ts=t.ts,
                price=spec.price(t.price),
                qty=spec.qty(t.qty),
                taker_side=t.taker_side,
            )
            for t in worker.history.recent(limit)
        ],
    )


@router.get("/markets/{symbol}/candles")
async def candles(
    request: Request,
    symbol: Symbol,
    interval: Interval = "1m",
    limit: Annotated[int, Query(ge=1, le=1_000)] = 100,
) -> CandlesResponse:
    """OHLCV since the gateway started, oldest first. Empty intervals are left out."""
    worker = market_or_404(request, symbol)
    spec = worker.spec
    return CandlesResponse(
        symbol=spec.symbol,
        interval=interval,
        candles=[
            CandleView(
                start_ts=c.start,
                open=spec.price(c.open),
                high=spec.price(c.high),
                low=spec.price(c.low),
                close=spec.price(c.close),
                volume=spec.qty(c.volume),
                trades=c.trades,
            )
            for c in worker.history.candles(INTERVAL_MINUTES[interval] * MINUTE_NS, limit)
        ],
    )


@router.websocket("/markets/{symbol}/ws")
async def feed(ws: WebSocket, symbol: str, feed: str = "depth") -> None:
    """Depth snapshot on connect, then trades and depth changes as they happen.

    ``?feed=incremental`` sends changed levels only, numbered by ``feed_seq``.
    """
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    hub = worker.hub
    subscribe = {"depth": hub.subscribe, "incremental": hub.subscribe_incremental}.get(feed)
    if subscribe is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown feed")
        return
    await ws.accept()
    subscriber, snapshot = subscribe(worker.engine)
    try:
        await stream(ws, subscriber, snapshot)
    finally:
        worker.hub.unsubscribe(subscriber)
