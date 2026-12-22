"""Rebuild public CLOB books from the documented market-channel messages."""

import json

from .domain import Skip, number, timestamp


class BookStream:
    def __init__(self, assets):
        self.assets = assets  # asset ID -> (condition ID, minimum order size)
        self.books = {}
        self.trades = {}
        self.resolved_conditions = set()

    def clear(self):
        self.books.clear()
        self.trades.clear()

    def quotes(self, assets):
        return [self.books[asset] for asset in assets if asset in self.books]

    def apply(self, raw, received):
        if raw in {"PONG", "PING"}:
            return
        try:
            decoded = json.loads(raw)
            for event in decoded if isinstance(decoded, list) else [decoded]:
                self._event(event, received)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            self.clear()
            reason = str(exc) if isinstance(exc, Skip) else "invalid_market_ws_frame"
            raise Skip(reason) from None

    def _binding(self, asset, event):
        if asset not in self.assets:
            return False
        if event.get("market") != self.assets[asset][0]:
            raise Skip("market_ws_condition_mismatch")
        return True

    def _time(self, event, received):
        at = timestamp(event.get("timestamp"))
        if at > received:
            raise Skip("market_ws_clock_skew")
        return at

    def _event(self, event, received):
        kind = event.get("event_type")
        if kind == "market_resolved":
            self.resolved_conditions.add(event["market"])
            for asset in event.get("assets_ids", []):
                self.books.pop(str(asset), None)
        elif kind == "book":
            asset = str(event["asset_id"])
            if not self._binding(asset, event):
                return
            at = self._time(event, received)
            if asset in self.books and at < self.books[asset]["timestamp"]:
                raise Skip("market_ws_timestamp_regressed")
            levels = {}
            for side in ("bids", "asks"):
                levels[side] = self._levels(self._read_levels(event[side]))
            self.books[asset] = {"asset_id": asset, "market": event["market"],
                                 "timestamp": at, "received_at": received,
                                 "min_order_size": self.assets[asset][1], **levels}
        elif kind == "price_change":
            self._change(event, received)
        elif kind == "last_trade_price":
            asset = str(event["asset_id"])
            if self._binding(asset, event):
                self.trades[asset] = {"price": number(event["price"], "trade_price", 0, 1),
                                      "timestamp": self._time(event, received), "received_at": received}
        elif kind == "tick_size_change":
            asset = str(event["asset_id"])
            if self._binding(asset, event):
                raise Skip("market_ws_tick_size_changed")

    def _read_levels(self, rows):
        levels = {}
        for row in rows:
            price = number(row["price"], "book_price", .000001, .999999)
            size = number(row["size"], "book_size", 0)
            if price in levels:
                raise Skip("duplicate_price_level")
            if size:
                levels[price] = size
        return levels

    def _levels(self, levels):
        return [{"price": price, "size": size} for price, size in levels.items() if size > 0]

    def _change(self, event, received):
        at = self._time(event, received)
        expected_tops = {}
        for change in event["price_changes"]:
            asset = str(change["asset_id"])
            if not self._binding(asset, event) or asset not in self.books:
                continue  # Wait for a full snapshot after a subscription or reset.
            book = self.books[asset]
            if at < book["timestamp"]:
                raise Skip("market_ws_timestamp_regressed")
            side = {"BUY": "bids", "SELL": "asks"}[change["side"]]
            price = number(change["price"], "book_price", .000001, .999999)
            size = number(change["size"], "book_size", 0)
            levels = self._read_levels(book[side])
            levels[price] = size
            # Replace the object so a previously emitted frame stays immutable.
            self.books[asset] = book | {side: self._levels(levels), "timestamp": at,
                                        "received_at": received}
            expected_tops[asset] = change
        for asset, change in expected_tops.items():
            for side, select in (("bid", max), ("ask", min)):
                actual = select((row["price"] for row in self.books[asset][side + "s"]), default=None)
                expected = change.get("best_" + side)
                if expected in {None, ""}:
                    continue
                expected = number(expected, "best_price", 0, 1)
                empty_sentinel = 0 if side == "bid" else 1
                if actual is None and expected == empty_sentinel:
                    continue
                if expected != actual:
                    raise Skip("market_ws_top_mismatch")
