from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Protocol

from .domain import Config, Market, Skip, digest, number, timestamp, fees
from .market_state import MarketState, assess


@dataclass(frozen=True)
class Signal:
    market: Market
    outcome: str
    asset: str
    probability_up: float
    conservative_probability: float
    edge: float
    sigma_per_sqrt_second: float
    price: float
    shares: float
    fee: float
    cost: float
    reference_price: float
    at: float
    version: str
    limit_price: float
    reason: str

    def context(self):
        result = asdict(self)
        result["model_warning"] = "Uncalibrated lognormal zero-drift baseline; no proven alpha"
        return result


def reference_price(raw, market, now):
    if not isinstance(raw, dict):
        raise Skip("missing_verified_reference")
    if str(raw.get("market_id")) != market.id or raw.get("symbol") != market.symbol:
        raise Skip("reference_market_mismatch")
    if raw.get("source") != "chainlink" or raw.get("verified") is not True:
        raise Skip("reference_not_verified")
    if raw.get("feed", "spot") != market.reference_feed:
        raise Skip("reference_feed_mismatch")
    if timestamp(raw.get("window_start")) != market.start:
        raise Skip("reference_window_mismatch")
    known = timestamp(raw.get("known_at"))
    if known > now or known < market.start:
        raise Skip("reference_not_known_at_decision")
    if not isinstance(raw.get("evidence"), str) or not raw["evidence"].strip():
        raise Skip("reference_missing_evidence")
    result = number(raw.get("price_to_beat"), "reference_price", minimum=.000001)
    return result


def estimate_probability(prices, market, strike, now, config):
    points = {}
    for row in prices:
        if (row.get("symbol") != market.symbol or row.get("source") != "chainlink"
                or row.get("feed", "spot") != market.reference_feed):
            continue
        t, received = timestamp(row.get("timestamp")), timestamp(row.get("received_at"))
        # Both event time and receipt time must be known; future data is excluded.
        if t <= received <= now and now - config.vol_lookback <= t:
            value = number(row.get("value"), "underlying_price", minimum=.000001)
            if t in points and points[t] != value:
                raise Skip("conflicting_price_observation")
            points[t] = value
    series = sorted(points.items())
    if len(series) < config.min_price_points:
        raise Skip("insufficient_price_history")
    if now - series[-1][0] > config.max_price_age:
        raise Skip("stale_underlying_price")
    span = series[-1][0] - series[0][0]
    if span < config.min_price_span:
        raise Skip("insufficient_price_span")
    if any(b[0] - a[0] > config.max_price_gap for a, b in zip(series, series[1:])):
        raise Skip("price_history_gap")
    variance = sum(math.log(b[1] / a[1]) ** 2 for a, b in zip(series, series[1:])) / span
    if variance < 1e-14:
        raise Skip("degenerate_volatility")
    sigma = math.sqrt(variance)
    tau = market.end - now
    z = (math.log(series[-1][1] / strike) - .5 * variance * tau) / (sigma * math.sqrt(tau))
    p = .5 * (1 + math.erf(z / math.sqrt(2)))
    p = .5 + config.probability_shrink * (p - .5)
    return min(.95, max(.05, p)), sigma


class Strategy(Protocol):
    def evaluate(self, frame: dict, state: MarketState, config: Config) -> Signal: ...


def validate_inputs(frame, state, config):
    if state.reason:
        raise Skip(state.reason)
    strike = reference_price(frame.get("reference"), state.market, state.now)
    p_up, sigma = estimate_probability(frame.get("prices", []), state.market, strike, state.now, config)
    return strike, p_up, sigma


class LognormalBaseline:
    def evaluate(self, frame: dict, state: MarketState, config: Config) -> Signal:
        market, now, books = state.market, state.now, state.books
        strike, p_up, sigma = validate_inputs(frame, state, config)
        candidates = []
        for outcome, asset in market.assets.items():
            book = books[asset]
            ask, depth = book.asks[0]
            if ask - book.bids[0][0] > config.max_spread:
                continue
            p = p_up if outcome == "Up" else 1 - p_up
            conservative = max(0, p - config.uncertainty)
            unit_fee = ask * market.fee_rate * (1 - ask)
            edge = conservative - ask - unit_fee - config.slippage_buffer
            if edge < config.min_edge:
                continue
            # Simulate taker fills at displayed best ask, bounded to a fraction of that level.
            limit = min(.999999, ask + config.slippage_buffer)
            limit_cost = limit + limit * market.fee_rate * (1 - limit)
            shares = math.floor(min(max(0, config.trade_budget - .00001) / limit_cost,
                                    depth * config.depth_participation) * 1e6) / 1e6
            if shares < book.minimum_size:
                continue
            fee = fees(shares, ask, market.fee_rate)
            cost = shares * ask + fee
            candidates.append(Signal(market, outcome, asset, p_up, conservative, edge,
                                     sigma, ask, shares, fee, cost, strike, now, config.strategy_version,
                                     limit, "conservative_probability_above_price_fees_and_buffer"))
        if not candidates:
            raise Skip("no_edge_after_costs_or_depth")
        return max(candidates, key=lambda s: s.edge)


def input_status(frame, state, config):
    context = state.context()
    if not state.reason:
        try:
            validate_inputs(frame, state, config)
        except Skip as exc:
            context |= {"tradable": False, "reason": str(exc)}
    feed = state.market.reference_feed
    prices = [row for row in frame.get("prices", [])
              if row.get("symbol") == state.market.symbol and row.get("source") == "chainlink"
              and row.get("feed", "spot") == feed]
    if prices:
        try:
            points = [(timestamp(row.get("timestamp")), timestamp(row.get("received_at"))) for row in prices]
            latest = max((point for point in points if point[0] <= point[1] <= state.now), default=None)
            if latest:
                context["reference_price_age_seconds"] = state.now - latest[0]
                context["reference_price_latency_seconds"] = latest[1] - latest[0]
        except Skip:
            context |= {"tradable": False, "reason": "invalid_reference_timestamp"}
    return context


def analyze(frame, config: Config):
    return LognormalBaseline().evaluate(frame, assess(frame, config), config)


def entry_key(signal):
    # One entry per market, across retries, restarts, sides and changed forecasts.
    return digest({"market_id": signal.market.id, "action": "entry"})
