"""Deterministic synthetic fixtures. These do not measure strategy profitability."""
import copy
import math


def frames():
    start = 1793750400  # 2026-11-04 00:00:00 UTC; never depends on host timezone.
    now = start + 150
    prices = []
    price = 100000.0
    for i in range(151):
        # Nonzero realized volatility with a small positive displacement.
        price *= math.exp(.00012 * math.sin(i * 1.7) + .000003)
        prices.append({"kind": "price", "symbol": "BTC", "source": "chainlink",
                       "timestamp": start + i, "received_at": start + i, "value": price})
    raw = {"id": "demo-btc-5m", "conditionId": "demo-condition",
           "slug": f"btc-updown-5m-{start}", "question": "SYNTHETIC BTC Up or Down 5m",
           "description": 'Synthetic fixture. This market will resolve to "Up" if the Bitcoin '
                          'price at the end is greater than or equal to the price at the '
                          'beginning. Otherwise it resolves to "Down". '
                          'Source: https://data.chain.link/streams/btc-usd',
           "active": True, "closed": False, "acceptingOrders": True, "enableOrderBook": True,
           "endDate": start + 300, "outcomes": '["Up","Down"]',
           "clobTokenIds": '["101","102"]', "feesEnabled": True,
           "feeSchedule": {"rate": .07, "exponent": 1, "takerOnly": True}}
    def book(asset, bid, ask):
        return {"asset_id": asset, "market": "demo-condition", "timestamp": now * 1000,
                "min_order_size": "5", "bids": [{"price": str(bid), "size": "2000"}],
                "asks": [{"price": str(ask), "size": "2000"}]}
    frame = {"schema_version": 1, "kind": "frame", "source": "synthetic",
             "observed_at": now, "market": raw,
             "books": [book("101", .39, .41), book("102", .57, .59)], "prices": prices,
             "reference": {"market_id": raw["id"], "symbol": "BTC", "source": "chainlink",
                           "verified": True, "window_start": start, "known_at": start,
                           "price_to_beat": 100000, "evidence": "synthetic opening reference"}}
    duplicate_signal = copy.deepcopy(frame)
    duplicate_signal["observed_at"] += 1
    result = {"schema_version": 1, "kind": "resolution", "source": "synthetic",
              "observed_at": start + 310, "known_at": start + 310,
              "market_id": raw["id"], "winner": "Up", "verified": True,
              "evidence": "synthetic resolution; not an actual market outcome"}
    return [frame, duplicate_signal, result]


def demonstration():
    for index, (winner, confirmed_depth, confirmation) in enumerate([
        ("Up", "2000", True),
        ("Down", "140", True),
        ("Down", "2000", True),
        ("Up", "2000", False),
        ("Up", "2000", True),
    ]):
        decision, later, resolution = frames()
        market_id = f"demo-btc-5m-{index + 1}"
        start = decision["reference"]["window_start"] + index * 300
        for frame in (decision, later):
            frame["observed_at"] += index * 300
            frame["market"].update(id=market_id, slug=f"btc-updown-5m-{start}", endDate=start + 300)
            frame["market"]["conditionId"] = f"demo-condition-{index + 1}"
            frame["market"]["clobTokenIds"] = [str(101 + index * 2), str(102 + index * 2)]
            frame["market"]["feeSchedule"]["rate"] = .05
            for asset, book in zip(frame["market"]["clobTokenIds"], frame["books"]):
                book.update(asset_id=asset, market=frame["market"]["conditionId"],
                            timestamp=frame["observed_at"] * 1000, received_at=frame["observed_at"])
            frame["reference"].update(market_id=market_id, window_start=start, known_at=start)
            for price in frame["prices"]:
                price["timestamp"] += index * 300
                price["received_at"] += index * 300
            frame["halt"] = False
        later["books"][0]["asks"][0]["size"] = confirmed_depth
        yield decision
        if confirmation:
            yield later
        else:
            yield {"schema_version": 1, "kind": "health", "source": "synthetic",
                   "observed_at": later["observed_at"], "reason": "synthetic_stream_disconnected"}
        if index == 4:
            duplicate = copy.deepcopy(later)
            duplicate["observed_at"] += .1
            yield duplicate
        yield resolution | {"market_id": market_id, "winner": winner, "market_end": start + 300,
                            "observed_at": start + 310, "known_at": start + 310}
