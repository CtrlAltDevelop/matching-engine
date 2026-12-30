"""Call auctions: collecting orders without matching, and clearing them at one price."""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, NamedTuple

from matching_engine import operations
from matching_engine.book import OrderBook
from matching_engine.domain import CancelOrder, NewOrder, SelfTradePrevention, Side
from matching_engine.events import CancelReason, Event, OrderCancelled, Trade

if TYPE_CHECKING:
    from matching_engine.engine import MatchingEngine


class Clearing(NamedTuple):
    price: int
    volume: int  # lots that trade at it
    imbalance: int  # lots left over at it: positive on the buy side, negative on the sell side


def clearing(book: OrderBook, reference: int) -> Clearing:
    """The uncrossing price of a crossed book, hidden iceberg lots included.

    Most volume wins; then the smallest imbalance, then the price nearest
    ``reference`` (the last trade, 0 if none), then the lowest.
    """
    best_bid, best_ask = book.best_bid(), book.best_ask()
    assert best_bid is not None
    assert best_ask is not None
    bids = {lv.price: lv.qty + lv.hidden for lv in book.bids if lv.price >= best_ask}
    asks = {lv.price: lv.qty + lv.hidden for lv in book.asks if lv.price <= best_bid}
    prices = sorted(bids.keys() | asks.keys())
    supply = list(itertools.accumulate(asks.get(p, 0) for p in prices))
    demand = list(itertools.accumulate(bids.get(p, 0) for p in reversed(prices)))[::-1]

    def rank(i: int) -> tuple[int, int, int, int]:
        price = prices[i]
        distance = abs(price - reference) if reference else 0
        return -min(demand[i], supply[i]), abs(demand[i] - supply[i]), distance, price

    best = min(range(len(prices)), key=rank)
    return Clearing(prices[best], min(demand[best], supply[best]), demand[best] - supply[best])


def clearing_price(book: OrderBook, reference: int) -> int:
    return clearing(book, reference).price


def uncross(engine: MatchingEngine, events: list[Event], seq: int, ts: int) -> None:
    """Trade everything that crosses at one clearing price, in priority order.

    Self-trade prevention was applied as the orders arrived. The order with
    the higher id is reported as the taker.
    """
    book = engine.book
    price = clearing_price(book, engine.last_trade_price)
    while (bid := book.bids.best()) and (ask := book.asks.best()):
        if bid.price < price or ask.price > price:
            return
        buy, sell = bid.head, ask.head
        assert buy is not None
        assert sell is not None
        fill = min(buy.remaining, sell.remaining)
        for order, level in ((buy, bid), (sell, ask)):
            engine._fill(order, level, fill)
        taker, maker = (buy, sell) if buy.order_id > sell.order_id else (sell, buy)
        events.append(
            Trade(
                seq,
                ts,
                engine.next_trade_id,
                price,
                fill,
                taker.side,
                taker.order_id,
                taker.account,
                maker.order_id,
                maker.account,
                maker.remaining,
                taker.remaining,
            )
        )
        engine.next_trade_id += 1
        engine.last_trade_price = price


def collect(engine: MatchingEngine, o: NewOrder, events: list[Event], seq: int, ts: int) -> None:
    """Rest ``o`` in an auction, applying self-trade prevention as matching would."""
    stp = o.stp
    remaining = o.qty
    buy = o.side is Side.BUY
    own = [
        m
        for m in engine.book.orders_of(o.account)
        if m.side is not o.side and (m.price <= o.price if buy else m.price >= o.price)
    ]
    if stp is SelfTradePrevention.DECREMENT:
        for m in own:
            if remaining:
                remaining = operations.decrement(engine, o, m, remaining, events, seq, ts)
    elif own and stp is not SelfTradePrevention.NONE:
        if stp is not SelfTradePrevention.CANCEL_TAKER:
            for m in own:
                events += engine._cancel(
                    CancelOrder(m.order_id, m.account), seq, ts, CancelReason.SELF_TRADE
                )
        if stp is not SelfTradePrevention.CANCEL_MAKER:
            events.append(
                OrderCancelled(seq, ts, o.order_id, o.account, o.qty, CancelReason.SELF_TRADE)
            )
            return
    if remaining:
        engine._rest(o, remaining)
