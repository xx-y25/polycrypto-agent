import copy
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from polyagent.client import GAMMA, PublicClient
from polyagent.demo import demonstration, frames
from polyagent.domain import Config, Market, Skip
from polyagent.ledger import Ledger
from polyagent.market_state import assess
from polyagent.strategy import analyze
from polyagent.stream import BookStream


class BTC5mTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = replace(Config(), kill_switch=str(Path(self.tmp.name) / ".halt"))
        self.ledger = Ledger(":memory:", self.config)
        self.addCleanup(self.ledger.close)
        self.first, self.second, self.resolution = list(demonstration())[:3]

    def test_default_scope_and_budget(self):
        config = Config.load(Path(__file__).parents[1] / "config.toml")
        self.assertEqual((config.symbols, config.windows_minutes, config.trade_budget), (["BTC"], [5], 25))
        state = assess(self.first, self.config).context()
        self.assertTrue(state["tradable"])
        self.assertEqual(state["outcomes"]["Up"]["spread"], .02)
        self.assertEqual(state["outcomes"]["Up"]["ask_depth_shares"], 2000)
        self.assertEqual(state["seconds_to_end"], 150)

    def test_delay_uses_a_new_exchange_quote_and_can_partially_fill(self):
        first = self.ledger.process(self.first)
        self.assertEqual(first["action"], "paper_order_pending")
        self.assertEqual(self.ledger.state()["cash"], self.config.initial_cash)
        old = copy.deepcopy(self.first)
        old["observed_at"] += .4
        self.assertEqual(self.ledger.process(old)["reason"], "awaiting_post_delay_quote")
        self.second["books"][0]["asks"][0]["size"] = "140"
        result = self.ledger.process(self.second)
        self.assertEqual(result["data"]["status"], "partially_filled")
        self.assertEqual(result["data"]["filled_shares"], 14)
        self.assertLessEqual(result["data"]["cost"], 25)
        self.assertEqual(self.ledger.report()["fills"][0]["data"]["shares"], 14)
        self.assertEqual(self.ledger.process(self.resolution)["action"], "paper_settle")

    def test_moved_price_above_original_limit_cancels_without_filling(self):
        self.ledger.process(self.first)
        self.second["books"][0]["asks"][0]["price"] = ".43"
        result = self.ledger.process(self.second)
        self.assertEqual(result["data"]["status"], "canceled")
        self.assertEqual(self.ledger.positions(), [])

    def test_delay_timeout_and_kill_switch_cancel_safely(self):
        for halt in (False, True):
            ledger = Ledger(":memory:", self.config)
            self.addCleanup(ledger.close)
            ledger.process(self.first)
            frame = copy.deepcopy(self.second)
            frame["halt"] = halt
            frame["observed_at"] += 5
            decision = ledger.process(frame)
            self.assertEqual(decision["data"]["status"], "canceled" if halt else "unconfirmed")
            self.assertEqual(ledger.report()["fills"], [])

    def test_pending_is_persistent_and_data_gap_cannot_create_fill(self):
        path = str(Path(self.tmp.name) / "resume.sqlite")
        ledger = Ledger(path, self.config)
        ledger.process(self.first)
        ledger.close()
        ledger = Ledger(path, self.config)
        self.addCleanup(ledger.close)
        self.assertEqual(len(ledger.pending_orders()), 1)
        ledger.process({"schema_version": 1, "source": "synthetic", "kind": "health",
                        "observed_at": self.first["observed_at"] + .1, "reason": "disconnect"})
        self.assertEqual(ledger.process(self.second)["reason"], "market_already_entered")
        self.assertEqual(ledger.report()["orders"][0]["data"]["status"], "unconfirmed")

    def test_same_start_different_market_id_cannot_submit_second_order(self):
        self.ledger.process(self.first)
        self.ledger.process(self.second)
        another = copy.deepcopy(self.second)
        another["observed_at"] += .1
        another["market"]["id"] = another["reference"]["market_id"] = "replacement"
        self.assertEqual(self.ledger.process(another)["reason"], "market_already_entered")

    def test_report_metrics_and_range(self):
        for frame in demonstration():
            self.ledger.process(frame)
        report = self.ledger.report()
        metrics = report["metrics"]
        self.assertEqual(metrics["overall"]["fill_rate"], .8)
        self.assertEqual(metrics["overall"]["win_rate"], .5)
        self.assertEqual(metrics["overall"]["longest_losing_streak"], 2)
        self.assertAlmostEqual(metrics["overall"]["total_fees"], sum(row["data"]["fee"] for row in report["fills"]))
        self.assertAlmostEqual(metrics["overall"]["net_realized_pnl"],
                               report["state"]["cash"] - self.config.initial_cash, places=7)
        self.assertEqual(len(metrics["groups"]["market"]), 5)
        self.assertIn(self.config.strategy_version, metrics["groups"]["strategy_version"])
        self.assertEqual(len(report["resolutions"]), 5)
        start = self.first["observed_at"]
        self.assertEqual(self.ledger.report(start, start + 300)["metrics"]["overall"]["orders"], 1)

    def test_current_and_next_discovery_uses_documented_slug_route(self):
        now = 1793750412
        slugs = ["btc-updown-5m-1793750400", "btc-updown-5m-1793750700"]
        client = PublicClient(self.config)
        with patch.object(client, "get", side_effect=[{"slug": s} for s in slugs]) as get:
            self.assertEqual([row["slug"] for row in client.discover(now)], slugs)
        self.assertEqual([call.args for call in get.call_args_list],
                         [(GAMMA, "/markets/slug/" + s, {}) for s in slugs])

    @patch("polyagent.client.time.time", return_value=1793750720)
    def test_resolution_requires_final_status_and_records_without_position(self, clock):
        client = PublicClient(self.config)
        raw = self.first["market"]
        final = raw | {"closed": True, "umaResolutionStatus": "resolved", "outcomePrices": '["0","1"]'}
        with patch.object(client, "market_by_slug", return_value=final | {"umaResolutionStatus": "proposed"}):
            self.assertIsNone(client.resolution(raw))
        with patch.object(client, "market_by_slug", return_value=final | {"outcomePrices": '["0.5","0.5"]'}):
            with self.assertRaisesRegex(Skip, "nonbinary"):
                client.resolution(raw)
        with patch.object(client, "market_by_slug", return_value=final):
            result = client.resolution(raw)
        self.assertEqual(result["winner"], "Down")
        self.assertEqual(self.ledger.process(result)["action"], "record_resolution")

    def test_twap_market_cannot_use_spot_as_reference(self):
        raw = self.first["market"]
        raw["description"] = raw["description"].replace("price at the end", "time-weighted price at the end")
        raw["description"] += "-twap-60s-streams"
        self.assertEqual(Market.parse(raw, self.config).reference_feed, "twap60")
        with self.assertRaisesRegex(Skip, "reference_feed_mismatch"):
            analyze(self.first, self.config)
        self.first["reference"]["feed"] = "twap60"
        with self.assertRaisesRegex(Skip, "insufficient_price_history"):
            analyze(self.first, self.config)
        for price in self.first["prices"]:
            price["feed"] = "twap60"
        self.assertGreater(analyze(self.first, self.config).probability_up, .5)


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.stream = BookStream({"10": ("condition", 5)})
        self.t = 1793750550
        self.snapshot = {"event_type": "book", "asset_id": "10", "market": "condition",
                         "timestamp": self.t * 1000, "bids": [{"price": ".40", "size": "11"}],
                         "asks": [{"price": ".41", "size": "22"}, {"price": ".42", "size": "33"}]}
        self.delta = {"event_type": "price_change", "market": "condition", "timestamp": (self.t + 1) * 1000,
                      "price_changes": [{"asset_id": "10", "side": "SELL", "price": ".41", "size": "0",
                                         "best_bid": ".40", "best_ask": ".42"}]}

    def test_zero_removes_level_and_updates_receipt_time(self):
        self.stream.apply(json.dumps([self.snapshot]), self.t + .1)
        previous = self.stream.quotes(["10"])[0]
        self.stream.apply(json.dumps(self.delta), self.t + 1.1)
        current = self.stream.quotes(["10"])[0]
        self.assertEqual(current["asks"], [{"price": .42, "size": 33}])
        self.assertEqual(current["received_at"], self.t + 1.1)
        self.assertEqual(len(previous["asks"]), 2)

    def test_inconsistent_top_clears_state_and_requires_snapshot(self):
        self.stream.apply(json.dumps(self.snapshot), self.t + .1)
        self.delta["price_changes"][0]["best_ask"] = ".44"
        with self.assertRaisesRegex(Skip, "top_mismatch"):
            self.stream.apply(json.dumps(self.delta), self.t + 1.1)
        self.stream.apply(json.dumps(self.delta), self.t + 1.2)
        self.assertEqual(self.stream.quotes(["10"]), [])

    def test_last_trade_is_recorded_independently_of_book(self):
        trade = {"event_type": "last_trade_price", "asset_id": "10", "market": "condition",
                 "price": ".42", "timestamp": self.t * 1000}
        self.stream.apply(json.dumps(trade), self.t + .1)
        self.assertEqual(self.stream.trades["10"]["price"], .42)
        self.assertEqual(self.stream.quotes(["10"]), [])


class CollectorTests(unittest.TestCase):
    @patch("polyagent.collector.time.time", return_value=1793750550)
    def test_capture_and_replay_uses_same_fail_closed_data(self, clock):
        from queue import Queue
        from threading import Event
        from types import SimpleNamespace

        from polyagent.collector import run_public

        now = clock.return_value
        fixture = frames()[0]
        raw_market = fixture["market"] | {"orderMinSize": 5}
        snapshots = [book | {"event_type": "book", "timestamp": now * 1000 - 100}
                     for book in fixture["books"]]
        updates = [{"kind": "feed_reset", "reason": "market_ws_connecting", "connection": 1,
                    "received_at": now},
                   {"kind": "market_ws_raw", "raw": json.dumps(snapshots), "connection": 1,
                    "received_at": now}]

        class Socket:
            def __init__(self, assets, audit):
                self.events = Queue()
                self.stopped = Event()
                for row in updates:
                    audit(row)
                    self.events.put(row)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as path:
            target = Path(path)
            config = replace(Config(), kill_switch=str(target / ".halt"))
            args = SimpleNamespace(duration=.35, interval=.05, discovery_interval=5,
                                   raw=str(target / "raw.jsonl"), recording=str(target / "normalized.jsonl"),
                                   references=None, prices=None, slug=None)
            output = []
            with patch("polyagent.collector.PublicClient.discover", return_value=[raw_market]), \
                    patch("polyagent.collector.MarketSocket", Socket):
                with self.assertLogs("polyagent.collector", level="WARNING"):
                    run_public(config, args, output.append)
            self.assertTrue(any(item.get("state", {}).get("reason") == "missing_verified_reference"
                                for item in output))
            raw = [json.loads(line) for line in Path(args.raw).read_text().splitlines()]
            self.assertEqual(raw, updates)
            ledger = Ledger(":memory:", config)
            try:
                for line in Path(args.recording).read_text().splitlines():
                    ledger.process(json.loads(line))
                self.assertEqual(ledger.report()["orders"], [])
                self.assertTrue(any(item["reason"] == "missing_verified_reference"
                                    for item in ledger.report()["decisions"]))
            finally:
                ledger.close()
