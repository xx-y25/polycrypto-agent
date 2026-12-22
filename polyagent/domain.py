from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path


class Skip(ValueError):
    """A recorded, expected reason to abstain from trading."""


def number(value, name="number", minimum=None, maximum=None):
    if isinstance(value, bool):
        raise Skip(f"invalid_{name}")
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise Skip(f"invalid_{name}") from None
    if not math.isfinite(result):
        raise Skip(f"invalid_{name}")
    if minimum is not None and result < minimum:
        raise Skip(f"invalid_{name}")
    if maximum is not None and result > maximum:
        raise Skip(f"invalid_{name}")
    return result


def timestamp(value):
    if isinstance(value, str) and "T" in value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone required")
            return parsed.timestamp()
        except ValueError:
            raise Skip("invalid_timestamp") from None
    result = number(value, "timestamp", minimum=1)
    return result / 1000 if result > 100_000_000_000 else result


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def day(t):
    return datetime.fromtimestamp(t, timezone.utc).date().isoformat()


def array(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise Skip("invalid_array") from None
    if not isinstance(value, list):
        raise Skip("invalid_array")
    return value


@dataclass(frozen=True)
class Config:
    mode: str = "paper"
    symbols: list[str] = field(default_factory=lambda: ["BTC"])
    windows_minutes: list[int] = field(default_factory=lambda: [5])
    initial_cash: float = 10000
    trade_budget: float = 25
    market_budget: float = 25
    symbol_budget: float = 75
    total_budget: float = 75
    max_daily_loss: float = .02
    max_drawdown: float = .05
    strategy_version: str = "btc5m-lognormal-v1"
    execution_delay: float = .25
    confirmation_timeout: float = 4
    min_edge: float = .04
    uncertainty: float = .06
    probability_shrink: float = .8
    max_spread: float = .04
    depth_participation: float = .1
    slippage_buffer: float = .005
    min_seconds_to_end: float = 30
    max_book_age: float = 5
    max_price_age: float = 5
    max_mark_age: float = 30
    vol_lookback: float = 600
    min_price_points: int = 60
    min_price_span: float = 120
    max_price_gap: float = 10
    kill_switch: str = ".halt"
    openai: dict = field(default_factory=lambda: {
        "timeout": 20})

    def __post_init__(self):
        if self.mode != "paper":
            raise ValueError("Only mode=paper is implemented")
        if self.symbols != ["BTC"] or self.windows_minutes != [5]:
            raise ValueError("This version supports only BTC 5-minute markets")
        positive = ["initial_cash", "trade_budget", "market_budget", "symbol_budget",
                    "total_budget", "min_seconds_to_end", "max_book_age", "max_price_age",
                    "max_mark_age", "vol_lookback", "min_price_span", "max_price_gap",
                    "confirmation_timeout"]
        for key in positive:
            if number(getattr(self, key), key, minimum=0) == 0:
                raise ValueError(f"{key} must be positive")
        for key in ["max_daily_loss", "max_drawdown", "min_edge", "uncertainty",
                    "probability_shrink", "max_spread", "depth_participation"]:
            value = number(getattr(self, key), key, minimum=0, maximum=1)
            if value == 0:
                raise ValueError(f"{key} must be > 0")
        if not isinstance(self.strategy_version, str) or not self.strategy_version.strip():
            raise ValueError("strategy_version must be a nonempty string")
        number(self.execution_delay, "execution_delay", minimum=0, maximum=60)
        number(self.slippage_buffer, "slippage_buffer", minimum=0, maximum=.2)
        if type(self.min_price_points) is not int or self.min_price_points < 3:
            raise ValueError("min_price_points must be an integer >= 3")
        if self.min_price_span > self.vol_lookback:
            raise ValueError("min_price_span exceeds vol_lookback")
        if not isinstance(self.kill_switch, str) or not self.kill_switch:
            raise ValueError("kill_switch must be a file path")
        unknown_review = set(self.openai) - {"timeout"}
        if unknown_review:
            raise ValueError(f"Unknown openai config keys: {sorted(unknown_review)}")
        for key in ["timeout"]:
            if number(self.openai.get(key), key, minimum=0) == 0:
                raise ValueError(f"openai.{key} must be positive")

    @classmethod
    def load(cls, path):
        data = tomllib.loads(Path(path).read_text())
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"Unknown config keys: {sorted(unknown)}")
        if "openai" in data:
            data["openai"] = cls().openai | data["openai"]
        return cls(**data)


@dataclass(frozen=True)
class Market:
    id: str
    slug: str
    condition_id: str
    symbol: str
    start: float
    end: float
    assets: dict[str, str]
    fee_rate: float | None
    question: str
    description: str
    reference_feed: str | None
    tradable: bool

    @classmethod
    def parse(cls, raw, config, *, research_only=False):
        slug = raw.get("slug", "")
        match = re.fullmatch(r"(btc)-updown-(5)m-(\d{10})", slug)
        if not match:
            raise Skip("unsupported_market_slug")
        symbol, minutes, start = match[1].upper(), int(match[2]), int(match[3])
        if symbol not in config.symbols or minutes not in config.windows_minutes:
            raise Skip("market_outside_universe")
        end = timestamp(raw.get("endDate"))
        if abs(end - (start + minutes * 60)) > 2:
            raise Skip("window_end_mismatch")
        if raw.get("eventStartTime") is not None and abs(timestamp(raw["eventStartTime"]) - start) > 2:
            raise Skip("window_start_mismatch")
        tradable = (raw.get("active") is True and raw.get("closed") is False
                    and raw.get("acceptingOrders") is True and raw.get("enableOrderBook") is True)
        if not tradable and not research_only:
            raise Skip("market_not_accepting_orders")
        description = str(raw.get("description", ""))
        rule = description.lower()
        expected_stream = f"data.chain.link/streams/{symbol.lower()}-usd"
        source = str(raw.get("resolutionSource") or "").lower().rstrip("/")
        is_twap = any(term in rule for term in ("twap", "time-weighted"))
        feed = None
        if ("greater than or equal to" in rule and "beginning" in rule and "otherwise" in rule
                and expected_stream in rule):
            expected_url = "https://" + expected_stream + ("-twap-60s-streams" if is_twap else "")
            if (not source or source == expected_url) and expected_url in rule:
                feed = "twap60" if is_twap else "spot"
        if not feed and not research_only:
            raise Skip("unsupported_resolution_rule")
        labels = array(raw.get("outcomes"))
        if len(labels) != 2 or set(labels) != {"Up", "Down"}:
            raise Skip("unsupported_outcomes")
        version = raw.get("version")
        if version not in (None, "ctf", "v1", "v2"):
            raise Skip("unsupported_protocol")
        ids = array(raw.get("positionIds") if version == "v2" else raw.get("clobTokenIds"))
        if len(ids) != 2 or any(not str(i).isdigit() for i in ids) or str(ids[0]) == str(ids[1]):
            raise Skip("invalid_asset_ids")
        rate = None
        if raw.get("feesEnabled") is False:
            rate = 0.0
        elif raw.get("feesEnabled") is True:
            schedule = raw.get("feeSchedule") or {}
            # Only documented exponent=1 curve is supported. Unknown fees abstain.
            if schedule.get("exponent") == 1:
                rate = number(schedule.get("rate"), "fee_rate", minimum=0, maximum=1)
        market_id = str(raw.get("id", ""))
        condition = raw.get("conditionId")
        if not market_id or not isinstance(condition, str) or not condition:
            raise Skip("missing_market_identifiers")
        return cls(market_id, slug, condition, symbol, float(start), end,
                   dict(zip(labels, map(str, ids))), rate,
                   str(raw.get("question", slug)), description, feed, tradable)


@dataclass(frozen=True)
class Book:
    asset: str
    at: float
    received_at: float
    bids: list[tuple[float, float]]
    asks: list[tuple[float, float]]
    minimum_size: float
    raw: dict

    @classmethod
    def parse(cls, raw, market, now, max_age):
        asset = str(raw.get("asset_id", ""))
        if asset not in market.assets.values() or raw.get("market") != market.condition_id:
            raise Skip("book_market_mismatch")
        at = timestamp(raw.get("timestamp"))
        received_at = timestamp(raw.get("received_at", at))
        if not at <= received_at <= now or now - at > max_age:
            raise Skip("stale_or_future_book")
        def levels(key, reverse):
            merged = {}
            for row in array(raw.get(key, [])):
                if not isinstance(row, dict):
                    raise Skip("invalid_book_level")
                p = number(row.get("price"), "book_price", minimum=.000001, maximum=.999999)
                q = number(row.get("size"), "book_size", minimum=0)
                if q:
                    merged[p] = merged.get(p, 0) + q
            return sorted(merged.items(), reverse=reverse)
        bids, asks = levels("bids", True), levels("asks", False)
        if not bids or not asks:
            raise Skip("empty_book")
        if bids[0][0] >= asks[0][0]:
            raise Skip("crossed_book")
        minimum = number(raw.get("min_order_size"), "min_order_size", minimum=.000001)
        return cls(asset, at, received_at, bids, asks, minimum, raw)


def fees(shares, price, rate):
    if rate is None:
        raise Skip("unknown_fee_schedule")
    return round(shares * rate * price * (1 - price), 5)
