"""FastAPI application: REST order entry, book views and a WebSocket feed per market."""

from __future__ import annotations

import itertools
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path as FilePath
from typing import Annotated

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response, WebSocket, status

from matching_engine import __version__
from matching_engine.domain import Side
from matching_engine.gateway import accounts, admin, metrics, orders
from matching_engine.gateway.config import Settings
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.history import MINUTE_NS, MINUTES_KEPT, TradeHistory
from matching_engine.gateway.limits import market_limits
from matching_engine.gateway.marketdata import MarketDataHub
from matching_engine.gateway.schemas import (
    INTERVAL_MINUTES,
    BookOrder,
    BookResponse,
    CandlesResponse,
    CandleView,
    DepthResponse,
    Interval,
    MarketInfo,
    PublicTrade,
    TickerResponse,
    TradesResponse,
    render_depth,
)
from matching_engine.gateway.worker import MarketWorker
from matching_engine.journal import Journal, read_history
from matching_engine.snapshot import SnapshotError
from matching_engine.wal import WalCorruptionError

log = logging.getLogger(__name__)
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
    app.include_router(orders.router)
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
        journal = Journal(
            settings.data_dir / spec.symbol,
            fsync=settings.fsync,
            # as far back as the candles go, or there is nothing to rebuild them from
            history_seconds=MINUTES_KEPT * 60 if settings.rebuild_history else 0,
        )
        engine, report = journal.recover()
        hub = MarketDataHub(
            spec, depth_levels=settings.depth_levels, subscriber_queue=settings.subscriber_queue
        )
        worker = workers[spec.symbol] = MarketWorker(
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
        if settings.rebuild_history:
            rebuild_history(worker.history, journal.root)
    return workers


def rebuild_history(history: TradeHistory, root: FilePath) -> None:
    """Refill trades and candles from what is left of the WAL.

    History is a convenience: a log that cannot be replayed for it is reported
    and the market opens anyway.
    """
    try:
        for _, events in read_history(root, events=True):
            history.record(events or ())
    except FileNotFoundError:
        pass  # a new market has no log yet
    except (OSError, WalCorruptionError, SnapshotError) as exc:
        log.warning("could not rebuild history for %s: %s", root.name, exc)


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


@router.get("/markets/{symbol}/ticker")
async def ticker(request: Request, symbol: Symbol) -> TickerResponse:
    worker = market_or_404(request, symbol)
    spec, engine = worker.spec, worker.engine
    bid, ask = engine.book.best_bid(), engine.book.best_ask()
    last = engine.last_trade_price
    day = worker.history.day(worker.now())
    out = TickerResponse(
        symbol=spec.symbol,
        last_price=spec.price(last) if last else None,
        best_bid=None if bid is None else spec.price(bid),
        best_ask=None if ask is None else spec.price(ask),
        volume=spec.qty(day.volume if day else 0),
        trades=day.trades if day else 0,
    )
    if day is None:
        return out
    change = day.close - day.open
    percent = (Decimal(change * 100) / day.open).quantize(Decimal("0.01"))
    return out.model_copy(
        update={
            "open": spec.price(day.open),
            "high": spec.price(day.high),
            "low": spec.price(day.low),
            "price_change": spec.price(change),
            "price_change_percent": str(percent),
        }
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
    ``?feed=orders`` (L3) sends every order, then each change to one.
    """
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    hub = worker.hub
    subscribe = {
        "depth": hub.subscribe,
        "incremental": hub.subscribe_incremental,
        "orders": hub.subscribe_l3,
    }.get(feed)
    if subscribe is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown feed")
        return
    await ws.accept()
    subscriber, snapshot = subscribe(worker.engine)
    try:
        await stream(ws, subscriber, snapshot)
    finally:
        worker.hub.unsubscribe(subscriber)
