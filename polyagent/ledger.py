from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from .domain import Book, Market, Skip, day, digest, fees, number, timestamp
from .execution import match, reservation
from .market_state import assess
from .metrics import backtest_metrics
from .strategy import LognormalBaseline, entry_key, validate_inputs


class Ledger:
    def __init__(self, path, config, strategy=None, *, read_only=False):
        self.config = config
        self.strategy = strategy or LognormalBaseline()
        if read_only:
            self.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro",
                                     uri=True, isolation_level=None, timeout=15)
            self.db.row_factory = sqlite3.Row
            return
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS frames (id TEXT PRIMARY KEY, at REAL NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS books (asset TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions (
                id TEXT PRIMARY KEY, market_id TEXT NOT NULL, symbol TEXT NOT NULL,
                outcome TEXT NOT NULL, asset TEXT NOT NULL, shares REAL NOT NULL,
                cost REAL NOT NULL, fee_rate REAL NOT NULL, opened_at REAL NOT NULL,
                end_at REAL NOT NULL, closed_at REAL, payout REAL, pnl REAL);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, at REAL NOT NULL, market_id TEXT NOT NULL,
                action TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, market_id TEXT,
                action TEXT NOT NULL, reason TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS order_events (
                id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, at REAL NOT NULL,
                status TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS fills (
                order_id TEXT NOT NULL, level INTEGER NOT NULL, at REAL NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(order_id,level));
            CREATE TABLE IF NOT EXISTS resolutions (
                market_id TEXT PRIMARY KEY, at REAL NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS seen_markets (
                id TEXT PRIMARY KEY, ends_at REAL NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS market_windows (
                starts_at REAL PRIMARY KEY, order_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS equity_curve (
                frame_id TEXT PRIMARY KEY, at REAL NOT NULL, equity REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, market_id TEXT NOT NULL, data TEXT NOT NULL);
        """)
        with self.transaction():
            row = self.db.execute("SELECT data FROM state WHERE id=1").fetchone()
            if row is None:
                self.save_state(dict(initial=config.initial_cash, cash=config.initial_cash,
                                     equity=config.initial_cash, peak=config.initial_cash,
                                     day_start=config.initial_cash, day=None, halted=False,
                                     last_time=0, source=None, mark_warnings=[]))
            elif json.loads(row[0])["initial"] != config.initial_cash:
                raise ValueError("initial_cash differs from this ledger; use a new database")

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def state(self):
        return json.loads(self.db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])

    def save_state(self, state):
        self.db.execute("INSERT OR REPLACE INTO state VALUES(1, ?)", (json.dumps(state),))

    def positions(self, opened_only=False):
        query = "SELECT * FROM positions" + (" WHERE closed_at IS NULL" if opened_only else "")
        return [dict(r) for r in self.db.execute(query)]

    def decision(self, at, market, action, reason, data=None):
        payload = {"at": at, "market_id": market, "action": action, "reason": reason,
                   "data": data or {}}
        self.db.execute("INSERT INTO decisions(at,market_id,action,reason,data) VALUES(?,?,?,?,?)",
                        (at, market, action, reason, json.dumps(data or {}, allow_nan=False)))
        return payload

    def _mark(self, state, now):
        value, warnings = 0.0, []
        for position in self.positions(True):
            row = self.db.execute("SELECT data FROM books WHERE asset=?", (position["asset"],)).fetchone()
            remaining = position["shares"]
            if row:
                raw = json.loads(row[0])
                age = now - timestamp(raw["timestamp"])
                if 0 <= age <= self.config.max_mark_age:
                    for level in sorted(raw["bids"], key=lambda r: float(r["price"]), reverse=True):
                        qty = min(remaining, float(level["size"]))
                        price = float(level["price"])
                        value += qty * price - fees(qty, price, position["fee_rate"])
                        remaining -= qty
                        if remaining <= 1e-8:
                            break
            if remaining > 1e-8:
                warnings.append(f"{position['market_id']}:unpriced_shares={remaining:.6f}")
        # Missing or stale exit liquidity is valued at zero, never at a fabricated midpoint.
        equity = round(state["cash"] + value, 8)
        if state["day"] != day(now):
            state["day"], state["day_start"] = day(now), state["equity"]
        state["equity"] = equity
        state["peak"] = max(state["peak"], equity)
        state["mark_warnings"] = warnings
        if (equity <= state["day_start"] * (1 - self.config.max_daily_loss)
                or equity <= state["peak"] * (1 - self.config.max_drawdown)):
            state["halted"] = True

    def verify_config(self):
        stored = self.state().get("config")
        if stored and stored != asdict(self.config):
            raise ValueError("Config changed; replay with a new database for reproducible results")

    def process(self, frame):
        if frame.get("schema_version") != 1:
            raise ValueError("Unsupported recording schema")
        if frame.get("source") not in {"synthetic", "polymarket"}:
            raise ValueError("Recording must declare source=synthetic or polymarket")
        now = timestamp(frame.get("observed_at"))
        frame_id = digest(frame)
        with self.transaction():
            state = self.state()
            effective_config = asdict(self.config)
            if state.get("config") and state["config"] != effective_config:
                raise ValueError("Config changed; replay with a new database for reproducible results")
            state["config"] = effective_config
            if state["source"] is not None and state["source"] != frame["source"]:
                raise ValueError("Synthetic and real recordings must use separate databases")
            if self.db.execute("SELECT 1 FROM frames WHERE id=?", (frame_id,)).fetchone():
                return {"action": "skip", "reason": "duplicate_frame", "at": now}
            if now < state["last_time"]:
                raise ValueError("Out-of-order recording; use a fresh database for replay")
            state["source"] = frame["source"]
            self.db.execute("INSERT INTO frames VALUES(?,?,?)", (frame_id, now, json.dumps(frame)))
            if frame.get("kind") == "resolution":
                result = self._settle(frame, state, now)
            elif frame.get("kind") == "frame":
                result = self._process_market(frame, state, now)
            elif frame.get("kind") == "health":
                reason = str(frame.get("reason") or "data_unavailable")
                if frame.get("invalidate_books", True):
                    self.db.execute("DELETE FROM books")
                for pending in self.pending_orders():
                    self._finish_order(pending, state, now, "unconfirmed", reason)
                self._mark(state, now)
                result = self.decision(now, None, "skip", reason)
            else:
                raise ValueError("Unsupported recording kind")
            self.db.execute("INSERT INTO equity_curve VALUES(?,?,?)", (frame_id, now, state["equity"]))
            state["last_time"] = now
            self.save_state(state)
            return result

    def unresolved_markets(self):
        rows = self.db.execute("""SELECT data FROM seen_markets
                                  WHERE id NOT IN (SELECT market_id FROM resolutions)
                                  ORDER BY ends_at DESC""")
        return [json.loads(row["data"]) for row in rows]

    def pending_orders(self):
        rows = self.db.execute("""SELECT id, data FROM orders WHERE action='BUY'
                                  AND json_extract(data, '$.status')='pending'""")
        return [json.loads(row["data"]) | {"id": row["id"]} for row in rows]

    def _record_order(self, order, now, reason):
        detail = json.dumps(order, allow_nan=False)
        self.db.execute("UPDATE orders SET data=? WHERE id=?", (detail, order["id"]))
        self.db.execute("INSERT INTO order_events(order_id,at,status,data) VALUES(?,?,?,?)",
                        (order["id"], now, order["status"], json.dumps({"reason": reason})))

    def _finish_order(self, order, state, now, status, reason, execution=None):
        order = order | {"status": status, "updated_at": now, "execution_reason": reason}
        if execution and status in {"filled", "partially_filled"}:
            order |= execution
            key, market = order["id"], order["market"]
            self.db.execute("""INSERT INTO positions
                (id,market_id,symbol,outcome,asset,shares,cost,fee_rate,opened_at,end_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (key, market["id"], market["symbol"], order["outcome"], order["asset"],
                 order["filled_shares"], order["cost"], market["fee_rate"], now, market["end"]))
            for level, fill in enumerate(order["fills"]):
                self.db.execute("INSERT INTO fills VALUES(?,?,?,?)", (key, level, now, json.dumps(fill)))
            state["cash"] = round(state["cash"] - order["cost"], 8)
            action = "paper_buy"
        else:
            order |= {"fills": [], "filled_shares": 0, "fee": 0, "cost": 0}
            action = "paper_order_closed"
        self._record_order(order, now, reason)
        self._mark(state, now)
        return self.decision(now, order["market"]["id"], action, reason, order)

    def _confirm(self, order, frame, view, state, now, stopped):
        if stopped:
            return self._finish_order(order, state, now, "canceled", stopped)
        if now >= order["market"]["end"] or now > order["expires_at"]:
            return self._finish_order(order, state, now, "unconfirmed", "confirmation_timeout")
        if view is None or view.reason:
            return self._finish_order(order, state, now, "unconfirmed",
                                      view.reason if view else "quote_unavailable")
        try:
            strike, _, _ = validate_inputs(frame, view, self.config)
        except Skip as exc:
            return self._finish_order(order, state, now, "unconfirmed", str(exc))
        if (view.market.condition_id != order["market"]["condition_id"]
                or view.market.assets.get(order["outcome"]) != order["asset"]
                or view.market.fee_rate != order["market"]["fee_rate"]
                or strike != order["reference_price"]):
            return self._finish_order(order, state, now, "unconfirmed", "market_parameters_changed")
        market_id = view.market.id
        if now < order["eligible_at"]:
            return self.decision(now, market_id, "skip", "order_pending", view.context())
        book = view.books[order["asset"]]
        if self.config.execution_delay and min(book.at, book.received_at) < order["eligible_at"]:
            return self.decision(now, market_id, "skip", "awaiting_post_delay_quote", view.context())
        execution = match(order, book, view.market.fee_rate, self.config.depth_participation)
        if execution.get("cost", 0) > min(order["reserved_cost"], state["cash"]) + 1e-8:
            return self._finish_order(order, state, now, "canceled", "execution_budget_exceeded")
        return self._finish_order(order, state, now, execution["status"], execution["reason"], execution)

    def _process_market(self, frame, state, now):
        market_id = str(frame.get("market", {}).get("id", ""))
        context = {}
        view = None
        error = None
        try:
            view = assess(frame, self.config)
            context = view.context()
            self.db.execute("INSERT OR REPLACE INTO seen_markets VALUES(?,?,?)",
                            (market_id, view.market.end, json.dumps(frame["market"])))
            if frame.get("data_error"):
                raise Skip(str(frame["data_error"]))
            # Stage all usable quotes before replacing either side of a market.
            updates = []
            for raw in frame.get("books", []):
                book = Book.parse(raw, view.market, now, self.config.max_mark_age)
                row = self.db.execute("SELECT data FROM books WHERE asset=?", (book.asset,)).fetchone()
                if row and timestamp(json.loads(row[0])["timestamp"]) > book.at:
                    raise Skip("book_timestamp_regressed")
                updates.append((book.asset, json.dumps(raw)))
            if len({asset for asset, _ in updates}) != len(updates):
                raise Skip("duplicate_book_asset")
            self.db.executemany("INSERT OR REPLACE INTO books VALUES(?,?)", updates)
        except (Skip, KeyError, TypeError, AttributeError) as exc:
            error = str(exc) if isinstance(exc, Skip) else "malformed_frame"
            if view:
                self.db.executemany("DELETE FROM books WHERE asset=?",
                                    [(asset,) for asset in view.market.assets.values()])
            context |= {"tradable": False, "reason": error}
        self._mark(state, now)
        stopped = ("drawdown_halted" if state["halted"] else
                   "kill_switch_active" if frame.get("halt", Path(self.config.kill_switch).exists()) else None)
        pending = self.pending_orders()
        for order in pending:
            if order["market"]["id"] == market_id:
                return self._confirm(order, frame, None if error else view, state, now, stopped)
            if now > order["expires_at"] or stopped:
                self._finish_order(order, state, now, "canceled" if stopped else "unconfirmed",
                                   stopped or "confirmation_timeout")
        try:
            if stopped:
                raise Skip(stopped)
            if self.pending_orders():
                raise Skip("unconfirmed_order_pending")
            if error:
                raise Skip(error)
            signal = self.strategy.evaluate(frame, view, self.config)
            key = entry_key(signal)
            if (self.db.execute("SELECT 1 FROM orders WHERE id=?", (key,)).fetchone()
                    or self.db.execute("SELECT 1 FROM market_windows WHERE starts_at=?",
                                       (signal.market.start,)).fetchone()):
                raise Skip("market_already_entered")
            positions = self.positions(True)
            gross = sum(p["cost"] for p in positions)
            symbol = sum(p["cost"] for p in positions if p["symbol"] == signal.market.symbol)
            market_cost = sum(p["cost"] for p in positions if p["market_id"] == market_id)
            budget = min(state["cash"], self.config.trade_budget, self.config.total_budget - gross,
                         self.config.symbol_budget - symbol, self.config.market_budget - market_cost)
            reserved_cost = reservation(signal)
            context["signal"] = signal.context()
            if reserved_cost > budget + 1e-8:
                raise Skip("exposure_or_cash_limit")
            order = signal.context() | {
                "id": key, "status": "pending", "reserved_cost": reserved_cost,
                "quoted_price": signal.price, "estimated_fee": signal.fee, "estimated_cost": signal.cost,
                "market_state": context,
                "eligible_at": now + self.config.execution_delay,
                "expires_at": now + self.config.execution_delay + self.config.confirmation_timeout,
            }
            self.db.execute("INSERT INTO orders VALUES(?,?,?,?,?)",
                            (key, now, market_id, "BUY", json.dumps(order, allow_nan=False)))
            self.db.execute("INSERT INTO market_windows VALUES(?,?)", (signal.market.start, key))
            self._record_order(order, now, "submitted_for_simulation")
            if not self.config.execution_delay:
                return self._confirm(order, frame, view, state, now, stopped)
            return self.decision(now, market_id, "paper_order_pending", "submitted_for_simulation", order)
        except (Skip, KeyError, TypeError, AttributeError) as exc:
            reason = str(exc) if isinstance(exc, Skip) else "malformed_frame"
            if reason not in {"market_already_entered", "no_edge_after_costs_or_depth",
                              "exposure_or_cash_limit", "kill_switch_active", "drawdown_halted"}:
                context |= {"tradable": False, "reason": reason}
            return self.decision(now, market_id, "skip", reason, context)

    def _settle(self, frame, state, now):
        market = str(frame.get("market_id", ""))
        winner = frame.get("winner")
        if (winner not in {"Up", "Down"} or frame.get("verified") is not True
                or not isinstance(frame.get("evidence"), str) or not frame["evidence"].strip()
                or timestamp(frame.get("known_at")) > now):
            raise ValueError("Resolution needs a verified winner, evidence and known_at <= observed_at")
        positions = [p for p in self.positions(True) if p["market_id"] == market]
        end = timestamp(frame["market_end"]) if "market_end" in frame else None
        known_at = timestamp(frame["known_at"])
        if (end and known_at < end) or any(known_at < p["end_at"] for p in positions):
            raise ValueError("Cannot settle before the market window ends")
        prior = self.db.execute("SELECT data FROM resolutions WHERE market_id=?", (market,)).fetchone()
        if prior:
            if json.loads(prior["data"])["winner"] != winner:
                raise ValueError("Conflicting final resolution")
            return self.decision(now, market, "skip", "already_settled")
        self.db.execute("INSERT INTO resolutions VALUES(?,?,?)", (market, now, json.dumps(frame)))
        for order in self.pending_orders():
            if order["market"]["id"] == market:
                self._finish_order(order, state, now, "unconfirmed", "market_resolved_without_quote")
        if not positions:
            self._mark(state, now)
            return self.decision(now, market, "record_resolution", "verified_resolution")
        payout = 0.0
        for p in positions:
            value = p["shares"] if p["outcome"] == winner else 0.0
            payout += value
            self.db.execute("UPDATE positions SET closed_at=?,payout=?,pnl=? WHERE id=?",
                            (now, value, value - p["cost"], p["id"]))
        state["cash"] = round(state["cash"] + payout, 8)
        self.db.execute("INSERT INTO orders VALUES(?,?,?,?,?)",
                        ("settle:" + market, now, market, "SETTLE", json.dumps(frame)))
        self._mark(state, now)
        return self.decision(now, market, "paper_settle", "verified_resolution", {"payout": payout})

    def report(self, start=None, end=None):
        self.db.execute("BEGIN")
        try:
            return self._report(start, end)
        finally:
            self.db.rollback()

    def _report(self, start, end):
        decisions = [dict(r) for r in self.db.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 100")]
        for row in decisions:
            row["data"] = json.loads(row["data"])
        orders = [dict(row) for row in self.db.execute("SELECT * FROM orders WHERE action='BUY' ORDER BY at,id")]
        for order in orders:
            order["data"] = json.loads(order["data"])
        positions = self.positions()
        equity = [(row["at"], row["equity"]) for row in self.db.execute(
            "SELECT at,equity FROM equity_curve ORDER BY at,rowid")]
        return {"mode": "paper", "state": self.state(), "positions": positions,
                "orders": orders,
                "order_events": [dict(row) for row in self.db.execute("SELECT * FROM order_events ORDER BY id")],
                "fills": [dict(row) | {"data": json.loads(row["data"])} for row in self.db.execute(
                    "SELECT * FROM fills ORDER BY at,order_id,level")],
                "resolutions": [json.loads(row[0]) for row in self.db.execute("SELECT data FROM resolutions ORDER BY at")],
                "metrics": backtest_metrics(orders, positions, equity, self.state()["initial"], start, end),
                "order_count": self.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
                "frame_count": self.db.execute("SELECT COUNT(*) FROM frames").fetchone()[0],
                "review_calls": self.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],
                "decisions": decisions}
