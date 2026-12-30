"""The order book: two sides of price levels, each level a FIFO queue.

Layout
------
Each side keeps

* ``levels``: ``dict[key, PriceLevel]`` — O(1) lookup of an existing level;
* ``keys``: a ``SortedList`` of the same keys — ordered, best first.

The *key* is the price for asks and the negated price for bids, so on both
sides ``keys[0]`` is the best level and "does this level cross a limit" is the
single comparison ``key <= limit_key``. The matcher never branches on side
inside its loop.

A level is an intrusive doubly linked list of :class:`RestingOrder` nodes, and
the book holds ``dict[order_id, RestingOrder]``. Together they make cancel O(1):
find the node by id, unlink it, no scan of the queue. A ``deque`` would give
O(1) append and pop-left, but removal from the middle is O(n).

=====================================  ==========
Operation                              Complexity
=====================================  ==========
Add to an existing level               O(1)
Add at a new price level               O(log L)
Cancel (level stays non-empty)         O(1)
Cancel (last order at its level)       O(log L)
Best bid / ask                         O(1)
Fill against the head of best level    O(1)
L2 depth, top ``n`` levels             O(n)
=====================================  ==========

``L`` is the number of distinct price levels on one side, which in practice is
far smaller than the number of orders.
"""

from __future__ import annotations

from collections.abc import Iterator

import msgspec
from sortedcontainers import SortedList

from matching_engine.domain import Side

NO_KEY = 1 << 70  # beyond every price and limit
_BUY = Side.BUY  # bound once: an enum member lookup costs on the hot path


class RestingOrder:
    """A live order on the book. Mutable: fills decrement ``remaining`` in place."""

    __slots__ = (
        "account",
        "arrival",
        "expire_at",
        "hidden",
        "next",
        "order_id",
        "peak",
        "prev",
        "price",
        "remaining",
        "side",
    )

    def __init__(
        self,
        order_id: int,
        account: int,
        side: Side,
        price: int,
        remaining: int,
        hidden: int = 0,
        peak: int = 0,
        expire_at: int = 0,
    ) -> None:
        self.order_id = order_id
        self.account = account
        self.side = side
        self.price = price
        self.remaining = remaining  # what shows on the book
        self.hidden = hidden  # iceberg reserve behind it
        self.peak = peak  # iceberg slice size, 0 for an ordinary order
        self.expire_at = expire_at
        self.arrival = 0  # set by the book: orders a level's queue without walking it
        self.prev: RestingOrder | None = None
        self.next: RestingOrder | None = None


class PriceLevel:
    """All resting orders at one price, oldest first."""

    __slots__ = ("count", "head", "hidden", "price", "qty", "tail")

    def __init__(self, price: int) -> None:
        self.price = price
        self.qty = 0  # sum of ``remaining`` over the queue, kept for O(1) L2 depth
        self.hidden = 0  # sum of icebergs' reserves, which depth does not show
        self.count = 0
        self.head: RestingOrder | None = None
        self.tail: RestingOrder | None = None

    def unlink(self, order: RestingOrder) -> None:
        prev, nxt = order.prev, order.next
        if prev is None:
            self.head = nxt
        else:
            prev.next = nxt
        if nxt is None:
            self.tail = prev
        else:
            nxt.prev = prev
        order.prev = order.next = None
        self.qty -= order.remaining
        self.hidden -= order.hidden
        self.count -= 1

    def __iter__(self) -> Iterator[RestingOrder]:
        node = self.head
        while node is not None:
            yield node
            node = node.next


class BookSide:
    """One side of the book. See the module docstring for the key convention."""

    __slots__ = ("best_key", "keys", "levels", "side", "sign")

    def __init__(self, side: Side) -> None:
        self.side = side
        self.sign = -1 if side is Side.BUY else 1
        self.levels: dict[int, PriceLevel] = {}
        self.keys: SortedList[int] = SortedList()
        # ``keys[0]``, which costs several calls to ask for. NO_KEY while the side is empty.
        self.best_key = NO_KEY

    def key(self, price: int) -> int:
        return price * self.sign

    def best(self) -> PriceLevel | None:
        return self.levels.get(self.best_key)

    def remove(self, order: RestingOrder) -> None:
        key = order.price * self.sign
        level = self.levels[key]
        level.unlink(order)
        if level.head is None:
            del self.levels[key]
            self.keys.remove(key)
            if key == self.best_key:
                self.best_key = self.keys[0] if self.keys else NO_KEY

    def __iter__(self) -> Iterator[PriceLevel]:
        """Levels from best to worst."""
        levels = self.levels
        for key in self.keys:
            yield levels[key]


class DepthLevel(msgspec.Struct, frozen=True, gc=False, array_like=True):
    """One aggregated L2 level: ``[price, qty, orders]`` on the wire."""

    price: int
    qty: int
    orders: int


class Depth(msgspec.Struct, frozen=True):
    """L2 view: price levels aggregated, best first on each side."""

    bids: list[DepthLevel]
    asks: list[DepthLevel]


class BookEntry(msgspec.Struct, frozen=True, gc=False, array_like=True):
    """One L3 entry: an individual resting order, in queue position."""

    order_id: int
    account: int
    side: Side
    price: int
    qty: int  # visible
    hidden: int = 0
    peak: int = 0
    expire_at: int = 0


# What happened to an order since the L3 feed last looked (see ``OrderBook.dirty``).
ADDED, MOVED, CHANGED, REMOVED = range(4)


class OrderBook:
    """Both sides plus the order-id index. Knows nothing about matching rules."""

    __slots__ = ("_accounts", "_arrivals", "asks", "bids", "dirty", "orders")

    def __init__(self) -> None:
        self.bids = BookSide(Side.BUY)
        self.asks = BookSide(Side.SELL)
        self.orders: dict[int, RestingOrder] = {}
        # account -> its orders. Built by the first orders_of(), so a book that is never
        # asked pays nothing for it.
        self._accounts: dict[int, dict[int, RestingOrder]] | None = None
        self._arrivals = 0
        # order id -> ADDED, MOVED, CHANGED or REMOVED; None while nobody is listening.
        self.dirty: dict[int, int] | None = None

    def side(self, side: Side) -> BookSide:
        return self.bids if side is Side.BUY else self.asks

    def opposite(self, side: Side) -> BookSide:
        return self.asks if side is Side.BUY else self.bids

    def add(self, order: RestingOrder) -> None:
        self._arrivals += 1
        order.arrival = self._arrivals
        self.orders[order.order_id] = order
        if self._accounts is not None:
            self._index(self._accounts, order)
        if self.dirty is not None:
            self.dirty[order.order_id] = MOVED if order.order_id in self.dirty else ADDED
        # In one piece rather than a method per layer: this runs for every resting order.
        side = self.bids if order.side is _BUY else self.asks
        key = order.price * side.sign
        level = side.levels.get(key)
        if level is None:
            level = side.levels[key] = PriceLevel(order.price)
            side.keys.add(key)
            side.best_key = min(side.best_key, key)
        tail = level.tail
        if tail is None:
            level.head = order
        else:
            tail.next = order
            order.prev = tail
        level.tail = order
        level.qty += order.remaining
        level.hidden += order.hidden
        level.count += 1

    def remove(self, order: RestingOrder) -> None:
        del self.orders[order.order_id]
        if self._accounts is not None:
            mine = self._accounts[order.account]
            del mine[order.order_id]
            if not mine:
                del self._accounts[order.account]
        if self.dirty is not None:
            if self.dirty.get(order.order_id) == ADDED:
                del self.dirty[order.order_id]  # came and went unseen
            else:
                self.dirty[order.order_id] = REMOVED
        (self.bids if order.side is _BUY else self.asks).remove(order)

    def reduce(self, order: RestingOrder, remaining: int) -> None:
        """Shrink a resting order to ``remaining`` lots in all, keeping its queue position.

        An iceberg gives up its hidden reserve first.
        """
        level = self.side(order.side).levels[order.price * self.side(order.side).sign]
        visible = min(order.remaining, remaining)
        level.qty -= order.remaining - visible
        level.hidden -= order.hidden - (remaining - visible)
        order.remaining, order.hidden = visible, remaining - visible
        if self.dirty is not None:
            self.dirty.setdefault(order.order_id, CHANGED)

    def replenish(self, order: RestingOrder) -> None:
        """Show an iceberg's next slice, at the back of its level."""
        self.remove(order)
        order.remaining = min(order.peak, order.hidden)
        order.hidden -= order.remaining
        self.add(order)

    def crossed(self) -> bool:
        """Whether the best bid reaches the best ask: only after an auction's collection."""
        # keys, so the bid is negated: with a side empty its key is far beyond the other's
        return self.bids.best_key + self.asks.best_key <= 0

    def count_of(self, account: int) -> int:
        """How many orders the account has resting."""
        return len(self._by_account().get(account, ()))

    def _by_account(self) -> dict[int, dict[int, RestingOrder]]:
        if self._accounts is None:
            self._accounts = {}
            for order in self.orders.values():
                self._index(self._accounts, order)
        return self._accounts

    def orders_of(self, account: int) -> list[RestingOrder]:
        """One account's resting orders, in the order :meth:`entries` yields them."""
        return sorted(self._by_account().get(account, {}).values(), key=_priority)

    @staticmethod
    def _index(accounts: dict[int, dict[int, RestingOrder]], order: RestingOrder) -> None:
        mine = accounts.get(order.account)
        if mine is None:
            mine = accounts[order.account] = {}
        mine[order.order_id] = order

    def best_bid(self) -> int | None:
        level = self.bids.best()
        return None if level is None else level.price

    def best_ask(self) -> int | None:
        level = self.asks.best()
        return None if level is None else level.price

    def depth(self, levels: int | None = None) -> Depth:
        """L2 depth, at most ``levels`` per side (all levels when ``None``)."""
        return Depth(bids=_aggregate(self.bids, levels), asks=_aggregate(self.asks, levels))

    def grouped_depth(self, step: int, levels: int) -> Depth:
        """L2 depth in buckets of ``step`` ticks: bids rounded down, asks rounded up."""
        return Depth(
            bids=_bucketed(self.bids, step, levels), asks=_bucketed(self.asks, step, levels)
        )

    def queue_ahead(self, order: RestingOrder) -> tuple[int, int]:
        """Orders and visible lots in front of ``order`` at its own price."""
        side = self.side(order.side)
        orders = lots = 0
        for other in side.levels[side.key(order.price)]:
            if other is order:
                break
            orders += 1
            lots += other.remaining
        return orders, lots

    def entries(self, side: Side | None = None) -> Iterator[BookEntry]:
        """L3 view: resting orders in priority order, bids then asks (or one side)."""
        for book_side in (self.bids, self.asks) if side is None else (self.side(side),):
            for level in book_side:
                for o in level:
                    yield BookEntry(
                        o.order_id,
                        o.account,
                        o.side,
                        o.price,
                        o.remaining,
                        o.hidden,
                        o.peak,
                        o.expire_at,
                    )

    def __len__(self) -> int:
        return len(self.orders)


def _priority(o: RestingOrder) -> tuple[bool, int, int]:
    sell = o.side is Side.SELL
    return sell, o.price if sell else -o.price, o.arrival


def _aggregate(side: BookSide, limit: int | None) -> list[DepthLevel]:
    keys = side.keys if limit is None else side.keys.islice(0, limit)
    levels = side.levels
    return [DepthLevel(lvl.price, lvl.qty, lvl.count) for lvl in (levels[k] for k in keys)]


def _bucketed(side: BookSide, step: int, limit: int) -> list[DepthLevel]:
    out: list[DepthLevel] = []
    for level in side:
        # Away from the touch on both sides, so a bucket never looks better than its orders.
        price = -(-level.price // step) * step if side.sign > 0 else level.price // step * step
        if out and out[-1].price == price:
            qty, orders = out[-1].qty + level.qty, out[-1].orders + level.count
            out[-1] = DepthLevel(price, qty, orders)
        elif len(out) == limit:
            break
        else:
            out.append(DepthLevel(price, level.qty, level.count))
    return out
