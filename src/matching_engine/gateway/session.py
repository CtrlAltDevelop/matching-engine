"""Order entry over one WebSocket: no HTTP round trip per command.

Each message is one command with an ``id`` of the client's choosing, and each
gets one reply carrying it. Commands are sequenced in the order they are sent;
replies come as each is done, so a client can send without waiting. The rules,
checks and results are those of the REST routes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Annotated, Any, Literal

import msgspec
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from matching_engine.domain import MAX_INT64
from matching_engine.gateway import orders
from matching_engine.gateway.deps import socket_market
from matching_engine.gateway.schemas import OrderRequest, ReplaceRequest
from matching_engine.gateway.worker import MarketWorker

log = logging.getLogger(__name__)

router = APIRouter()

MAX_IN_FLIGHT = 100  # unanswered commands per socket; further messages wait

_Id = Annotated[int, Field(ge=1, le=MAX_INT64)]


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | str | None = None


class Place(_Message):
    op: Literal["place"]
    order: OrderRequest


class Cancel(_Message):
    op: Literal["cancel"]
    order_id: _Id
    account: _Id


class Amend(_Message, ReplaceRequest):
    op: Literal["amend"]
    order_id: _Id
    account: _Id


_MESSAGE: TypeAdapter[Place | Cancel | Amend] = TypeAdapter(
    Annotated[Place | Cancel | Amend, Field(discriminator="op")]
)


@router.websocket("/markets/{symbol}/orders/ws")
async def order_entry(ws: WebSocket, symbol: str) -> None:
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    await ws.accept()
    slots = asyncio.Semaphore(MAX_IN_FLIGHT)
    sending = asyncio.Lock()
    running: set[asyncio.Task[None]] = set()

    async def answer(text: str) -> None:
        try:
            reply = await _handle(worker, text)
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):  # the client has left
                async with sending:
                    await ws.send_text(msgspec.json.encode(reply).decode())
        finally:
            slots.release()

    try:
        while True:
            await slots.acquire()
            # Tasks start in creation order and queue their command before they first wait.
            task = asyncio.create_task(answer(await ws.receive_text()))
            running.add(task)
            task.add_done_callback(running.discard)
    except WebSocketDisconnect:
        pass
    except KeyError:
        await ws.close(code=status.WS_1003_UNSUPPORTED_DATA, reason="text messages only")
    finally:
        if running:  # what was sent before the client left still counts
            await asyncio.wait(running)


async def _handle(worker: MarketWorker, text: str) -> dict[str, Any]:
    try:
        message = _MESSAGE.validate_json(text)
    except ValidationError as exc:
        problems = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors(include_url=False)]
        return {"id": _id_of(text), "status": 422, "error": problems}
    try:
        if isinstance(message, Place):
            result: BaseModel = await orders.place(worker, message.order)
        elif isinstance(message, Cancel):
            result = await orders.cancel(worker, message.order_id, message.account)
        else:
            result = await orders.amend(worker, message.order_id, message.account, message)
    except HTTPException as exc:
        return {"id": message.id, "status": exc.status_code, "error": exc.detail}
    except Exception:  # REST answers 500; without a reply the client would wait for ever
        log.exception("order socket: %s failed", message.op)
        return {"id": message.id, "status": 500, "error": "internal error"}
    return {"id": message.id, "status": 200, "result": result.model_dump(mode="json")}


def _id_of(text: str) -> int | str | None:
    """The id of a message that is otherwise invalid, so the client can match the error."""
    try:
        found = msgspec.json.decode(text)["id"]
    except (msgspec.DecodeError, KeyError, TypeError, IndexError):
        return None
    return found if isinstance(found, int | str) else None
