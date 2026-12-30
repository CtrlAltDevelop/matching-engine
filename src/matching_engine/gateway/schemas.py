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
    AmendStop,
    MarketMode,
    MarketRules,
    NewOrder,
    OrderOptions,
    OrderType,
    ReplaceOrder,
    SelfTradePrevention,
    Side,
    TimeInForce,
)
from matching_engine.events import (
    Event,
    OrderCancelled,
    OrderReduced,
    OrderRejected,
    OrderTriggered,
    RejectReason,
    Trade,
)
from matching_engine.market import MarketSpec

_PRICE_FIELDS = frozenset({"price", "stop_price", "trail"})
_QTY_FIELDS = frozenset({"qty", "display_qty", "remaining", "maker_remaining", "taker_remaining"})

DAY_NS = 24 * 60 * 60 * 10**9
SECOND_NS = 10**9
MAX_SECONDS = 30 * 24 * 60 * 60  # for timers: a month

OrderStatus = Literal["resting", "pending", "partially_filled", "filled", "cancelled", "rejected"]


class OrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: int = Field(ge=1, le=MAX_INT64)
    side: Side
    type: OrderType = OrderType.LIMIT
    price: Decimal | None = Field(default=None, description="Required for limit orders")
    quantity: Decimal
    time_in_force: TimeInForce | Literal["day"] | None = Field(
        default=None,
        description="Defaults to ioc for market orders, else gtc. day: gtc until 00:00 UTC",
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
    if_touched: bool = Field(
        default=False,
        description="stop_price fires the other way: a buy at or below it, a sell at or above",
    )
    min_quantity: Decimal | None = Field(
        default=None, description="Reject the order unless this much fills at once"
    )
    post_only_slide: bool = Field(
        default=False,
        description="A post-only order that would cross rests one tick away instead of failing",
    )
    max_slippage: Decimal | None = Field(
        default=None, description="Stop a market order this far past the best price"
    )
    oco_group: int | None = Field(
        default=None,
        ge=1,
        le=MAX_INT64,
        description="One cancels other: when one order of the group trades or triggers, "
        "the rest are cancelled",
    )
    client_order_id: str | None = Field(
        default=None,
        pattern=rf"^[A-Za-z0-9._:-]{{1,{MAX_CLIENT_ORDER_ID}}}$",
        description="Idempotency key: resending the same order returns the first answer",
    )

    def to_command(self, spec: MarketSpec, order_id: int, now: int = 0) -> NewOrder:
        """Convert to engine units. Raises ``ValueError`` for off-grid or missing values.

        ``now`` (nanoseconds) dates a ``day`` order.
        """
        if self.type is OrderType.LIMIT:
            if self.price is None:
                raise ValueError("a limit order needs a price")
            price = spec.to_ticks(self.price)
        elif self.price is not None:
            raise ValueError(f"a {self.type} order takes no price")
        else:
            price = 0
        rests = self.type is not OrderType.MARKET
        tif = self.time_in_force or (TimeInForce.GTC if rests else TimeInForce.IOC)
        expire_at = self.expire_at or 0
        if tif == "day":
            if expire_at or not rests:
                raise ValueError("a day order must be able to rest and takes no expire_at")
            tif, expire_at = TimeInForce.GTC, now - now % DAY_NS + DAY_NS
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
            expire_at,
            0 if self.trail_offset is None else spec.to_ticks(self.trail_offset),
            self._options(spec),
        )

    def _options(self, spec: MarketSpec) -> OrderOptions | None:
        options = OrderOptions(
            0 if self.min_quantity is None else spec.to_lots(self.min_quantity),
            self.post_only_slide,
            0 if self.max_slippage is None else spec.to_ticks(self.max_slippage),
            self.oco_group or 0,
            self.if_touched,
        )
        return None if options == OrderOptions() else options


class ReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: Decimal
    quantity: Decimal = Field(description="New total remaining quantity")
    post_only: bool = Field(default=False, description="Reject the amend if it would cross")

    def to_command(self, spec: MarketSpec, order_id: int, account: int) -> ReplaceOrder:
        """Convert to engine units. Raises ``ValueError`` for off-grid values."""
        return ReplaceOrder(
            order_id,
            account,
            spec.to_ticks(self.price),
            spec.to_lots(self.quantity),
            self.post_only,
        )


class AmendStopRequest(BaseModel):
    """What to change about a parked stop; what is left out stays."""

    model_config = ConfigDict(extra="forbid")

    stop_price: Decimal | None = None
    price: Decimal | None = None
    quantity: Decimal | None = None
    trail_offset: Decimal | None = None

    def to_command(self, spec: MarketSpec, order_id: int, account: int) -> AmendStop:
        if not self.model_dump(exclude_none=True):
            raise ValueError("nothing to change")
        return AmendStop(
            order_id,
            account,
            0 if self.stop_price is None else spec.to_ticks(self.stop_price),
            0 if self.price is None else spec.to_ticks(self.price),
            0 if self.quantity is None else spec.to_lots(self.quantity),
            0 if self.trail_offset is None else spec.to_ticks(self.trail_offset),
        )


class ReduceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: Decimal = Field(description="How much to take off the open quantity")


class CancelAfterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: int = Field(ge=0, le=MAX_SECONDS, description="0 turns the timer off")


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


class BatchCancelItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: int = Field(ge=1, le=MAX_INT64)
    account: int = Field(ge=1, le=MAX_INT64)


class BatchCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: list[BatchCancelItem] = Field(min_length=1, max_length=MAX_BATCH)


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


class BatchCancelResponse(BaseModel):
    results: list[CancelResponse]  # in request order


class ReduceResponse(BaseModel):
    order_id: int
    seq: int
    status: Literal["reduced", "cancelled", "rejected"]
    events: list[dict[str, Any]]


class AmendStopResponse(BaseModel):
    order_id: int
    seq: int
    status: Literal["amended", "rejected"]
    events: list[dict[str, Any]]


class CheckResponse(BaseModel):
    ok: bool
    reason: RejectReason | None = None  # why the engine would reject it


class CancelAfterResponse(BaseModel):
    account: int
    seq: int
    deadline: int | None  # nanoseconds since the epoch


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


class QueueResponse(BaseModel):
    """What trades before this order at its own price. Hidden iceberg lots are not counted."""

    order_id: int
    seq: int
    orders_ahead: int
    quantity_ahead: str


class FillView(BaseModel):
    trade_id: int
    seq: int
    ts: int
    order_id: int
    side: Side
    liquidity: Literal["maker", "taker"]
    price: str
    qty: str


class FillsResponse(BaseModel):
    symbol: str
    account: int
    fills: list[FillView]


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


class AuctionResponse(BaseModel):
    """Where an auction would clear if it ended now. Prices are ``None`` while nothing crosses."""

    symbol: str
    seq: int
    mode: MarketMode
    reopens_at: int | None  # nanoseconds since the epoch, for a timed mode
    indicative_price: str | None
    indicative_volume: str
    imbalance_side: Side | None  # which side is left over at that price
    imbalance: str


class EstimateResponse(BaseModel):
    """What a market order would get from the visible book right now."""

    symbol: str
    seq: int
    side: Side
    filled_quantity: str  # less than asked for when the book is too thin
    complete: bool
    average_price: str | None  # rounded to 28 significant digits
    worst_price: str | None
    notional: str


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


class BreakerModel(BaseModel):
    """Close the market when the price moves too far within a window."""

    model_config = ConfigDict(extra="forbid")

    percent: Decimal = Field(gt=0, le=1_000, decimal_places=2)
    window_seconds: int = Field(ge=1, le=MAX_SECONDS)
    mode: Literal["halted", "cancel_only", "auction"] = "halted"
    pause_seconds: int = Field(
        default=0, ge=0, le=MAX_SECONDS, description="0: closed until an operator reopens it"
    )


class RulesModel(BaseModel):
    """Market rules, in full: what is left out is off."""

    model_config = ConfigDict(extra="forbid")

    max_open_orders: int | None = Field(default=None, ge=1, le=MAX_INT64)
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    breaker: BreakerModel | None = None

    def to_rules(self, spec: MarketSpec) -> MarketRules:
        low = 0 if self.min_price is None else spec.to_ticks(self.min_price)
        high = 0 if self.max_price is None else spec.to_ticks(self.max_price)
        if high and low > high:
            raise ValueError("min_price is above max_price")
        rules = MarketRules(self.max_open_orders or 0, low, high)
        if self.breaker is None:
            return rules
        return msgspec.structs.replace(
            rules,
            breaker_bps=int(self.breaker.percent * 100),
            breaker_window=self.breaker.window_seconds * SECOND_NS,
            breaker_mode=MarketMode(self.breaker.mode),
            breaker_pause=self.breaker.pause_seconds * SECOND_NS,
        )


def render_rules(spec: MarketSpec, rules: MarketRules) -> dict[str, Any]:
    """Only the rules in force, in the form :class:`RulesModel` takes."""
    out: dict[str, Any] = {}
    if rules.max_open_orders:
        out["max_open_orders"] = rules.max_open_orders
    if rules.min_price:
        out["min_price"] = spec.price(rules.min_price)
    if rules.max_price:
        out["max_price"] = spec.price(rules.max_price)
    if rules.breaker_bps:
        out["breaker"] = {
            "percent": str(Decimal(rules.breaker_bps) / 100),
            "window_seconds": rules.breaker_window // SECOND_NS,
            "mode": rules.breaker_mode,
            "pause_seconds": rules.breaker_pause // SECOND_NS,
        }
    return out


def _render_options(spec: MarketSpec, options: OrderOptions) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if options.min_qty:
        out["min_quantity"] = spec.qty(options.min_qty)
    if options.slide:
        out["post_only_slide"] = True
    if options.max_slippage:
        out["max_slippage"] = spec.price(options.max_slippage)
    if options.oco:
        out["oco_group"] = options.oco
    if options.if_touched:
        out["if_touched"] = True
    return out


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
        elif isinstance(value, OrderOptions):
            out |= _render_options(spec, value)
        elif isinstance(value, MarketRules):
            out[name] = render_rules(spec, value)
        else:
            out[name] = value
    return out


def render_depth(spec: MarketSpec, seq: int, depth: Depth) -> DepthResponse:
    def side(levels: list[Any]) -> list[tuple[str, str, int]]:
        return [(spec.price(lvl.price), spec.qty(lvl.qty), lvl.orders) for lvl in levels]

    return DepthResponse(symbol=spec.symbol, seq=seq, bids=side(depth.bids), asks=side(depth.asks))


def order_outcome(order: NewOrder, events: list[Event]) -> tuple[OrderStatus, int]:
    """Summarize what happened to a new order: its status and filled lots."""
    filled = reduced = 0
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
        elif isinstance(e, OrderReduced) and e.order_id == order.order_id:
            reduced += e.qty  # by self-trade prevention
    if status is None:
        status = (
            "filled"
            if filled + reduced == order.qty
            else "partially_filled"
            if filled
            else "resting"
        )
    return status, filled
