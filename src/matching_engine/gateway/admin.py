"""Operator routes, mounted only when ``ME_ADMIN_TOKEN`` is set.

One shared secret, sent as ``Authorization: Bearer <token>``. It is not a user
system, and the gateway has no TLS: terminate it at a proxy.
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from matching_engine.domain import MarketMode, SetMode
from matching_engine.gateway.deps import Symbol, market_or_404
from matching_engine.gateway.worker import MarketUnavailableError


def require_admin(request: Request, authorization: Annotated[str, Header()] = "") -> None:
    expected = f"Bearer {request.app.state.admin_token}"
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "a valid admin token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: MarketMode


class ModeResponse(BaseModel):
    symbol: str
    mode: MarketMode
    seq: int


@router.post("/markets/{symbol}/mode")
async def set_mode(request: Request, symbol: Symbol, body: ModeRequest) -> ModeResponse:
    """Open, cancel-only or halt one market. Applies to commands sequenced after it."""
    worker = market_or_404(request, symbol)
    try:
        sc, _ = await worker.submit(lambda _seq: SetMode(body.mode))
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return ModeResponse(symbol=worker.spec.symbol, mode=body.mode, seq=sc.seq)
