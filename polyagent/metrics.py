from collections import defaultdict

from .domain import day


def drawdown(values, initial):
    peak = initial
    largest = ratio = 0
    for value in values:
        peak = max(peak, value)
        largest = max(largest, peak - value)
        ratio = max(ratio, (peak - value) / peak if peak > 0 else 0)
    return {"amount": round(largest, 8), "fraction": round(ratio, 8)}


def summarize(orders, positions, initial):
    trades = []
    for order in orders:
        position = positions.get(order["id"])
        data = order["data"]
        trades.append({"order_id": order["id"], "market_id": order["market_id"],
                       "strategy_version": data.get("version", "legacy"), "entry_at": order["at"],
                       "status": data.get("status", "filled"), "fee": data.get("fee", 0)
                       if position else 0, "pnl": position["pnl"] if position else None,
                       "settled_at": position["closed_at"] if position else None})
    settled = sorted((trade for trade in trades if trade["pnl"] is not None),
                     key=lambda trade: (trade["settled_at"], trade["order_id"]))
    consecutive = longest = 0
    balance = initial
    realized = []
    for trade in settled:
        pnl = trade["pnl"]
        consecutive = consecutive + 1 if pnl < 0 else 0
        longest = max(longest, consecutive)
        balance += pnl
        realized.append(balance)
    filled = sum(t["order_id"] in positions for t in trades)
    return {"orders": len(trades), "filled_orders": filled, "settled_trades": len(settled),
            "pending_orders": sum(t["status"] == "pending" for t in trades),
            "unsettled_trades": filled - len(settled),
            "fill_rate": filled / len(trades) if trades else None,
            "win_rate": sum(t["pnl"] > 0 for t in settled) / len(settled) if settled else None,
            "net_realized_pnl": round(balance - initial, 8),
            "longest_losing_streak": longest, "realized_drawdown": drawdown(realized, initial),
            "total_fees": round(sum(trade["fee"] for trade in trades), 5), "trades": trades}


def backtest_metrics(orders, positions, equity, initial, start=None, end=None):
    def included(at):
        return (start is None or at >= start) and (end is None or at < end)

    selected = [order for order in orders if included(order["at"])]
    by_id = {position["id"]: position for position in positions}
    groups = {key: defaultdict(list) for key in ("market", "entry_day_utc", "strategy_version")}
    for order in selected:
        groups["market"][order["market_id"]].append(order)
        groups["entry_day_utc"][day(order["at"])].append(order)
        groups["strategy_version"][order["data"].get("version", "legacy")].append(order)
    preceding = [value for at, value in equity if start is not None and at < start]
    return {"entry_range": {"from_inclusive": start, "to_exclusive": end},
            "overall": summarize(selected, by_id, initial),
            "marked_drawdown": drawdown((value for at, value in equity if included(at)),
                                        preceding[-1] if preceding else initial),
            "groups": {group: {key: summarize(items, by_id, initial) for key, items in buckets.items()}
                       for group, buckets in groups.items()}}
