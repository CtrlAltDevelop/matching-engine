"""Operator routes, mounted only when ``ME_ADMIN_TOKEN`` is set.

One shared secret, sent as ``Authorization: Bearer <token>``. It is not a user
system, and the gateway has no TLS: terminate it at a proxy.
"""

from __future__ import annotations

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, WebSocket, status
from pydantic import BaseModel, ConfigDict, Field

from matching_engine.domain import (
    MAX_INT64,
    BlockAccount,
    CancelMarket,
    Command,
    MarketMode,
    MarketRules,
    SequencedCommand,
    SetMode,
    SetRules,
)
from matching_engine.events import Event, OrderCancelled, OrderRejected
from matching_engine.gateway.deps import Symbol, market_or_404, socket_market, stream
from matching_engine.gateway.schemas import MAX_SECONDS, SECOND_NS, RulesModel, render_rules
from matching_engine.gateway.worker import MarketUnavailableError, MarketWorker


def _is_admin(token: str, authorization: str) -> bool:
    return hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode())


def require_admin(request: Request, authorization: Annotated[str, Header()] = "") -> None:
    if not _is_admin(request.app.state.admin_token, authorization):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "a valid admin token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
sockets = APIRouter(prefix="/admin")  # a dependency cannot answer 401 on a WebSocket

Account = Annotated[int, Path(ge=1, le=MAX_INT64)]


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: MarketMode
    reopen_after: int | None = Field(
        default=None, ge=1, le=MAX_SECONDS, description="Reopen by itself after this many seconds"
    )


class ModeResponse(BaseModel):
    symbol: str
    mode: MarketMode
    seq: int


class PurgeResponse(BaseModel):
    symbol: str
    seq: int
    cancelled: int


class BlockResponse(BaseModel):
    symbol: str
    account: int
    blocked: bool
    seq: int
    cancelled: list[int]


class ControlsResponse(BaseModel):
    symbol: str
    mode: MarketMode
    reopens_at: int | None  # nanoseconds since the epoch
    rules: dict[str, Any]  # only those in force
    blocked_accounts: list[int]


async def _run(worker: MarketWorker, command: Command) -> tuple[SequencedCommand, list[Event]]:
    try:
        return await worker.submit(lambda _seq: command)
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


@router.post("/markets/{symbol}/mode")
async def set_mode(request: Request, symbol: Symbol, body: ModeRequest) -> ModeResponse:
    """Open, cancel-only, halt or auction one market. Applies to commands sequenced after it."""
    worker = market_or_404(request, symbol)
    until = 0
    if body.reopen_after is not None:
        if body.mode is MarketMode.OPEN:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "an open market has nothing to reopen"
            )
        until = worker.now() + body.reopen_after * SECOND_NS
    sc, events = await _run(worker, SetMode(body.mode, until, hold_stops=True))
    if isinstance(events[0], OrderRejected):  # queued for longer than it was set for
        raise HTTPException(status.HTTP_409_CONFLICT, "the reopening time had already passed")
    return ModeResponse(symbol=worker.spec.symbol, mode=body.mode, seq=sc.seq)


@router.delete("/markets/{symbol}/orders")
async def purge(request: Request, symbol: Symbol) -> PurgeResponse:
    """Cancel every order of every account, parked stops included, in any mode."""
    worker = market_or_404(request, symbol)
    sc, events = await _run(worker, CancelMarket())
    return PurgeResponse(symbol=worker.spec.symbol, seq=sc.seq, cancelled=len(events))


@router.get("/markets/{symbol}/controls")
async def controls(request: Request, symbol: Symbol) -> ControlsResponse:
    worker = market_or_404(request, symbol)
    engine = worker.engine
    current = engine.controls
    return ControlsResponse(
        symbol=worker.spec.symbol,
        mode=engine.mode,
        reopens_at=(current.reopen_at or None) if current else None,
        rules=render_rules(worker.spec, current.rules if current else MarketRules()),
        blocked_accounts=list(current.blocked) if current else [],
    )


@router.put("/markets/{symbol}/rules")
async def set_rules(request: Request, symbol: Symbol, body: RulesModel) -> ControlsResponse:
    """Replace the market's rules. An empty body turns them all off."""
    worker = market_or_404(request, symbol)
    try:
        rules = body.to_rules(worker.spec)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    await _run(worker, SetRules(rules))
    return await controls(request, symbol)


@router.put("/markets/{symbol}/blocks/{account}")
async def block(request: Request, symbol: Symbol, account: Account) -> BlockResponse:
    """Cancel all the account has open and refuse its new orders and amends."""
    return await _block(market_or_404(request, symbol), account, blocked=True)


@router.delete("/markets/{symbol}/blocks/{account}")
async def unblock(request: Request, symbol: Symbol, account: Account) -> BlockResponse:
    return await _block(market_or_404(request, symbol), account, blocked=False)


async def _block(worker: MarketWorker, account: int, *, blocked: bool) -> BlockResponse:
    sc, events = await _run(worker, BlockAccount(account, blocked))
    return BlockResponse(
        symbol=worker.spec.symbol,
        account=account,
        blocked=blocked,
        seq=sc.seq,
        cancelled=[e.order_id for e in events if isinstance(e, OrderCancelled)],
    )


@sockets.websocket("/markets/{symbol}/events")
async def event_feed(ws: WebSocket, symbol: str) -> None:
    """Drop copy: every event of the market, accounts included, in order. Live only."""
    if not _is_admin(ws.app.state.admin_token, ws.headers.get("authorization", "")):
        await ws.close(code=status.WS_1008_POLICY_VIOLATION, reason="admin token required")
        return
    worker = await socket_market(ws, symbol)
    if worker is None:
        return
    await ws.accept()
    subscriber, hello = worker.hub.subscribe_events(worker.engine)
    try:
        await stream(ws, subscriber, hello)
    finally:
        worker.hub.unsubscribe(subscriber)
