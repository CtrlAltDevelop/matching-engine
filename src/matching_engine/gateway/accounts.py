"""Per-account routes, mounted only when ``ME_ACCOUNT_API`` is set.

The gateway has no authentication: the account in the path or query is taken
on trust. Enable these only behind something that authenticates the caller and
checks which account they may see or act on.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, WebSocket

from matching_engine.domain import MAX_INT64
from matching_engine.gateway.deps import socket_market, stream

router = APIRouter()


@router.websocket("/markets/{symbol}/accounts/{account}/ws")
async def account_feed(
    ws: WebSocket, symbol: str, account: Annotated[int, Path(ge=1, le=MAX_INT64)]
) -> None:
    """One account's fills and triggered stops, live only: nothing is replayed."""
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    await ws.accept()
    subscriber, hello = worker.hub.subscribe_account(account, worker.engine)
    try:
        await stream(ws, subscriber, hello)
    finally:
        worker.hub.unsubscribe(subscriber)
