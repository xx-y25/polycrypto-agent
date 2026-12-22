"""Read-only market discovery, WebSocket supervision and final-result polling."""

import json
import logging
import os
import subprocess
import threading
from math import isfinite
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Full, Queue

from .client import PublicClient, append_frame, frame_from_books, price_tail, references
from .domain import Market, Skip, number
from .market_state import assess
from .stream import BookStream
from .strategy import input_status

LOG = logging.getLogger(__name__)


class MarketSocket:
    def __init__(self, assets, audit):
        self.events = Queue(maxsize=8192)
        self.stopped = threading.Event()
        script = Path(__file__).with_name("market_ws.mjs")
        # The public collector does not inherit model or exchange credentials.
        env = {key: value for key, value in os.environ.items()
               if key.startswith(("PATH", "NODE_EXTRA_CA_CERTS", "SSL_CERT_", "HTTPS_PROXY", "NO_PROXY"))}
        self.process = subprocess.Popen(["node", str(script), *assets], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        self.reader = threading.Thread(target=self._read, args=(audit,), daemon=True)
        self.reader.start()

    def _read(self, audit):
        try:
            for line in self.process.stdout:
                row = json.loads(line)
                audit(row)
                if self.stopped.is_set():
                    break
                self.events.put_nowait(row)
        except (ValueError, OSError, TypeError, Full) as exc:
            self.error = exc
        finally:
            self.stopped.set()

    def reconnect(self):
        self.process.stdin.write("RESET\n")
        self.process.stdin.flush()

    def close(self):
        self.stopped.set()
        self.process.stdin.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()


def refresh(client, slug):
    result = {}
    for raw in client.discover(slug=slug):
        try:
            market = Market.parse(raw, client.config, research_only=True)
            minimum = number(raw.get("orderMinSize"), "min_order_size", minimum=.000001)
            result[market.id] = (market, raw, minimum)
        except Skip as exc:
            LOG.warning("market %s: %s", raw.get("slug"), exc)
    return result


def run_public(config, args, emit, ledger=None):
    intervals = (args.duration, args.interval, args.discovery_interval)
    if not all(map(isfinite, intervals)) or args.duration < 0 or min(intervals[1:]) <= 0:
        raise ValueError("duration must be >= 0; intervals must be positive")
    if Path(args.raw).resolve() == Path(args.recording).resolve():
        raise ValueError("Raw and normalized recordings must use different files")
    lock = threading.Lock()

    def audit(row):
        with lock:
            append_frame(args.raw, row)

    def record(frame):
        append_frame(args.recording, frame)
        if ledger:
            emit(ledger.process(frame))

    def health(reason, *, invalidate=True):
        LOG.warning("%s", reason)
        record({"schema_version": 1, "kind": "health", "source": "polymarket",
                "observed_at": time.time(), "reason": reason, "invalidate_books": invalidate})

    client = PublicClient(config)
    client.audit = audit
    books = BookStream({})
    markets = {}
    unresolved = {}
    if ledger:
        for raw in ledger.unresolved_markets():
            market = Market.parse(raw, config, research_only=True)
            unresolved[market.id] = (market, raw)
    resolved = set()
    socket = discovery = settlement = None
    last_issue = "market_ws_waiting"
    discovery_error = None
    expected = None
    connection = None
    next_discovery = next_settlement = next_frame = 0.0
    duration_end = time.monotonic() + args.duration if args.duration else float("inf")
    health("collector_started")
    try:
        with ThreadPoolExecutor(max_workers=2) as jobs:
            while time.monotonic() < duration_end:
                clock = time.monotonic()
                now = time.time()
                window = int(now // 300) * 300
                if window != expected:
                    expected = window
                    if discovery is None:
                        next_discovery = 0.0
                if discovery is None and clock >= next_discovery:
                    discovery = jobs.submit(refresh, client, args.slug)
                    next_discovery = clock + args.discovery_interval
                if discovery and discovery.done():
                    try:
                        markets = discovery.result()
                        discovery_error = None
                        for market, raw, _ in markets.values():
                            if market.id not in resolved:
                                unresolved[market.id] = (market, raw)
                        if not any(m.start <= now < m.end for m, _, _ in markets.values()):
                            LOG.warning("current_market_not_found")
                        emit({"discovered": [{"market_id": m.id, "slug": m.slug,
                                              "start": m.start, "end": m.end, "assets": m.assets,
                                              "condition_id": m.condition_id, "reference_feed": m.reference_feed}
                                             for m, _, _ in markets.values()]})
                    except Skip as exc:
                        discovery_error = str(exc)
                        health(discovery_error)
                    discovery = None
                assets = {asset: (market.condition_id, minimum)
                          for market, _, minimum in markets.values() if market.tradable and market.end > now
                          for asset in market.assets.values()}
                if socket and socket.stopped.is_set():
                    failure = getattr(socket, "error", None)
                    if isinstance(failure, OSError):
                        raise failure
                    socket.close()
                    socket = None
                    books.clear()
                    last_issue = "market_ws_worker_stopped"
                    health(last_issue)
                    if failure is None:
                        raise ValueError("Market WebSocket worker exited; check Node.js")
                if assets != books.assets or (assets and socket is None):
                    if socket:
                        socket.close()
                    socket = MarketSocket(assets, audit) if assets else None
                    books = BookStream(assets)
                    last_issue = "market_ws_waiting"
                    connection = None
                    health("market_subscription_changed", invalidate=False)
                for _ in range(512):
                    if socket is None:
                        break
                    try:
                        row = socket.events.get_nowait()
                    except Empty:
                        break
                    if row["kind"] == "feed_reset":
                        books.clear()
                        last_issue = row["reason"]
                        connection = row["connection"] if last_issue == "market_ws_connecting" else None
                        health(last_issue)
                    elif connection is not None and connection == row.get("connection"):
                        try:
                            books.apply(row["raw"], row["received_at"])
                            last_issue = None
                        except Skip as exc:
                            last_issue = str(exc)
                            connection = None
                            health(last_issue)
                            socket.reconnect()
                            break

                if settlement and settlement.done():
                    market_id, result = settlement.result()
                    if result:
                        # Jobs can finish during processing of newer frames. Record at ingestion,
                        # retaining the independent time the HTTP response was first observed.
                        record(result | {"observed_at": time.time()})
                        resolved.add(market_id)
                        unresolved.pop(market_id, None)
                        emit({"resolved": market_id, "winner": result["winner"]})
                    settlement = None
                if settlement is None and clock >= next_settlement:
                    expired = next(((key, value) for key, value in unresolved.items()
                                    if value[0].end <= now), None)
                    if expired:
                        key, (market, raw) = expired
                        # Round robin through unresolved markets, with priority at startup to recent ones.
                        unresolved[key] = unresolved.pop(key)
                        settlement = jobs.submit(poll_resolution, client, market, raw, audit)
                        next_settlement = clock + 3

                if clock >= next_frame:
                    next_frame = clock + args.interval
                    for market, raw, _ in sorted(markets.values(), key=lambda item: item[0].start):
                        now = time.time()
                        if not market.start <= now < market.end:
                            continue
                        try:
                            prices = [row for row in price_tail(args.prices)
                                      if row.get("feed", "spot") == market.reference_feed
                                      and row.get("symbol") == market.symbol
                                      and now - config.vol_lookback <= row["timestamp"] <= now]
                            reference = references(args.references).get(market.id)
                            error = discovery_error or last_issue
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            prices, reference, error = [], None, "invalid_reference_input"
                            LOG.warning("%s: %s", error, type(exc).__name__)
                        if market.condition_id in books.resolved_conditions:
                            error = "market_ws_reported_resolution"
                        frame = frame_from_books(raw, books.quotes(market.assets.values()), prices,
                                                 reference, time.time(), data_error=error,
                                                 halt=Path(config.kill_switch).exists())
                        frame["last_trade_prices"] = {outcome: books.trades[asset]
                                                      for outcome, asset in market.assets.items()
                                                      if asset in books.trades}
                        record(frame)
                        if ledger is None:
                            view = assess(frame, config)
                            emit({"market_id": market.id, "state": input_status(frame, view, config)})
                time.sleep(min(.05, args.interval))
    finally:
        if socket:
            socket.close()
        health("collector_stopped", invalidate=False)


def poll_resolution(client, market, raw, audit):
    try:
        return market.id, client.resolution(raw)
    except Skip as exc:
        LOG.warning("resolution %s: %s", market.slug, exc)
        audit({"kind": "warning", "reason": str(exc), "slug": market.slug, "received_at": time.time()})
        return market.id, None
