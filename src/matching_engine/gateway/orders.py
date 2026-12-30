"""Order entry: place, cancel and amend, one at a time, in batches or by client order id.

A batch is a convenience, not a transaction: each item is its own command with
its own ``seq`` and outcome. They are queued together, so nothing from another
caller lands between them. Validation is all or nothing: one malformed item
and none are sequenced.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Annotated, Literal

import msgspec
from fastapi import APIRouter, HTTPException, Path, Query, Request, status

from matching_engine.domain import (
    MAX_CLIENT_ORDER_ID,
    MAX_INT64,
    AmendStop,
    CancelOrder,
    NewOrder,
    ReduceOrder,
    ReplaceOrder,
    SequencedCommand,
)
from matching_engine.events import (
    Event,
    OrderCancelled,
    OrderReduced,
    OrderRejected,
    OrderReplaced,
    RejectReason,
    StopAmended,
)
from matching_engine.gateway.deps import Symbol, market_or_404
from matching_engine.gateway.schemas import (
    AmendStopRequest,
    AmendStopResponse,
    BatchCancelRequest,
    BatchCancelResponse,
    BatchOrderRequest,
    BatchOrderResponse,
    BatchReplaceRequest,
    BatchReplaceResponse,
    CancelResponse,
    CheckResponse,
    OrderRequest,
    OrderResponse,
    ReduceRequest,
    ReduceResponse,
    ReplaceRequest,
    ReplaceResponse,
    order_outcome,
    render_event,
)
from matching_engine.gateway.worker import Build, MarketUnavailableError, MarketWorker

router = APIRouter()

OrderId = Annotated[int, Path(ge=1, le=MAX_INT64)]
Account = Annotated[int, Query(ge=1, le=MAX_INT64)]
ClientOrderId = Annotated[str, Path(pattern=rf"^[A-Za-z0-9._:-]{{1,{MAX_CLIENT_ORDER_ID}}}$")]


@router.post("/markets/{symbol}/orders")
async def place_order(request: Request, symbol: Symbol, body: OrderRequest) -> OrderResponse:
    return await place(market_or_404(request, symbol), body)


@router.post("/markets/{symbol}/orders/check")
async def check_order(request: Request, symbol: Symbol, body: OrderRequest) -> CheckResponse:
    """Whether the order would be accepted right now. Nothing is placed or logged."""
    worker = market_or_404(request, symbol)
    # the id it would get, so that the check for a used one is as real as the rest
    order = msgspec.structs.replace(_new_command(worker, body), order_id=worker.engine.last_seq + 1)
    reason = worker.engine.check(order, worker.now())
    return CheckResponse(ok=reason is None, reason=reason)


@router.post("/markets/{symbol}/batch/orders")
async def place_orders(
    request: Request, symbol: Symbol, body: BatchOrderRequest
) -> BatchOrderResponse:
    worker = market_or_404(request, symbol)
    templates = [_new_command(worker, item) for item in body.orders]
    _throttle(worker, [t.account for t in templates])
    done = await _submit(worker, [_numbered(t) for t in templates])
    return BatchOrderResponse(
        results=[
            _placed(worker, template, sc, events)
            for template, (sc, events) in zip(templates, done, strict=True)
        ]
    )


@router.patch("/markets/{symbol}/batch/orders")
async def replace_orders(
    request: Request, symbol: Symbol, body: BatchReplaceRequest
) -> BatchReplaceResponse:
    worker = market_or_404(request, symbol)
    commands = [_replace_command(worker, item, item.order_id, item.account) for item in body.orders]
    _throttle(worker, [c.account for c in commands])
    done = await _submit(worker, [_fixed(c) for c in commands])
    return BatchReplaceResponse(
        results=[
            _replaced(worker, command.order_id, sc, events)
            for command, (sc, events) in zip(commands, done, strict=True)
        ]
    )


@router.post("/markets/{symbol}/batch/cancel")
async def cancel_orders(
    request: Request, symbol: Symbol, body: BatchCancelRequest
) -> BatchCancelResponse:
    worker = market_or_404(request, symbol)
    commands = [CancelOrder(item.order_id, item.account) for item in body.orders]
    done = await _submit(worker, [_fixed(c) for c in commands])
    return BatchCancelResponse(
        results=[
            _cancelled(worker, command.order_id, sc, events)
            for command, (sc, events) in zip(commands, done, strict=True)
        ]
    )


@router.post("/markets/{symbol}/orders/{order_id}/reduce")
async def reduce_order(
    request: Request, symbol: Symbol, order_id: OrderId, account: Account, body: ReduceRequest
) -> ReduceResponse:
    """Take a quantity off a resting order. All that is left, or more, cancels it."""
    worker = market_or_404(request, symbol)
    try:
        command = ReduceOrder(order_id, account, worker.spec.to_lots(body.quantity))
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    [(sc, events)] = await _submit(worker, [_fixed(command)])
    outcome: Literal["reduced", "cancelled", "rejected"] = "rejected"
    if isinstance(events[0], OrderReduced):
        outcome = "reduced"
    elif isinstance(events[0], OrderCancelled):
        outcome = "cancelled"
    return ReduceResponse(
        order_id=order_id,
        seq=sc.seq,
        status=outcome,
        events=[render_event(worker.spec, e) for e in events],
    )


@router.patch("/markets/{symbol}/stops/{order_id}")
async def amend_stop(
    request: Request, symbol: Symbol, order_id: OrderId, account: Account, body: AmendStopRequest
) -> AmendStopResponse:
    """Change a parked stop: its trigger, limit price, quantity or trail."""
    worker = market_or_404(request, symbol)
    try:
        command = body.to_command(worker.spec, order_id, account)
        parked = worker.engine.stops.get(order_id)
        trigger = command.stop_price or (parked.stop_price if parked else 0)
        worker.limits.check(command.qty, command.price, trigger or worker.engine.last_trade_price)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    _throttle(worker, [account])
    [(sc, events)] = await _submit(worker, [_fixed(command)])
    return AmendStopResponse(
        order_id=order_id,
        seq=sc.seq,
        status="amended" if isinstance(events[0], StopAmended) else "rejected",
        events=[render_event(worker.spec, e) for e in events],
    )


@router.delete("/markets/{symbol}/orders/{order_id}")
async def cancel_order(
    request: Request, symbol: Symbol, order_id: OrderId, account: Account
) -> CancelResponse:
    return await cancel(market_or_404(request, symbol), order_id, account)


@router.patch("/markets/{symbol}/orders/{order_id}")
async def replace_order(
    request: Request, symbol: Symbol, order_id: OrderId, account: Account, body: ReplaceRequest
) -> ReplaceResponse:
    return await amend(market_or_404(request, symbol), order_id, account, body)


@router.delete("/markets/{symbol}/client-orders/{client_order_id}")
async def cancel_by_client_id(
    request: Request, symbol: Symbol, client_order_id: ClientOrderId, account: Account
) -> CancelResponse:
    worker = market_or_404(request, symbol)
    return await cancel(worker, order_id_of(worker, account, client_order_id), account)


@router.patch("/markets/{symbol}/client-orders/{client_order_id}")
async def replace_by_client_id(
    request: Request,
    symbol: Symbol,
    client_order_id: ClientOrderId,
    account: Account,
    body: ReplaceRequest,
) -> ReplaceResponse:
    worker = market_or_404(request, symbol)
    return await amend(worker, order_id_of(worker, account, client_order_id), account, body)


def order_id_of(worker: MarketWorker, account: int, client_order_id: str) -> int:
    known = worker.engine.client_orders.get((account, client_order_id))
    if known is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no client order id {client_order_id} for this account"
        )
    return known.order.order_id


async def _submit(
    worker: MarketWorker, builds: list[Build]
) -> list[tuple[SequencedCommand, list[Event]]]:
    try:
        return await worker.submit_many(builds)
    except MarketUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


def _throttle(worker: MarketWorker, accounts: list[int]) -> None:
    """Count new orders and amends against their accounts' rate; 429 if one is over it."""
    if worker.rate is None:
        return
    counted: list[tuple[int, int]] = []
    for account, commands in Counter(accounts).items():
        wait = worker.rate.wait(account, commands)
        if wait:
            for paid in counted:  # none of the batch is placed, so nobody pays for it
                worker.rate.refund(*paid)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"account {account} is over its rate limit",
                headers={"Retry-After": str(math.ceil(wait))},
            )
        counted.append((account, commands))


def _numbered(template: NewOrder) -> Build:
    # The order id is the sequence number, assigned inside the worker.
    return lambda seq: msgspec.structs.replace(template, order_id=seq)


def _fixed(command: ReplaceOrder | CancelOrder | ReduceOrder | AmendStop) -> Build:
    return lambda _seq: command


def _new_command(worker: MarketWorker, body: OrderRequest) -> NewOrder:
    """Validate one new order; 422 before anything is sequenced."""
    try:
        template = body.to_command(worker.spec, order_id=0, now=worker.now())
        # A retry must get its first answer, even if the price has since moved away.
        known = worker.engine.client_orders.get((template.account, template.client_order_id))
        if known is None or not _is_retry(known.order, template):
            reference = template.stop_price or worker.engine.last_trade_price
            worker.limits.check(template.qty, template.price, reference)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return template


def _replace_command(
    worker: MarketWorker, body: ReplaceRequest, order_id: int, account: int
) -> ReplaceOrder:
    try:
        command = body.to_command(worker.spec, order_id, account)
        # An amend that keeps its price (to shrink it, say) is not a new price to check.
        resting = worker.engine.book.orders.get(order_id)
        price = 0 if resting is not None and resting.price == command.price else command.price
        worker.limits.check(command.qty, price, worker.engine.last_trade_price)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return command


def _placed(
    worker: MarketWorker, template: NewOrder, sc: SequencedCommand, events: list[Event]
) -> OrderResponse:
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


async def place(worker: MarketWorker, body: OrderRequest) -> OrderResponse:
    template = _new_command(worker, body)
    _throttle(worker, [template.account])
    [(sc, events)] = await _submit(worker, [_numbered(template)])
    return _placed(worker, template, sc, events)


async def cancel(worker: MarketWorker, order_id: int, account: int) -> CancelResponse:
    [(sc, events)] = await _submit(worker, [_fixed(CancelOrder(order_id, account))])
    return _cancelled(worker, order_id, sc, events)


def _cancelled(
    worker: MarketWorker, order_id: int, sc: SequencedCommand, events: list[Event]
) -> CancelResponse:
    cancelled = any(isinstance(e, OrderCancelled) for e in events)
    return CancelResponse(
        order_id=order_id,
        seq=sc.seq,
        status="cancelled" if cancelled else "rejected",
        events=[render_event(worker.spec, e) for e in events],
    )


async def amend(
    worker: MarketWorker, order_id: int, account: int, body: ReplaceRequest
) -> ReplaceResponse:
    command = _replace_command(worker, body, order_id, account)
    _throttle(worker, [account])
    [(sc, events)] = await _submit(worker, [_fixed(command)])
    return _replaced(worker, order_id, sc, events)


def _replaced(
    worker: MarketWorker, order_id: int, sc: SequencedCommand, events: list[Event]
) -> ReplaceResponse:
    replaced = any(isinstance(e, OrderReplaced) for e in events)
    return ReplaceResponse(
        order_id=order_id,
        seq=sc.seq,
        status="replaced" if replaced else "rejected",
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
