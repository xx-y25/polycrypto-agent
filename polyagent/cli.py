from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path

from .client import PublicClient, append_frame
from .collector import run_public
from .demo import demonstration
from .domain import Config, timestamp
from .ledger import Ledger
from .openai_review import OpenAIReviewer
from .report import write_report

PAPER_DB = "data/btc5m/paper.sqlite"


def emit(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def as_time(value):
    if len(value) == 10 and value[4:5] == "-" and value[7:8] == "-":
        value += "T00:00:00Z"
    return timestamp(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description="BTC 5-minute market research and paper trading")
    parser.add_argument("--config", default="config.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="Run a deterministic offline simulation")
    demo.add_argument("--output-dir", default="data/btc5m-demo")
    discover = sub.add_parser("discover", help="Read the current and next BTC 5-minute markets")
    discover.add_argument("--slug")
    for name in ("capture", "run"):
        command = sub.add_parser(name, help="Capture public market data" if name == "capture" else "Simulate trades")
        command.add_argument("--prices", default="data/btc5m/prices.jsonl")
        command.add_argument("--references", default="data/btc5m/references.json")
        command.add_argument("--slug")
        command.add_argument("--recording", default=f"data/btc5m/{name}.jsonl")
        command.add_argument("--raw", default=f"data/btc5m/{name}-raw.jsonl")
        command.add_argument("--duration", type=float, default=0, help="Seconds; 0 = until Ctrl-C")
        command.add_argument("--interval", type=float, default=.25, help="Decision frame interval in seconds")
        command.add_argument("--discovery-interval", type=float, default=10)
        if name == "run":
            command.add_argument("--db", default=PAPER_DB)
    settle = sub.add_parser("settle", help="Read a final result and append its verified recording")
    settle.add_argument("--slug", required=True)
    settle.add_argument("--recording", default="data/btc5m/settlements.jsonl")
    replay = sub.add_parser("replay", help="Re-run decisions in normalized recording order, offline")
    replay.add_argument("--input", required=True, action="append", help="JSONL path; repeat in chronological order")
    replay.add_argument("--db", required=True)
    for name in ("status", "report", "review"):
        command = sub.add_parser(name, help={
            "status": "Read the simulated ledger and metrics as JSON",
            "report": "Write a standalone HTML report",
            "review": "Request optional AI advice on completed research",
        }[name])
        command.add_argument("--db", default=PAPER_DB)
        command.add_argument("--from", dest="start", type=as_time, help="Inclusive entry time")
        command.add_argument("--to", dest="end", type=as_time, help="Exclusive entry time")
        if name == "report":
            command.add_argument("--output", default="data/btc5m/report.html")
        if name == "review":
            command.add_argument("--output", default="data/btc5m/advice.json")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ledger = None
    try:
        config = Config.load(args.config)
        config = replace(config, kill_switch=str((Path(args.config).resolve().parent / config.kill_switch).resolve()))
        if args.command == "demo":
            output = Path(args.output_dir).resolve()
            output.mkdir(parents=True, exist_ok=True)
            recording = output / "synthetic.jsonl"
            inputs = list(demonstration())
            recording.write_text("".join(json.dumps(frame) + "\n" for frame in inputs), encoding="utf-8")
            database = output / f"demo-{time.time_ns()}.sqlite"
            ledger = Ledger(database, config)
            for frame in inputs:
                emit(ledger.process(frame))
            result = ledger.report()
            write_report(output / "report.html", result)
            emit({"report": str(output / "report.html"), "recording": str(recording), "db": str(database),
                  "source": "synthetic", "metrics": result["metrics"]["overall"]})
        elif args.command == "discover":
            emit(PublicClient(config).discover(slug=args.slug))
        elif args.command == "settle":
            client = PublicClient(config)
            result = client.resolution(client.market_by_slug(args.slug))
            if result:
                append_frame(args.recording, result)
            emit(result or {"slug": args.slug, "status": "awaiting_final_resolution"})
        elif args.command in {"capture", "run"}:
            if args.command == "run":
                ledger = Ledger(args.db, config)
                ledger.verify_config()
            run_public(config, args, emit, ledger)
        elif args.command == "replay":
            ledger = Ledger(args.db, config)
            for file in args.input:
                with Path(file).open(encoding="utf-8") as stream:
                    for lineno, line in enumerate(stream, 1):
                        if line.strip():
                            try:
                                emit(ledger.process(json.loads(line)))
                            except (ValueError, KeyError, TypeError) as exc:
                                raise ValueError(f"{file}:{lineno} {exc}") from exc
        else:
            if not Path(args.db).is_file():
                raise ValueError("Ledger does not exist; run demo, replay or run first")
            if args.start is not None and args.end is not None and args.start >= args.end:
                raise ValueError("--from must be earlier than --to")
            ledger = Ledger(args.db, config, read_only=True)
            report = ledger.report(args.start, args.end)
            if args.command == "status":
                emit(report)
            elif args.command == "report":
                write_report(args.output, report)
                emit({"report": str(Path(args.output).resolve())})
            elif args.command == "review":
                output = Path(args.output)
                if output.suffix != ".json" or output.exists():
                    raise ValueError("Choose a new .json advice file")
                result = OpenAIReviewer(config).review(report)
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("x", encoding="utf-8") as stream:
                    json.dump(result, stream, ensure_ascii=False, indent=2)
                emit({"advice": str(output.resolve()), "response_id": result["response_id"]})
    except KeyboardInterrupt:
        print("Stopped; the SQLite transaction has ended.", file=sys.stderr)
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if ledger:
            ledger.close()
    return 0
