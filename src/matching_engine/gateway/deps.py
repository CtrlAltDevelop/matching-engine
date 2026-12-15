"""What the route modules share: market lookup and the WebSocket send loop."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import HTTPException, Path, Request, WebSocket, status

from matching_engine.gateway.marketdata import Subscriber
from matching_engine.gateway.worker import MarketWorker

Symbol = Annotated[str, Path(description="Market symbol, e.g. BTC-USDT")]


def market_or_404(request: Request, symbol: str) -> MarketWorker:
    worker: MarketWorker | None = request.app.state.workers.get(symbol)
    if worker is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown market {symbol}")
    return worker


async def socket_market(ws: WebSocket, symbol: str) -> MarketWorker | None:
    """Like :func:`market_or_404`, for a socket: close it and return ``None``."""
    worker: MarketWorker | None = ws.app.state.workers.get(symbol)
    if worker is None:
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason=f"unknown market {symbol}")
    return worker


async def stream(ws: WebSocket, subscriber: Subscriber, first: str) -> None:
    """Send ``first``, then everything queued for ``subscriber``, until either side stops."""
    await ws.send_text(first)
    tasks = {
        asyncio.create_task(_pump(ws, subscriber)),
        asyncio.create_task(_wait_for_disconnect(ws)),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Runs on shutdown cancellation too, so neither task outlives the socket.
        for task in tasks:
            if not task.cancel():  # already finished: reap a dead socket's send error
                task.exception()


async def _pump(ws: WebSocket, subscriber: Subscriber) -> None:
    while (message := await subscriber.queue.get()) is not None:
        await ws.send_text(message)
    # The hub dropped us for falling behind: say so, and let the client resync.
    await ws.close(code=status.WS_1013_TRY_AGAIN_LATER, reason="subscriber too slow")


async def _wait_for_disconnect(ws: WebSocket) -> None:
    """The feed is one-way; anything the client sends is ignored until it leaves."""
    while (await ws.receive())["type"] != "websocket.disconnect":
        pass
