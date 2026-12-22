"""Wire formats: request validation and rendering integers back into decimals.

Prices and quantities cross the wire as decimal *strings* in both directions.
JSON numbers are binary floats in most client libraries, and a price that
arrives as ``0.30000000000000004`` is exactly the bug integer ticks exist to
prevent.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

import msgspec
from pydantic import BaseModel, ConfigDict, Field

from matching_engine.book import Depth
from matching_engine.domain import (
    MAX_CLIENT_ORDER_ID,
    MAX_INT64,
    OPTIONAL_FIELDS,
    MarketMode,
    NewOrder,
    OrderType,
    ReplaceOrder,
    SelfTradePrevention,
    Side,
    TimeInForce,
)
from matching_engine.events import Event, OrderCancelled, OrderRejected, OrderTriggered, Trade
from matching_engine.market import MarketSpec

_PRICE_FIELDS = frozenset({"price", "stop_price", "trail"})
_QTY_FIELDS = frozenset({"qty", "display_qty", "remaining", "maker_remaining", "taker_remaining"})

OrderStatus = Literal["resting", "pending", "partially_filled", "filled", "cancelled", "rejected"]


class OrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: int = Field(ge=1, le=MAX_INT64)
    side: Side
    type: OrderType = OrderType.LIMIT
    price: Decimal | None = Field(default=None, description="Required for limit orders")
    quantity: Decimal
    time_in_force: TimeInForce | None = Field(
        default=None, description="Defaults to gtc for limit orders and ioc for market orders"
    )
    post_only: bool = False
    self_trade_prevention: SelfTradePrevention = SelfTradePrevention.CANCEL_TAKER
    stop_price: Decimal | None = Field(
        default=None, description="Makes this a stop order, triggered by the last trade price"
    )
    display_quantity: Decimal | None = Field(
        default=None, description="Makes this an iceberg: only this much shows at a time"
    )
    expire_at: int | None = Field(
        default=None,
        ge=1,
        le=MAX_INT64,
        description="Good till date: nanoseconds since the epoch",
    )
    trail_offset: Decimal | None = Field(
        default=None,
        description="Makes this a trailing stop this far behind the last trade price",
    )

    client_order_id: str | None = Field(
        default=None,
        pattern=rf"^[A-Za-z0-9._:-]{{1,{MAX_CLIENT_ORDER_ID}}}$",
        description="Idempotency key: resending the same order returns the first answer",
    )

    def to_command(self, spec: MarketSpec, order_id: int) -> NewOrder:
        """Convert to engine units. Raises ``ValueError`` for off-grid or missing values."""
        if self.type is OrderType.LIMIT:
            if self.price is None:
                raise ValueError("a limit order needs a price")
            price = spec.to_ticks(self.price)
            tif = self.time_in_force or TimeInForce.GTC
        else:
            if self.price is not None:
                raise ValueError("a market order takes no price")
            price = 0
            tif = self.time_in_force or TimeInForce.IOC
        return NewOrder(
            order_id,
            self.account,
            self.side,
            price,
            spec.to_lots(self.quantity),
            self.type,
            tif,
            self.post_only,
            self.self_trade_prevention,
            0 if self.stop_price is None else spec.to_ticks(self.stop_price),
            self.client_order_id or "",
            0 if self.display_quantity is None else spec.to_lots(self.display_quantity),
            self.expire_at or 0,
            0 if self.trail_offset is None else spec.to_ticks(self.trail_offset),
        )


class ReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: Decimal
    quantity: Decimal = Field(description="New total remaining quantity")

    def to_command(self, spec: MarketSpec, order_id: int, account: int) -> ReplaceOrder:
        """Convert to engine units. Raises ``ValueError`` for off-grid values."""
        return ReplaceOrder(
            order_id, account, spec.to_ticks(self.price), spec.to_lots(self.quantity)
        )


MAX_BATCH = 100


class BatchOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: list[OrderRequest] = Field(min_length=1, max_length=MAX_BATCH)


class BatchReplaceItem(ReplaceRequest):
    order_id: int = Field(ge=1, le=MAX_INT64)
    account: int = Field(ge=1, le=MAX_INT64)


class BatchReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: list[BatchReplaceItem] = Field(min_length=1, max_length=MAX_BATCH)


class ReplaceResponse(BaseModel):
    order_id: int
    seq: int
    status: Literal["replaced", "rejected"]
    events: list[dict[str, Any]]


class OrderResponse(BaseModel):
    order_id: int
    seq: int
    status: OrderStatus
    filled_quantity: str
    events: list[dict[str, Any]]
    duplicate: bool = False  # this answers an earlier order with the same client_order_id


class BatchOrderResponse(BaseModel):
    results: list[OrderResponse]  # in request order


class BatchReplaceResponse(BaseModel):
    results: list[ReplaceResponse]  # in request order


class CancelResponse(BaseModel):
    order_id: int
    seq: int
    status: Literal["cancelled", "rejected"]
    events: list[dict[str, Any]]


class OrderState(BaseModel):
    order_id: int
    status: Literal["resting", "pending", "filled", "cancelled", "rejected"]
    side: Side | None = None  # side and prices are only known while the order is open
    price: str | None = None
    stop_price: str | None = None
    quantity: str  # open quantity; for a closed order, what was left unfilled


class OpenOrdersResponse(BaseModel):
    symbol: str
    seq: int
    orders: list[OrderState]


class MassCancelResponse(BaseModel):
    seq: int
    cancelled: list[int]
    events: list[dict[str, Any]]


class PublicTrade(BaseModel):
    trade_id: int
    seq: int
    ts: int
    price: str
    qty: str
    taker_side: Side


class TradesResponse(BaseModel):
    symbol: str
    trades: list[PublicTrade]


Interval = Literal["1m", "5m", "15m", "1h", "4h", "1d"]
INTERVAL_MINUTES: dict[Interval, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "1h": 60,
    "4h": 240,
    "1d": 1440,
}


class CandleView(BaseModel):
    start_ts: int
    open: str
    high: str
    low: str
    close: str
    volume: str
    trades: int


class CandlesResponse(BaseModel):
    symbol: str
    interval: Interval
    candles: list[CandleView]


class MarketInfo(BaseModel):
    symbol: str
    tick_size: str
    lot_size: str
    last_seq: int
    best_bid: str | None
    best_ask: str | None
    mode: MarketMode


class TickerResponse(BaseModel):
    """The last 24 hours, to the minute, since this gateway has history for them."""

    symbol: str
    last_price: str | None  # the engine's last trade, however old
    best_bid: str | None
    best_ask: str | None
    open: str | None = None  # this and the rest: None if nothing traded in the window
    high: str | None = None
    low: str | None = None
    price_change: str | None = None
    price_change_percent: str | None = None
    volume: str
    trades: int


class DepthResponse(BaseModel):
    symbol: str
    seq: int
    bids: list[tuple[str, str, int]]
    asks: list[tuple[str, str, int]]


class BookOrder(BaseModel):
    order_id: int
    side: Side
    price: str
    quantity: str


class BookResponse(BaseModel):
    symbol: str
    seq: int
    orders: list[BookOrder]


def render_event(spec: MarketSpec, event: Event) -> dict[str, Any]:
    """An event as a JSON-ready dict, integers converted back to decimal strings."""
    out: dict[str, Any] = {"type": type(event).__struct_config__.tag}
    for name, value in msgspec.structs.asdict(event).items():
        if not value and (name == "stop_price" or name in OPTIONAL_FIELDS):
            continue  # not that kind of order: keep the event shape unchanged
        if name in _PRICE_FIELDS:
            out[name] = spec.price(value) if value else None  # 0 is a market order: no price
        elif name in _QTY_FIELDS:
            out[name] = spec.qty(value)
        else:
            out[name] = value
    return out


def render_depth(spec: MarketSpec, seq: int, depth: Depth) -> DepthResponse:
    def side(levels: list[Any]) -> list[tuple[str, str, int]]:
        return [(spec.price(lvl.price), spec.qty(lvl.qty), lvl.orders) for lvl in levels]

    return DepthResponse(symbol=spec.symbol, seq=seq, bids=side(depth.bids), asks=side(depth.asks))


def order_outcome(order: NewOrder, events: list[Event]) -> tuple[OrderStatus, int]:
    """Summarize what happened to a new order: its status and filled lots."""
    filled = 0
    status: OrderStatus | None = None
    if (order.stop_price or order.trail) and not any(isinstance(e, OrderTriggered) for e in events):
        return ("rejected", 0) if isinstance(events[0], OrderRejected) else ("pending", 0)
    for e in events:
        # a stop fired by this command can be rejected too: that is not this order's outcome
        if isinstance(e, OrderRejected) and e.order_id == order.order_id:
            return "rejected", 0
        # maker too: a stop fired by this command can take what this order left resting
        if isinstance(e, Trade) and order.order_id in (e.taker_order_id, e.maker_order_id):
            filled += e.qty
        elif isinstance(e, OrderCancelled) and e.order_id == order.order_id:
            status = "cancelled"
    if status is None:
        status = "filled" if filled == order.qty else "partially_filled" if filled else "resting"
    return status, filled
