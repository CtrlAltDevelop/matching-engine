"""Order-entry vocabulary: the enums and commands the engine accepts.

Prices are integer *ticks* and quantities integer *lots*. Converting from the
human decimal form happens once, at the gateway boundary (see ``market.py``);
nothing past that point ever sees a float or a ``Decimal``.

Commands are frozen ``msgspec`` structs: immutable like a frozen dataclass,
but several times cheaper to construct, and they encode straight to JSON or
MessagePack without a hand-written serializer.
"""

from __future__ import annotations

from enum import StrEnum

import msgspec

# Quantities and prices are packed as signed 64-bit integers in the WAL.
MAX_INT64 = (1 << 63) - 1
MAX_CLIENT_ORDER_ID = 36  # bytes; a UUID in text form
# The most visible slices an iceberg may be cut into: each one that fills is a trade event.
MAX_ICEBERG_SLICES = 1_000
# Order and event fields that are left off the wire when unused.
OPTIONAL_FIELDS = ("display_qty", "expire_at", "trail", "options")


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    LIMIT = "limit"
    MARKET = "market"
    # takes the best opposite level, then rests what is left at that price
    MARKET_TO_LIMIT = "market_to_limit"


class TimeInForce(StrEnum):
    GTC = "gtc"  # good till cancelled: the remainder rests on the book
    IOC = "ioc"  # immediate or cancel: fill what crosses, cancel the rest
    FOK = "fok"  # fill or kill: fill completely at once, or not at all


class SelfTradePrevention(StrEnum):
    """What happens when an incoming order would trade with its own account."""

    NONE = "none"  # allow the self-trade
    CANCEL_TAKER = "cancel_taker"  # cancel the incoming remainder, keep the resting order
    CANCEL_MAKER = "cancel_maker"  # cancel the resting order and keep matching
    CANCEL_BOTH = "cancel_both"  # cancel both
    DECREMENT = "decrement"  # take the smaller quantity off both, which cancels the smaller


class MarketMode(StrEnum):
    OPEN = "open"
    CANCEL_ONLY = "cancel_only"  # no new orders or amends
    HALTED = "halted"  # nothing changes the book, cancels included
    AUCTION = "auction"  # limit orders collect without matching; reopening uncrosses them


class OrderOptions(msgspec.Struct, frozen=True, gc=False, omit_defaults=True):
    """The rarely used options of a new order, kept apart so that others do not pay for them.

    ``min_qty``: at least this much must fill at once, or the order is rejected.
    ``slide``: a post-only order that would cross is repriced one tick behind the
    best opposite price instead of being rejected.
    ``max_slippage``: a market order stops this many ticks past the best price it met.
    ``oco``: a group number of the account's choosing. Once one order of the
    group trades or triggers, the others are cancelled. At most one may be on the book.
    ``if_touched``: ``stop_price`` works the other way round, firing a buy at or
    below it and a sell at or above it (take profit, buy the dip).
    """

    min_qty: int = 0
    slide: bool = False
    max_slippage: int = 0
    oco: int = 0
    if_touched: bool = False


class NewOrder(msgspec.Struct, frozen=True, gc=False, tag="new", omit_defaults=True):
    """Place an order. ``price`` is ignored (and must be 0) for market orders.

    A non-zero ``stop_price`` makes it a stop order: parked off the book until
    the last trade price reaches the stop (at or above for a buy, at or below
    for a sell), then submitted as the limit or market order described here.

    ``trail`` makes it a trailing stop: the stop price follows the last trade
    price at that many ticks behind its best level, and never moves back.
    ``display_qty`` makes it an iceberg: only that many lots show at a time.
    ``expire_at`` (nanoseconds, the clock of ``SequencedCommand.ts``) makes it
    good till date. All three are 0 when unused.
    """

    order_id: int
    account: int
    side: Side
    price: int
    qty: int
    order_type: OrderType = OrderType.LIMIT
    tif: TimeInForce = TimeInForce.GTC
    post_only: bool = False
    stp: SelfTradePrevention = SelfTradePrevention.CANCEL_TAKER
    stop_price: int = 0
    client_order_id: str = ""  # the caller's idempotency key, unique per account
    display_qty: int = 0
    expire_at: int = 0
    trail: int = 0
    options: OrderOptions | None = None


class CancelOrder(msgspec.Struct, frozen=True, gc=False, tag="cancel"):
    """Cancel a resting order. Only the account that placed it may cancel it."""

    order_id: int
    account: int


class ReplaceOrder(msgspec.Struct, frozen=True, gc=False, tag="replace", omit_defaults=True):
    """Amend a resting order to a new ``price`` and total remaining ``qty``.

    Lowering ``qty`` at the same price keeps queue position. Any other change
    re-queues the order at the back of its level (or matches it, if the new
    price crosses). The amended order is a plain GTC limit order: post-only
    and self-trade policy are not stored on the book, so it takes the default
    ``CANCEL_TAKER`` policy. With ``post_only`` an amend that would cross is
    rejected and the order stays as it was.
    """

    order_id: int
    account: int
    price: int
    qty: int
    post_only: bool = False


class ReduceOrder(msgspec.Struct, frozen=True, gc=False, tag="reduce"):
    """Take ``qty`` lots off a resting order, keeping its queue position.

    Unlike an amend to a total, it cannot raise the open quantity by racing a
    fill. Taking off all that is left, or more, cancels the order.
    """

    order_id: int
    account: int
    qty: int


class AmendStop(msgspec.Struct, frozen=True, gc=False, tag="amend_stop", omit_defaults=True):
    """Change a parked stop. A field left at 0 keeps its value.

    A trailing stop takes a new ``trail``, measured again from the last trade
    price, and no ``stop_price``; any other stop takes a ``stop_price`` and no
    ``trail``. The stop keeps its place among those that fire together.
    """

    order_id: int
    account: int
    stop_price: int = 0
    price: int = 0
    qty: int = 0
    trail: int = 0


class CancelAll(msgspec.Struct, frozen=True, gc=False, tag="cancel_all", omit_defaults=True):
    """Cancel everything one account has open on this market, parked stops included.

    ``side`` limits it to one side. ``min_price`` and ``max_price`` (inclusive,
    0 for no bound) limit it to resting orders in that range; parked stops then stay.
    """

    account: int
    side: Side | None = None
    min_price: int = 0
    max_price: int = 0


class CancelAllAfter(msgspec.Struct, frozen=True, gc=False, tag="cancel_all_after"):
    """Cancel everything the account has open once ``deadline`` passes (a dead man's switch).

    ``deadline`` is in nanoseconds. Each one replaces the last; 0 turns it off.
    """

    account: int
    deadline: int


class SetMode(msgspec.Struct, frozen=True, gc=False, tag="set_mode", omit_defaults=True):
    """An operator changes what the market accepts. Logged, so it survives a restart.

    With ``until`` (nanoseconds) the market reopens by itself at that time.
    ``hold_stops`` keeps stops parked while halted or cancel-only. The gateway
    always sets it. It is off by default because logs written before 0.5 have to
    replay as they ran: there, closing an auction could still fire a stop.
    """

    mode: MarketMode
    until: int = 0
    hold_stops: bool = False


class CancelMarket(msgspec.Struct, frozen=True, gc=False, tag="cancel_market"):
    """An operator cancels every order of every account, whatever the mode."""


class BlockAccount(msgspec.Struct, frozen=True, gc=False, tag="block_account"):
    """An operator stops (or lets back in) one account.

    Blocking cancels all it has open and rejects its new orders and amends.
    """

    account: int
    blocked: bool


class MarketRules(msgspec.Struct, frozen=True, gc=False, omit_defaults=True):
    """Limits the engine enforces itself, so replay enforces them too. 0 turns one off.

    ``max_open_orders``: orders one account may have open, parked stops included.
    ``min_price`` / ``max_price``: limit prices outside are rejected, and market
    orders do not trade beyond them.
    ``breaker_bps``: once the price has moved this many basis points from the
    first trade of the current ``breaker_window`` (nanoseconds), the market
    changes to ``breaker_mode``, for ``breaker_pause`` nanoseconds or, if that
    is 0, until an operator reopens it. An order already matching completes;
    stops it would have fired wait.
    """

    max_open_orders: int = 0
    min_price: int = 0
    max_price: int = 0
    breaker_bps: int = 0
    breaker_window: int = 0
    breaker_mode: MarketMode = MarketMode.HALTED
    breaker_pause: int = 0


class SetRules(msgspec.Struct, frozen=True, gc=False, tag="set_rules"):
    """An operator replaces the market's rules, all of them at once."""

    rules: MarketRules


class ExpireOrders(msgspec.Struct, frozen=True, gc=False, tag="expire"):
    """Remove every order whose ``expire_at`` is at or before this command's ``ts``.

    Any command does this first; this one does it for a market with no traffic.
    """


type Command = (
    NewOrder
    | CancelOrder
    | ReplaceOrder
    | CancelAll
    | SetMode
    | ExpireOrders
    | ReduceOrder
    | AmendStop
    | CancelAllAfter
    | CancelMarket
    | BlockAccount
    | SetRules
)


class SequencedCommand(msgspec.Struct, frozen=True, gc=False):
    """A command stamped by the sequencer: the unit written to the WAL.

    ``seq`` is gap-free and strictly increasing per market; ``ts`` is wall-clock
    nanoseconds taken by the sequencer, never by the engine, so replaying the
    log reproduces every event bit for bit.
    """

    seq: int
    ts: int
    command: Command
