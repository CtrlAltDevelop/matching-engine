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
# Order and event fields that are left off the wire when 0.
OPTIONAL_FIELDS = ("display_qty", "expire_at", "trail")


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    LIMIT = "limit"
    MARKET = "market"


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


class MarketMode(StrEnum):
    OPEN = "open"
    CANCEL_ONLY = "cancel_only"  # no new orders or amends
    HALTED = "halted"  # nothing changes the book, cancels included
    AUCTION = "auction"  # limit orders collect without matching; reopening uncrosses them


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


class CancelOrder(msgspec.Struct, frozen=True, gc=False, tag="cancel"):
    """Cancel a resting order. Only the account that placed it may cancel it."""

    order_id: int
    account: int


class ReplaceOrder(msgspec.Struct, frozen=True, gc=False, tag="replace"):
    """Amend a resting order to a new ``price`` and total remaining ``qty``.

    Lowering ``qty`` at the same price keeps queue position. Any other change
    re-queues the order at the back of its level (or matches it, if the new
    price crosses). The amended order is a plain GTC limit order: post-only
    and self-trade policy are not stored on the book, so it takes the default
    ``CANCEL_TAKER`` policy.
    """

    order_id: int
    account: int
    price: int
    qty: int


class CancelAll(msgspec.Struct, frozen=True, gc=False, tag="cancel_all"):
    """Cancel everything one account has open on this market, parked stops included."""

    account: int


class SetMode(msgspec.Struct, frozen=True, gc=False, tag="set_mode"):
    """An operator changes what the market accepts. Logged, so it survives a restart."""

    mode: MarketMode


class ExpireOrders(msgspec.Struct, frozen=True, gc=False, tag="expire"):
    """Remove every order whose ``expire_at`` is at or before this command's ``ts``.

    Any command does this first; this one does it for a market with no traffic.
    """


type Command = NewOrder | CancelOrder | ReplaceOrder | CancelAll | SetMode | ExpireOrders


class SequencedCommand(msgspec.Struct, frozen=True, gc=False):
    """A command stamped by the sequencer: the unit written to the WAL.

    ``seq`` is gap-free and strictly increasing per market; ``ts`` is wall-clock
    nanoseconds taken by the sequencer, never by the engine, so replaying the
    log reproduces every event bit for bit.
    """

    seq: int
    ts: int
    command: Command
