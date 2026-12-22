from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .domain import Market, Skip, array, number

GAMMA = "https://gamma-api.polymarket.com"


class PublicClient:
    """Only fixed, public read endpoints. This adapter cannot submit orders."""
    def __init__(self, config):
        self.config = config
        self.audit = None

    def get(self, host, path, params):
        if host != GAMMA:
            raise ValueError("Unsupported API host")
        url = host + path + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"User-Agent": "polycrypto-agent/0.1"})
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=8) as response:
                    raw = response.read().decode()
                    received = time.time()
                    status = response.status
                    if self.audit:
                        self.audit({"kind": "http_raw", "url": url, "status": status,
                                    "received_at": received, "raw": raw})
                    return json.loads(raw)
            except urllib.error.HTTPError as exc:
                if exc.code not in {429, 500, 502, 503, 504} or attempt:
                    raise Skip(f"public_api_http_{exc.code}") from None
            except (OSError, ValueError):
                if attempt:
                    raise Skip("public_api_connection_or_json_error") from None
            time.sleep(.5)
        raise Skip("public_api_unavailable")

    def discover(self, now=None, slug=None):
        now = time.time() if now is None else now
        start = int(now // 300) * 300
        slugs = [slug] if slug else [f"btc-updown-5m-{t}" for t in (start, start + 300)]
        results = []
        for candidate in slugs:
            try:
                results.append(self.market_by_slug(candidate))
            except Skip as exc:
                if str(exc) != "public_api_http_404":
                    raise
                if self.audit:
                    self.audit({"kind": "warning", "reason": "market_not_found",
                                "slug": candidate, "received_at": time.time()})
        return results

    def market_by_slug(self, slug):
        if not re.fullmatch(r"btc-updown-5m-\d{10}", slug):
            raise Skip("unsupported_market_slug")
        path = "/markets/slug/" + slug
        raw = self.get(GAMMA, path, {})
        if not isinstance(raw, dict) or raw.get("slug") != slug:
            raise Skip("unexpected_gamma_response")
        return raw

    def resolution(self, raw_market):
        market = Market.parse(raw_market, self.config, research_only=True)
        if time.time() < market.end:
            return None
        raw = self.market_by_slug(market.slug)
        refreshed = Market.parse(raw, self.config, research_only=True)
        if ((refreshed.id, refreshed.condition_id, refreshed.assets, refreshed.end)
                != (market.id, market.condition_id, market.assets, market.end)):
            raise Skip("resolution_market_mismatch")
        # A closed quote or provisional winner is insufficient.
        if raw.get("closed") is not True or raw.get("umaResolutionStatus") != "resolved":
            return None
        prices = [number(value, "outcome_payout", minimum=0, maximum=1)
                  for value in array(raw.get("outcomePrices"))]
        if sorted(prices) != [0, 1]:
            raise Skip("unsupported_nonbinary_resolution")
        outcomes = array(raw["outcomes"])
        known = time.time()
        return {"schema_version": 1, "kind": "resolution", "source": "polymarket",
                "market_id": market.id, "market_end": market.end, "condition_id": market.condition_id,
                "observed_at": known, "known_at": known, "winner": outcomes[prices.index(1)],
                "verified": True, "evidence": GAMMA + "/markets/slug/" + market.slug,
                "raw_resolution": raw}


def frame_from_books(raw_market, books, prices, reference, now, *, data_error=None, halt=False):
    return {"schema_version": 1, "kind": "frame", "source": "polymarket", "observed_at": now,
            "market": raw_market, "books": books, "prices": prices, "reference": reference,
            "data_error": data_error, "halt": halt}


def price_tail(path, max_bytes=8_000_000):
    """Read only complete JSONL records. A reconnect/gap invalidates preceding prices."""
    if not path or not Path(path).exists():
        return []
    with Path(path).open("rb") as stream:
        stream.seek(0, 2)
        size = stream.tell()
        start = max(0, size - max_bytes)
        stream.seek(start)
        if start:
            stream.readline()
        lines = stream.read().splitlines(keepends=True)
    result = []
    for line in lines:
        if not line.endswith(b"\n"):
            continue  # Concurrent recorder may still be writing its last record.
        row = json.loads(line)
        if row.get("kind") == "gap":
            result.clear()
        elif row.get("kind") == "price":
            result.append(row)
    return result


def references(path):
    if not path or not Path(path).exists():
        return {}
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, list):
        raise ValueError("References file must contain a JSON array")
    result = {}
    for row in raw:
        key = str(row["market_id"])
        if key in result:
            raise ValueError("Duplicate market reference")
        result[key] = row
    return result


def append_frame(path, frame):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(frame, ensure_ascii=False, allow_nan=False) + "\n")
