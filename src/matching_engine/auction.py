"""Where a call auction clears: the single price that trades the most."""

from __future__ import annotations

import itertools

from matching_engine.book import OrderBook


def clearing_price(book: OrderBook, reference: int) -> int:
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

    return prices[min(range(len(prices)), key=rank)]
