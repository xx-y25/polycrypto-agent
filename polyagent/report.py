import html
import json
from datetime import datetime, timezone
from pathlib import Path


def write_report(path, report):
    state = report["state"]
    metrics = report["metrics"]
    totals = metrics["overall"]
    source = ("合成演示数据 · 无盈利验证意义" if state["source"] == "synthetic" else
              "采集数据模拟 · 未接实盘" if state["source"] else "尚无有效录入数据")
    as_of = (datetime.fromtimestamp(state["last_time"], timezone.utc).isoformat()
             if state["last_time"] else "无")
    def e(value):
        return html.escape(str(value))
    def money(value):
        return f"${value:,.2f}"
    def percent(value):
        return f"{value:.1%}" if value is not None else "—"
    cards = [
        ("已结算净收益", money(totals["net_realized_pnl"])),
        ("胜率", percent(totals["win_rate"])),
        ("成交率", percent(totals["fill_rate"])),
        ("账本净值最大回撤", money(metrics["marked_drawdown"]["amount"])),
        ("累计手续费", money(totals["total_fees"])),
        ("最长连亏", totals["longest_losing_streak"]),
        ("当前模拟净值", money(state["equity"])),
        ("未结算成本", money(sum(p["cost"] for p in report["positions"] if p["closed_at"] is None))),
    ]
    group_rows = "".join(
        f"<tr><td>{e(label)}</td><td>{e(key)}</td><td>{row['orders']}</td>"
        f"<td>{row['settled_trades']}</td><td>{percent(row['fill_rate'])}</td>"
        f"<td>{percent(row['win_rate'])}</td><td>{money(row['net_realized_pnl'])}</td>"
        f"<td>{money(row['total_fees'])}</td></tr>"
        for group, label in (("market", "市场"), ("entry_day_utc", "下单日期 UTC"),
                             ("strategy_version", "策略版本"))
        for key, row in metrics["groups"][group].items()
    )
    statuses = {"pending": "待确认", "filled": "全部成交", "partially_filled": "部分成交",
                "canceled": "已取消", "unconfirmed": "未确认"}
    order_rows = "".join(
        f"<tr><td>{e(t['market_id'])}</td><td>{e(t['strategy_version'])}</td>"
        f"<td>{e(statuses.get(t['status'], t['status']))}</td><td>{money(t['fee'])}</td>"
        f"<td>{money(t['pnl']) if t['pnl'] is not None else '—'}</td></tr>"
        for t in totals["trades"]
    )
    position_rows = "".join(f"<tr><td>{e(p['market_id'])}</td><td>{e(p['outcome'])}</td>"
                            f"<td>{p['shares']:.4f}</td><td>{money(p['cost'])}</td>"
                            f"<td>{'已结算' if p['closed_at'] else '持有'}</td>"
                            f"<td>{money(p['pnl']) if p['pnl'] is not None else '待结算'}</td></tr>"
                            for p in report["positions"])
    decision_rows = "".join(f"<tr><td>{e(datetime.fromtimestamp(d['at'], timezone.utc).isoformat())}</td>"
                            f"<td>{e(d['market_id'])}</td><td>{e(d['action'])}</td>"
                            f"<td>{e(d['reason'])}</td></tr>" for d in report["decisions"])
    details = e(json.dumps(report, ensure_ascii=False, indent=2))
    cards_html = "".join(f"<div class=card><span>{e(label)}</span><strong>{e(value)}</strong></div>"
                         for label, value in cards)
    text = f"""<!doctype html><html lang=zh-CN><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>BTC 5 分钟模拟报告</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#0b1118;color:#e5edf6;font:15px/1.6 system-ui,sans-serif}}
main{{max-width:1160px;margin:56px auto;padding:0 24px}}small,.muted{{color:#8ca1b7}}
h1{{font-size:34px;letter-spacing:-1px;margin:8px 0}}h2{{font-size:19px;margin:34px 0 12px}}
.badge{{display:inline-block;padding:5px 12px;border:1px solid #2c6870;color:#67e5d5;border-radius:30px}}
.banner{{background:#1b2430;padding:18px;border-left:3px solid #f7bd65;margin:24px 0}}
.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}}.card{{background:#121e2a;padding:20px;border:1px solid #203346;border-radius:12px}}
.card span{{display:block;color:#8ca1b7}}.card strong{{font-size:28px;display:block;margin-top:8px}}
.scroll{{overflow:auto}}table{{border-collapse:collapse;width:100%;white-space:nowrap}}th,td{{padding:12px;text-align:left;border-bottom:1px solid #203346}}th{{color:#8ca1b7;font-weight:500}}
pre{{white-space:pre-wrap;word-break:break-word;background:#101b26;padding:20px;border-radius:12px;font-size:12px}}
@media(max-width:760px){{main{{margin:24px auto}}.cards{{grid-template-columns:repeat(2,1fr)}}.card strong{{font-size:22px}}}}
</style><main><h1>BTC 5 分钟模拟报告</h1>
<p class=muted>{e(source)} · 数据截至 {e(as_of)}</p>
<div class=banner>基线模型尚未校准。风控状态为{'已熔断' if state['halted'] else '未熔断'}。</div>
<div class=cards>{cards_html}</div>
<h2>每笔模拟订单</h2><div class=scroll><table>
<tr><th>市场</th><th>策略版本</th><th>状态</th><th>手续费</th><th>已实现盈亏</th></tr>
{order_rows or '<tr><td colspan=5>暂无模拟订单</td></tr>'}</table></div>
<h2>分组指标</h2><div class=scroll><table>
<tr><th>维度</th><th>分组</th><th>订单</th><th>已结算</th><th>成交率</th><th>胜率</th><th>净收益</th><th>手续费</th></tr>
{group_rows or '<tr><td colspan=8>暂无分组数据</td></tr>'}</table></div>
<h2>账本仓位</h2><div class=scroll><table>
<tr><th>市场</th><th>方向</th><th>份额</th><th>含费成本</th><th>状态</th><th>已实现盈亏</th></tr>
{position_rows or '<tr><td colspan=6>暂无仓位</td></tr>'}</table></div>
<h2>最近决策与跳过原因</h2><div class=scroll><table><tr><th>时间 UTC</th><th>市场</th><th>动作</th><th>原因</th></tr>
{decision_rows}</table></div><h2>估值说明</h2><p class=muted>按可见买盘深度、扣除估计卖出手续费标记净值。
过期或缺失流动性的份额按零估值，可能触发保守熔断。最大回撤按账本净值计算，分组回撤按组内已结算盈亏计算。</p>
<p>{e('; '.join(state['mark_warnings']) or '本次标记没有缺失流动性警告。')}</p>
<details><summary>完整审计数据</summary><pre>{details}</pre></details></main></html>"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
