# PolyCrypto Agent

A reproducible research toolkit for Polymarket's five-minute BTC Up/Down markets. It records public market data, runs a simulated trading ledger with risk limits, and replays recorded decisions into auditable reports.

[中文文档](README.zh-CN.md) · [MIT License](LICENSE)

## What it does

- Discover BTC five-minute markets and collect public order-book snapshots and updates.
- Check reference-price provenance, timestamp freshness, and exchange resolution before using a market observation.
- Simulate limit-price execution with configurable latency, depth participation, partial fills, fees, and risk budgets.
- Keep a persistent SQLite ledger and generate HTML research reports with returns, win rate, fills, fees, losing streaks, and drawdown.
- Replay normalized JSONL recordings offline. Duplicate events, incompatible configurations, and out-of-order inputs are rejected or handled explicitly by the ledger.
- Optionally request an AI review of completed research metrics, separately from the strategy and execution loop.

The project supports paper trading and research only. Its baseline strategy is uncalibrated; synthetic tests demonstrate behavior and reproducibility, not investment performance.

## Quick start

Requirements: Python 3.11 or newer. Node.js 22 or newer is needed only for public WebSocket capture and the optional reference-price recorder.

From the repository directory:

```sh
python3 -m polyagent demo
python3 -m unittest discover -s tests -v
```

The demo generates synthetic market frames, a fresh SQLite ledger, and a standalone HTML report under `data/btc5m-demo/`. It works offline, without credentials or a funded exchange account.

To use the installed command instead, optionally run `python3 -m pip install -e .` in a virtual environment, then `polyagent --help`.

## Capture, simulate, and replay

Run these commands from the repository directory. Only the optional reference-price recorder and AI review need extra credentials.

```sh
# Discover current and next public BTC markets.
python3 -m polyagent discover

# Capture 30 seconds of public order-book data without simulating orders.
python3 -m polyagent capture --duration 30

# Run a 60-second paper-trading session, then inspect its local ledger.
python3 -m polyagent run --duration 60
python3 -m polyagent status
python3 -m polyagent report

# Reproduce decisions from the offline demo in a separate ledger.
python3 -m polyagent replay --input data/btc5m-demo/synthetic.jsonl --db data/btc5m-demo/replay.sqlite
python3 -m polyagent report --db data/btc5m-demo/replay.sqlite --output data/btc5m-demo/replay.html
```

The live market-data adapter skips simulated entries if the market's reference price, matching oracle history, order-book data, or fee schedule is unavailable. If you need matching Chainlink reference data, see the [Chinese reference-price guide](README.zh-CN.md). Example input schemas are provided under `examples/`.

The default configuration uses a simulated initial balance of 10,000 USDT with a 25 USDT per-market budget. Edit a copy of `config.toml` to compare research parameters, assign it a separate strategy version, and use a fresh database for each experiment.

## Project layout

| Module | Responsibility |
| --- | --- |
| `polyagent/client.py`, `collector.py`, `stream.py` | Market discovery, ingestion, data-quality checks |
| `polyagent/market_state.py`, `strategy.py` | Research features and signal calculation |
| `polyagent/ledger.py`, `execution.py` | Simulated orders, fees, risk limits, settlement |
| `polyagent/metrics.py`, `report.py` | Research metrics and standalone reports |
| `polyagent/openai_review.py` | Optional review using aggregate completed research metrics |
| `tests/` | Market-data, accounting, execution, replay and risk regression tests |

## Relevant API documentation

- [Polymarket market discovery](https://docs.polymarket.com/api-reference/markets/get-market-by-slug)
- [Polymarket market WebSocket](https://docs.polymarket.com/api-reference/wss/market)
- [Polymarket trading fees](https://docs.polymarket.com/trading/fees)
- [Polymarket live reference-price data](https://docs.polymarket.com/api-reference/live-data/overview)

## Contributing

Reproducible bug reports, data-quality improvements, tests, and documentation are welcome. Include the relevant strategy configuration and a small synthetic or publicly shareable recording when reporting behavior. Keep credentials and personal account data out of issues, pull requests, and commits.

## License

MIT. See [LICENSE](LICENSE).
