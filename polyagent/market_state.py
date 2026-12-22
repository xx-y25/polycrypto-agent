from dataclasses import dataclass

from .domain import Book, Config, Market, Skip, timestamp


@dataclass
class MarketState:
    market: Market
    now: float
    books: dict[str, Book]
    reason: str | None

    def context(self):
        metrics = {}
        for outcome, asset in self.market.assets.items():
            if asset not in self.books:
                continue
            book = self.books[asset]
            metrics[outcome] = {
                "best_bid": book.bids[0][0], "best_ask": book.asks[0][0],
                "spread": round(book.asks[0][0] - book.bids[0][0], 8),
                "bid_depth_shares": sum(size for _, size in book.bids),
                "ask_depth_shares": sum(size for _, size in book.asks),
                "book_age_seconds": self.now - book.at,
                "receive_latency_seconds": book.received_at - book.at,
            }
        return {"tradable": self.reason is None, "reason": self.reason,
                "seconds_to_end": self.market.end - self.now, "outcomes": metrics}


def assess(frame, config: Config):
    now = timestamp(frame.get("observed_at"))
    market = Market.parse(frame["market"], config, research_only=True)
    books = {}
    try:
        if frame.get("data_error"):
            raise Skip(str(frame["data_error"]))
        if not market.tradable:
            raise Skip("market_not_accepting_orders")
        if not market.reference_feed:
            raise Skip("unsupported_resolution_rule")
        if now < market.start:
            raise Skip("market_not_started")
        if market.end - now < config.min_seconds_to_end:
            raise Skip("near_expiry")
        if market.fee_rate is None:
            raise Skip("unknown_fee_schedule")
        for raw in frame.get("books", []):
            book = Book.parse(raw, market, now, config.max_book_age)
            if book.asset in books:
                raise Skip("duplicate_book_asset")
            books[book.asset] = book
        if set(books) != set(market.assets.values()):
            raise Skip("missing_outcome_book")
    except Skip as exc:
        return MarketState(market, now, books, str(exc))
    return MarketState(market, now, books, None)
