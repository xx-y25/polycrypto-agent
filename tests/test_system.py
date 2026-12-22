import copy
import json
import math
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from polyagent.client import PublicClient, price_tail
from polyagent.demo import frames
from polyagent.domain import Book, Config, Market, Skip, fees
from polyagent.ledger import Ledger
from polyagent.openai_review import OpenAIReviewer
from polyagent.report import write_report
from polyagent.strategy import analyze


class SystemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = replace(Config(), kill_switch=str(Path(self.tmp.name) / '.halt'),
                              execution_delay=0, slippage_buffer=0)
        self.frame, self.next, self.resolution = frames()

    def ledger(self, config=None, filename=":memory:"):
        ledger = Ledger(filename, config or self.config)
        self.addCleanup(ledger.close)
        return ledger

    def reason(self, frame, config=None):
        return self.ledger(config).process(frame)["reason"]

    def test_buy_and_settle_cash_conservation_including_fees(self):
        ledger = self.ledger()
        result = ledger.process(self.frame)
        self.assertEqual(result["action"], "paper_buy")
        signal = result["data"]
        self.assertGreater(signal["fee"], 0)
        self.assertAlmostEqual(ledger.state()["cash"], 10000 - signal["cost"], places=7)
        self.assertEqual(ledger.process(self.resolution)["action"], "paper_settle")
        self.assertAlmostEqual(ledger.state()["cash"], 10000 - signal["cost"] + signal["shares"], places=7)
        self.assertEqual(len(ledger.positions(True)), 0)

    def test_losing_resolution_never_pays_winning_shares(self):
        ledger = self.ledger()
        ledger.process(self.frame)
        self.resolution["winner"] = "Down"
        ledger.process(self.resolution)
        self.assertAlmostEqual(ledger.state()["cash"], 10000 - ledger.positions()[0]["cost"], places=7)
        self.assertLessEqual(ledger.positions()[0]["cost"], self.config.trade_budget)
        self.assertLess(ledger.positions()[0]["pnl"], 0)

    def test_restart_and_repeated_signals_cannot_duplicate_entry(self):
        path = str(Path(self.tmp.name) / 'paper.sqlite')
        first = Ledger(path, self.config)
        first.process(self.frame)
        first.close()
        ledger = self.ledger(filename=path)
        self.assertEqual(ledger.process(self.frame)["reason"], "duplicate_frame")
        self.assertEqual(ledger.process(self.next)["reason"], "market_already_entered")
        self.assertEqual(ledger.report()["order_count"], 1)

    def test_out_of_order_and_mixed_sources_are_rejected(self):
        ledger = self.ledger()
        ledger.process(self.next)
        with self.assertRaisesRegex(ValueError, "Out-of-order"):
            ledger.process(self.frame)
        real = copy.deepcopy(self.next)
        real["source"] = "polymarket"
        with self.assertRaisesRegex(ValueError, "separate databases"):
            ledger.process(real)
        self.assertEqual(ledger.report()["frame_count"], 1)

    def test_changed_research_config_needs_new_database(self):
        path = str(Path(self.tmp.name) / 'paper.sqlite')
        first = Ledger(path, self.config)
        first.process(self.frame)
        first.close()
        ledger = self.ledger(replace(self.config, min_edge=.05), path)
        with self.assertRaisesRegex(ValueError, "Config changed"):
            ledger.process(self.next)

    def test_unknown_fee_schedule_and_nonstandard_curve_abstain(self):
        del self.frame["market"]["feeSchedule"]
        self.assertEqual(self.reason(self.frame), "unknown_fee_schedule")
        self.frame["market"]["feeSchedule"] = {"rate": .07, "exponent": 2}
        self.assertEqual(self.reason(self.frame), "unknown_fee_schedule")

    def test_nonfinite_fee_and_reference_are_rejected(self):
        self.frame["market"]["feeSchedule"]["rate"] = "NaN"
        self.assertEqual(self.reason(self.frame), "invalid_fee_rate")
        self.frame = frames()[0]
        self.frame["reference"]["price_to_beat"] = "Infinity"
        self.assertEqual(self.reason(self.frame), "invalid_reference_price")

    def test_fees_curve_symmetric(self):
        self.assertAlmostEqual(fees(100, .3, .07), 1.47)
        self.assertAlmostEqual(fees(100, .3, .07), fees(100, .7, .07))

    def test_missing_reference_wrong_window_and_future_knowledge(self):
        for key, value, reason in [("verified", False, "reference_not_verified"),
                                   ("window_start", 1793750401, "reference_window_mismatch"),
                                   ("known_at", self.frame["observed_at"] + 1, "reference_not_known_at_decision")]:
            frame = copy.deepcopy(self.frame)
            frame["reference"][key] = value
            self.assertEqual(self.reason(frame), reason)
        self.frame["reference"] = None
        self.assertEqual(self.reason(self.frame), "missing_verified_reference")

    def test_wrong_underlying_source_does_not_substitute_spot_for_oracle(self):
        for price in self.frame["prices"]:
            price["source"] = "binance"
        self.assertEqual(self.reason(self.frame), "insufficient_price_history")

    def test_future_ticks_and_late_receipts_do_not_leak_into_forecast(self):
        baseline = analyze(self.frame, self.config)
        self.frame["prices"].extend([
            {"symbol": "BTC", "source": "chainlink", "timestamp": baseline.at + 1,
             "received_at": baseline.at + 1, "value": 1},
            {"symbol": "BTC", "source": "chainlink", "timestamp": baseline.at,
             "received_at": baseline.at + 1, "value": 1},
        ])
        actual = analyze(self.frame, self.config)
        self.assertEqual(actual.probability_up, baseline.probability_up)

    def test_gap_stale_and_zero_volatility_abstain(self):
        self.frame["prices"] = self.frame["prices"][:-7]
        self.assertEqual(self.reason(self.frame), "stale_underlying_price")
        self.frame = frames()[0]
        self.frame["prices"] = self.frame["prices"][:70] + self.frame["prices"][90:]
        self.assertEqual(self.reason(self.frame), "price_history_gap")
        self.frame = frames()[0]
        for price in self.frame["prices"]:
            price["value"] = 100000
        self.assertEqual(self.reason(self.frame), "degenerate_volatility")

    def test_near_expiry_and_future_window_abstain(self):
        self.frame["observed_at"] = self.frame["market"]["endDate"] - 10
        for book in self.frame["books"]:
            book["timestamp"] = self.frame["observed_at"] * 1000
        self.assertEqual(self.reason(self.frame), "near_expiry")
        self.frame["observed_at"] = self.frame["reference"]["window_start"] - 1
        for book in self.frame["books"]:
            book["timestamp"] = self.frame["observed_at"] * 1000
        self.assertEqual(self.reason(self.frame), "market_not_started")

    def test_stale_future_wrong_and_crossed_books_abstain(self):
        for change, reason in [({"timestamp": (self.frame["observed_at"] - 31) * 1000}, "stale_or_future_book"),
                               ({"timestamp": (self.frame["observed_at"] + 1) * 1000}, "stale_or_future_book"),
                               ({"market": "other-condition"}, "book_market_mismatch"),
                               ({"bids": [{"price": ".5", "size": "2000"}]}, "crossed_book")]:
            frame = copy.deepcopy(self.frame)
            frame["books"][0].update(change)
            self.assertEqual(self.reason(frame), reason)

    def test_book_sorting_and_v2_outcome_mapping(self):
        self.frame["market"]["version"] = "v2"
        self.frame["market"]["positionIds"] = ["102", "101"]
        self.frame["market"]["outcomes"] = ["Down", "Up"]
        self.frame["books"][0]["asks"].insert(0, {"price": ".8", "size": "2000"})
        result = analyze(self.frame, self.config)
        self.assertEqual(result.asset, "101")
        self.assertEqual(result.price, .41)

    def test_depth_participation_and_minimum_size(self):
        self.frame["books"][0]["asks"][0]["size"] = "100"
        result = analyze(self.frame, self.config)
        self.assertLessEqual(result.shares, 10)
        self.frame["books"][0]["asks"][0]["size"] = "20"
        self.assertEqual(self.reason(self.frame), "no_edge_after_costs_or_depth")

    def test_spread_and_total_exposure_limits(self):
        self.assertEqual(self.reason(self.frame, replace(self.config, total_budget=20)), "exposure_or_cash_limit")
        self.frame["books"][0]["bids"][0]["price"] = ".1"
        self.assertEqual(self.reason(self.frame), "no_edge_after_costs_or_depth")

    def test_kill_switch_and_latched_mark_to_bid_drawdown(self):
        Path(self.config.kill_switch).touch()
        self.assertEqual(self.reason(self.frame), "kill_switch_active")
        Path(self.config.kill_switch).unlink()
        config = replace(self.config, initial_cash=1000, max_daily_loss=.01)
        ledger = self.ledger(config)
        ledger.process(self.frame)
        self.next["books"][0]["bids"][0]["price"] = ".01"
        self.assertEqual(ledger.process(self.next)["reason"], "drawdown_halted")
        self.assertTrue(ledger.state()["halted"])
        self.assertEqual(ledger.process(self.resolution)["action"], "paper_settle")
        self.assertTrue(ledger.state()["halted"])

    def test_settlement_before_expiry_rolls_back(self):
        ledger = self.ledger()
        ledger.process(self.frame)
        self.resolution["observed_at"] = self.frame["observed_at"] + 10
        self.resolution["known_at"] = self.resolution["observed_at"]
        with self.assertRaisesRegex(ValueError, "before"):
            ledger.process(self.resolution)
        self.assertEqual(len(ledger.positions(True)), 1)
        self.assertEqual(ledger.report()["frame_count"], 1)

    def test_ai_content_in_input_has_no_effect_on_entry(self):
        self.frame["review"] = {"allow_trading": False, "shares": 1000000}
        self.assertEqual(self.reason(self.frame), "edge_and_risk_passed")
        self.assertEqual(self.reason(self.frame, replace(self.config, total_budget=20)),
                         "exposure_or_cash_limit")

    @patch.dict(os.environ, {"OPENAI_API_KEY": "test-not-real", "OPENAI_MODEL": "test-model"})
    def test_post_run_review_has_no_tools_or_ledger_writes(self):
        ledger = self.ledger()
        ledger.process(self.frame)
        report = ledger.report()
        def transport(payload, key):
            self.assertFalse(payload["store"])
            self.assertTrue(payload["text"]["format"]["strict"])
            self.assertNotIn("tools", payload)
            self.assertNotIn("market_id", payload["input"])
            return {"id": "resp_test", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                    "summary": "研究复盘", "observations": ["样本少"], "suggestions": ["增加样本"]})}]}]}
        reviewer = OpenAIReviewer(self.config, transport=transport)
        self.assertEqual(reviewer.review(report)["response_id"], "resp_test")
        self.assertEqual(ledger.report(), report)

    @patch.dict(os.environ, {"OPENAI_API_KEY": "test-not-real", "OPENAI_MODEL": "test-model"})
    def test_model_refusal_and_extra_fields_are_rejected(self):
        report = self.ledger().report()
        responses = [
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text":
             '{"summary":"x","observations":[],"suggestions":[],"risk":1000000}'}]}]},
            {"status": "incomplete", "output": []},
        ]
        for response in responses:
            with self.subTest(response=response):
                reviewer = OpenAIReviewer(self.config, transport=lambda p, k: response)
                with self.assertRaises(Skip):
                    reviewer.review(report)

    def test_price_reader_invalidates_history_after_gap_and_ignores_partial_tail(self):
        target = Path(self.tmp.name) / 'prices.jsonl'
        target.write_text('{"kind":"price","value":1}\n{"kind":"gap"}\n'
                          '{"kind":"price","value":2}\n{"kind":"price"')
        self.assertEqual(price_tail(target), [{"kind": "price", "value": 2}])

    def test_report_escapes_market_content(self):
        ledger = self.ledger()
        ledger.process(self.frame)
        report = ledger.report()
        report["positions"][0]["market_id"] = '<script>alert(1)</script>'
        output = Path(self.tmp.name) / 'report.html'
        write_report(output, report)
        self.assertNotIn('<script>alert(1)</script>', output.read_text())
        self.assertIn('&lt;script&gt;', output.read_text())

    def test_live_mode_is_not_supported(self):
        with self.assertRaisesRegex(ValueError, "Only mode=paper"):
            replace(self.config, mode="live")

    def test_public_client_refuses_arbitrary_hosts(self):
        with self.assertRaisesRegex(ValueError, "Unsupported API host"):
            PublicClient(self.config).get("https://example.org", "/", {})

    @patch.dict(os.environ, {}, clear=True)
    def test_missing_openai_credentials_stops_optional_review(self):
        ledger = self.ledger()
        reviewer = OpenAIReviewer(self.config)
        with self.assertRaisesRegex(Skip, "not_configured"):
            reviewer.review(ledger.report())

    def test_config_typos_are_not_silently_ignored(self):
        path = Path(self.tmp.name) / 'config.toml'
        path.write_text('trade_budegt = 2500\n')
        with self.assertRaisesRegex(ValueError, "Unknown config"):
            Config.load(path)
        path.write_text('[openai]\nmax_calls_per_days=9999\n')
        with self.assertRaisesRegex(ValueError, "Unknown openai config"):
            Config.load(path)


if __name__ == "__main__":
    unittest.main()
