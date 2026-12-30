"""FastAPI application: REST order entry, book views and a WebSocket feed per market."""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path as FilePath
from typing import Annotated

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response, WebSocket, status

from matching_engine import __version__
from matching_engine.auction import clearing
from matching_engine.domain import Side
from matching_engine.gateway import accounts, admin, metrics, orders, session
from matching_engine.gateway.config import Settings
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.history import MINUTE_NS, MINUTES_KEPT, TradeHistory
from matching_engine.gateway.limits import Limits, market_limits
from matching_engine.gateway.marketdata import MarketDataHub
from matching_engine.gateway.schemas import (
    INTERVAL_MINUTES,
    AuctionResponse,
    BookOrder,
    BookResponse,
    CandlesResponse,
    CandleView,
    DepthResponse,
    EstimateResponse,
    Interval,
    MarketInfo,
    PublicTrade,
    TickerResponse,
    TradesResponse,
    render_depth,
)
from matching_engine.gateway.worker import MarketWorker
from matching_engine.journal import Journal, read_history
from matching_engine.market import MarketSpec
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
            await stop_markets(workers)

    app = FastAPI(
        title="Matching Engine Gateway",
        version=__version__,
        summary="Price-time priority order entry and market data.",
        lifespan=lifespan,
    )
    app.include_router(router)
    app.include_router(orders.router)
    app.include_router(session.router)
    if settings.account_api:
        app.include_router(accounts.router)
    if settings.admin_token:
        app.state.admin_token = settings.admin_token
        app.include_router(admin.router)
        app.include_router(admin.sockets)
    return app


async def stop_markets(workers: dict[str, MarketWorker]) -> None:
    """Stop every market, even if one of them fails to: each has its own log to finish."""
    results = await asyncio.gather(*(w.stop() for w in workers.values()), return_exceptions=True)
    for symbol, result in zip(workers, results, strict=True):
        if isinstance(result, BaseException):
            log.error("market %s did not stop cleanly: %r", symbol, result)
    failures = [r for r in results if isinstance(r, BaseException)]
    if failures:
        raise failures[0]


def open_markets(settings: Settings) -> dict[str, MarketWorker]:
    """Recover every configured market from its own directory, or none of them."""
    limits = market_limits(settings)  # before any market is opened, so a bad limit is clean
    journals = {
        spec.symbol: Journal(
            settings.data_dir / spec.symbol,
            fsync=settings.fsync,
            # as far back as the candles go, or there is nothing to rebuild them from
            history_seconds=MINUTES_KEPT * 60 if settings.rebuild_history else 0,
            archive=settings.archive_dir / spec.symbol if settings.archive_dir else None,
        )
        for spec in settings.markets
    }
    try:
        return {
            spec.symbol: _open_market(settings, spec, journals[spec.symbol], limits[spec.symbol])
            for spec in settings.markets
        }
    except BaseException:
        for journal in journals.values():
            journal.unlock()
        raise


def _open_market(
    settings: Settings, spec: MarketSpec, journal: Journal, limits: Limits
) -> MarketWorker:
    journal.lock()
    engine, report = journal.recover()
    hub = MarketDataHub(
        spec, depth_levels=settings.depth_levels, subscriber_queue=settings.subscriber_queue
    )
    worker = MarketWorker(
        spec,
        journal,
        engine,
        report,
        hub,
        batch_max=settings.batch_max,
        queue_max=settings.queue_max,
        snapshot_every=settings.snapshot_every,
        track_closed=settings.account_api,
        limits=limits,
        rate_limit=settings.rate_limit,
    )
    if settings.rebuild_history:
        rebuild_history(worker.history, journal.root)
    return worker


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
    request: Request,
    symbol: Symbol,
    levels: Annotated[int, Query(ge=1, le=1_000)] = 20,
    group: Annotated[Decimal | None, Query(description="Price step to group levels by")] = None,
) -> DepthResponse:
    worker = market_or_404(request, symbol)
    book = worker.engine.book
    try:
        step = 1 if group is None else worker.spec.to_ticks(group)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    view = book.depth(levels) if step == 1 else book.grouped_depth(step, levels)
    return render_depth(worker.spec, worker.engine.last_seq, view)


@router.get("/markets/{symbol}/auction")
async def auction(request: Request, symbol: Symbol) -> AuctionResponse:
    worker = market_or_404(request, symbol)
    spec, engine = worker.spec, worker.engine
    found = clearing(engine.book, engine.last_trade_price) if engine.book.crossed() else None
    left = found.imbalance if found else 0
    return AuctionResponse(
        symbol=spec.symbol,
        seq=engine.last_seq,
        mode=engine.mode,
        reopens_at=(engine.controls.reopen_at or None) if engine.controls else None,
        indicative_price=spec.price(found.price) if found else None,
        indicative_volume=spec.qty(found.volume if found else 0),
        imbalance_side=None if not left else Side.BUY if left > 0 else Side.SELL,
        imbalance=spec.qty(abs(left)),
    )


_AVERAGE = Context(prec=28, rounding=ROUND_HALF_EVEN)


@router.get("/markets/{symbol}/estimate")
async def estimate(
    request: Request, symbol: Symbol, side: Side, quantity: Decimal
) -> EstimateResponse:
    """Price a market order of this size against the visible book, without placing it."""
    worker = market_or_404(request, symbol)
    spec, engine = worker.spec, worker.engine
    try:
        wanted = spec.to_lots(quantity)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    left, value, worst = wanted, 0, 0
    for level in engine.book.opposite(side):
        take = min(left, level.qty)
        left, value, worst = left - take, value + take * level.price, level.price
        if not left:
            break
    filled = wanted - left
    average = _AVERAGE.divide(value * spec.tick_size, Decimal(filled)) if filled else None
    return EstimateResponse(
        symbol=spec.symbol,
        seq=engine.last_seq,
        side=side,
        filled_quantity=spec.qty(filled),
        complete=not left,
        average_price=None if average is None else f"{average:f}",
        worst_price=spec.price(worst) if filled else None,
        notional=f"{value * spec.tick_size * spec.lot_size:f}",
    )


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
    request: Request,
    symbol: Symbol,
    limit: Annotated[int, Query(ge=1, le=1_000)] = 100,
    after: Annotated[int | None, Query(ge=0)] = None,
    before: Annotated[int | None, Query(ge=1)] = None,
) -> TradesResponse:
    """The newest trades since the gateway started, oldest first.

    ``after`` and ``before`` (trade ids, excluded) page through the ones kept.
    """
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
            for t in worker.history.recent(limit, after, before)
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
    start: Annotated[int, Query(ge=0)] = 0,
    end: Annotated[int | None, Query(ge=1)] = None,
) -> CandlesResponse:
    """OHLCV since the gateway started, oldest first. Empty intervals are left out.

    ``start`` (included) and ``end`` (excluded) bound the candles' start times, in
    nanoseconds; if more than ``limit`` match, the newest are returned.
    """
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
            for c in worker.history.candles(
                INTERVAL_MINUTES[interval] * MINUTE_NS, limit, start, end
            )
        ],
    )


@router.websocket("/markets/{symbol}/ws")
async def feed(ws: WebSocket, symbol: str, feed: str = "depth") -> None:
    """Depth snapshot on connect, then trades and depth changes as they happen.

    ``?feed=incremental`` sends changed levels only, numbered by ``feed_seq``.
    ``?feed=orders`` (L3) sends every order, then each change to one.
    ``?feed=trades`` sends trades only, ``?feed=bbo`` the best bid and ask only.
    """
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    hub = worker.hub
    subscribe = {
        "depth": hub.subscribe,
        "incremental": hub.subscribe_incremental,
        "orders": hub.subscribe_l3,
        "trades": hub.subscribe_trades,
        "bbo": hub.subscribe_bbo,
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
