"""One simulated immediate-or-cancel order after the configured delay."""

import math

from .domain import fees


def reservation(signal):
    price = signal.limit_price
    return signal.shares * price + fees(signal.shares, price, signal.market.fee_rate)


def match(signal, book, rate, participation):
    """Consume a fraction of visible asks through the limit and cancel the remainder."""
    remaining = signal["shares"]
    fills = []
    for price, depth in book.asks:
        if price > signal["limit_price"] or remaining < 1e-6:
            break
        quantity = math.floor(min(remaining, depth * participation) * 1e6 + 1e-9) / 1e6
        if quantity <= 0:
            continue
        fills.append({"price": price, "shares": quantity, "fee": fees(quantity, price, rate)})
        remaining = round(remaining - quantity, 6)
    quantity = round(sum(fill["shares"] for fill in fills), 6)
    if quantity < book.minimum_size:
        return {"status": "canceled", "reason": "insufficient_confirmed_depth", "fills": []}
    fee = round(sum(fill["fee"] for fill in fills), 5)
    principal = sum(fill["price"] * fill["shares"] for fill in fills)
    return {"status": "filled" if remaining == 0 else "partially_filled",
            "reason": "edge_and_risk_passed", "fills": fills, "filled_shares": quantity,
            "fee": fee, "cost": principal + fee, "price": principal / quantity}
