"""What an engine's state consists of, as snapshots store it, and its fingerprint."""

from __future__ import annotations

import hashlib
import struct

import msgspec

from matching_engine.book import BookEntry
from matching_engine.controls import ControlState
from matching_engine.domain import (
    MarketMode,
    NewOrder,
    OrderType,
    SelfTradePrevention,
    Side,
    TimeInForce,
)
from matching_engine.events import Event

_HASH_COUNTERS = struct.Struct("<QQq")
_HASH_ORDER = struct.Struct("<QQ?qq")
_HASH_STOP = struct.Struct("<QQ?qqqBBB")
# Iceberg and good-till-date fields, hashed only when set so older hashes still match.
_HASH_EXTRA = struct.Struct("<qqq")
_TIF_ORDER = tuple(TimeInForce)
_STP_ORDER = tuple(SelfTradePrevention)


class ClientOrder(msgspec.Struct, frozen=True):
    """What a client order id first did, so a retry can be given the same answer."""

    order: NewOrder
    events: list[Event]


class EngineState(msgspec.Struct, frozen=True):
    """Everything needed to rebuild an engine: counters plus the book in priority order."""

    last_seq: int
    next_trade_id: int
    orders: list[BookEntry]
    last_trade_price: int = 0  # 0: nothing has traded yet, so no stop can trigger
    stops: list[NewOrder] = []  # parked stop orders, in arrival order
    client_orders: list[ClientOrder] = []  # oldest first
    mode: MarketMode = MarketMode.OPEN
    controls: ControlState | None = None


def encode_clients(clients: list[ClientOrder]) -> bytes:
    """The remembered client order ids as MessagePack, in the form the hash is taken over.

    Through plain dicts: msgspec widens the map header of a struct that has 16
    fields or more, so encoding the structs would change every stored hash
    whenever ``NewOrder`` grows.
    """
    return msgspec.msgpack.encode(msgspec.to_builtins(clients))


def hash_state(state: EngineState, clients: bytes | None = None) -> str:
    """See ``MatchingEngine.state_hash``. Fields added later are hashed only when in use.

    ``clients`` is :func:`encode_clients` of the state, if the caller has it.
    """
    digest = hashlib.blake2b(
        _HASH_COUNTERS.pack(state.last_seq, state.next_trade_id, state.last_trade_price),
        digest_size=32,
    )
    pack = _HASH_ORDER.pack
    buy = Side.BUY
    for e in state.orders:
        digest.update(pack(e.order_id, e.account, e.side is buy, e.price, e.qty))
        if e.peak or e.expire_at:
            digest.update(_HASH_EXTRA.pack(e.hidden, e.peak, e.expire_at))
    for o in state.stops:
        digest.update(
            _HASH_STOP.pack(
                o.order_id,
                o.account,
                o.side is Side.BUY,
                o.stop_price,
                o.price,
                o.qty,
                o.order_type is OrderType.MARKET,
                _TIF_ORDER.index(o.tif),
                _STP_ORDER.index(o.stp),
            )
        )
        if o.display_qty or o.expire_at or o.trail:
            digest.update(_HASH_EXTRA.pack(o.display_qty, o.expire_at, o.trail))
        if o.options is not None:
            digest.update(msgspec.msgpack.encode(o.options))
    if state.client_orders:  # skipped when empty, so older snapshots' hashes still match
        digest.update(clients or encode_clients(state.client_orders))
    if state.mode is not MarketMode.OPEN:
        digest.update(state.mode.encode())
    if state.controls is not None:
        digest.update(msgspec.msgpack.encode(state.controls))
    return digest.hexdigest()
