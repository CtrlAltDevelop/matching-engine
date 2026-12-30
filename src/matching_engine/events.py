"""The engine's output: an ordered stream of immutable events.

Every event carries the ``seq`` and ``ts`` of the command that caused it, so a
consumer can line events up with the WAL and deduplicate after a reconnect.
The event list returned for one command is the complete, ordered effect of
that command; nothing about the book changes that is not in it.
"""

from __future__ import annotations

from enum import StrEnum

import msgspec

from matching_engine.domain import (
    MarketMode,
    MarketRules,
    OrderOptions,
    OrderType,
    Side,
    TimeInForce,
)


class RejectReason(StrEnum):
    INVALID_QUANTITY = "invalid_quantity"
    INVALID_PRICE = "invalid_price"
    INVALID_TIME_IN_FORCE = "invalid_time_in_force"
    DUPLICATE_ORDER_ID = "duplicate_order_id"
    FOK_NOT_FILLABLE = "fok_not_fillable"
    POST_ONLY_WOULD_CROSS = "post_only_would_cross"
    UNKNOWN_ORDER = "unknown_order"
    NOT_ORDER_OWNER = "not_order_owner"
    DUPLICATE_CLIENT_ORDER_ID = "duplicate_client_order_id"
    CANCEL_ONLY = "cancel_only"
    MARKET_HALTED = "market_halted"
    INVALID_EXPIRY = "invalid_expiry"
    NOT_ALLOWED_IN_AUCTION = "not_allowed_in_auction"
    INVALID_OPTIONS = "invalid_options"  # options that do not go together, or with this order
    MIN_QUANTITY_NOT_FILLABLE = "min_quantity_not_fillable"
    NO_LIQUIDITY = "no_liquidity"  # market-to-limit with nothing to take a price from
    ACCOUNT_BLOCKED = "account_blocked"
    TOO_MANY_OPEN_ORDERS = "too_many_open_orders"
    PRICE_OUTSIDE_LIMITS = "price_outside_limits"
    INVALID_RULES = "invalid_rules"


class CancelReason(StrEnum):
    USER = "user"  # an explicit CancelOrder
    UNFILLED = "unfilled"  # IOC or market remainder with nothing left to cross
    SELF_TRADE = "self_trade"  # removed by self-trade prevention
    EXPIRED = "expired"  # a good-till-date order reached its date
    LINKED = "linked"  # another order of its one-cancels-other group traded or triggered
    TIMER = "timer"  # the account's cancel-all-after deadline passed
    OPERATOR = "operator"  # an operator purged the market or blocked the account


class OrderAccepted(
    msgspec.Struct, frozen=True, gc=False, tag="order_accepted", omit_defaults=True
):
    seq: int
    ts: int
    order_id: int
    account: int
    side: Side
    order_type: OrderType
    tif: TimeInForce
    price: int
    qty: int
    stop_price: int = 0  # non-zero: parked as a stop, not yet live
    display_qty: int = 0
    expire_at: int = 0
    trail: int = 0
    options: OrderOptions | None = None


class Trade(msgspec.Struct, frozen=True, gc=False, tag="trade"):
    """A fill, at the maker's (resting) price, or at the clearing price of an auction.

    ``maker_remaining`` is what still shows of the maker: 0 only once the order
    is gone, so an iceberg's hidden reserve is never disclosed.
    """

    seq: int
    ts: int
    trade_id: int
    price: int
    qty: int
    taker_side: Side
    taker_order_id: int
    taker_account: int
    maker_order_id: int
    maker_account: int
    maker_remaining: int
    taker_remaining: int


class OrderCancelled(msgspec.Struct, frozen=True, gc=False, tag="order_cancelled"):
    seq: int
    ts: int
    order_id: int
    account: int
    remaining: int
    reason: CancelReason


class OrderReplaced(msgspec.Struct, frozen=True, gc=False, tag="order_replaced"):
    """A resting order was amended. ``kept_priority`` says whether it kept its queue slot."""

    seq: int
    ts: int
    order_id: int
    account: int
    price: int
    qty: int
    kept_priority: bool


class OrderReduced(msgspec.Struct, frozen=True, gc=False, tag="order_reduced"):
    """``qty`` lots were taken off an order without trading; ``remaining`` are still open.

    ``reason`` is ``user``, or ``self_trade`` when self-trade prevention decremented it.
    """

    seq: int
    ts: int
    order_id: int
    account: int
    qty: int
    remaining: int
    reason: CancelReason


class StopAmended(msgspec.Struct, frozen=True, gc=False, tag="stop_amended"):
    """A parked stop changed. These are its new values; ``stop_price`` 0 means none yet."""

    seq: int
    ts: int
    order_id: int
    account: int
    stop_price: int
    price: int
    qty: int
    trail: int


class OrderTriggered(msgspec.Struct, frozen=True, gc=False, tag="order_triggered"):
    """A parked stop order hit its stop price and was submitted to the book."""

    seq: int
    ts: int
    order_id: int
    account: int


class OrderRejected(msgspec.Struct, frozen=True, gc=False, tag="order_rejected"):
    seq: int
    ts: int
    order_id: int
    account: int
    reason: RejectReason


class ModeChanged(msgspec.Struct, frozen=True, gc=False, tag="mode_changed"):
    seq: int
    ts: int
    mode: MarketMode


class CancelTimerSet(msgspec.Struct, frozen=True, gc=False, tag="cancel_timer_set"):
    """Everything the account has open is cancelled at ``deadline``; 0: the timer is off."""

    seq: int
    ts: int
    account: int
    deadline: int


class AccountBlocked(msgspec.Struct, frozen=True, gc=False, tag="account_blocked"):
    seq: int
    ts: int
    account: int
    blocked: bool


class RulesChanged(msgspec.Struct, frozen=True, gc=False, tag="rules_changed"):
    seq: int
    ts: int
    rules: MarketRules


type Event = (
    OrderAccepted
    | Trade
    | OrderCancelled
    | OrderReplaced
    | OrderTriggered
    | OrderRejected
    | ModeChanged
    | OrderReduced
    | StopAmended
    | CancelTimerSet
    | AccountBlocked
    | RulesChanged
)
