# Polymarket BTC 5 分钟多 Agent 模拟研究系统

[English](README.md) · [MIT 许可证](LICENSE)

第一版只处理 BTC 5 分钟 Up / Down 市场。数据采集、市场状态、策略、风控、模拟执行和复盘在本地协作。默认使用模拟资金，单笔最坏损失上限为 25 U。离线演示、回放和公开盘口采集均无需账户凭证。

## 运行离线演示

在项目目录使用 Python 3.11 或更新版本。核心使用 Python 标准库。

```sh
python3 -m polyagent demo
python3 -m unittest discover -s tests -v
```

演示写入 `data/btc5m-demo/`。其中 `report.html` 可以直接打开，`synthetic.jsonl` 是可回放的输入，每次运行都会创建一份独立 SQLite 账本。5 期合成行情覆盖全部成交、部分成交、连续亏损、断线未确认和最终结算。合成行情只检验流程，概率和阈值都未经真实数据校准。

## 采集公开行情

公开盘口采集需要 Node.js 22 或更新版本。Python 通过 Gamma 获取当前一期和下一期的市场规则、Gamma ID、条件 ID、开始和结束时间、Up / Down 资产 ID。采集器订阅两期的公开盘口和最近成交价，当前一期进入市场状态计算。原始 WebSocket 消息和 HTTPS 响应都保存本机接收时间。断线、时间回退、报价不一致和 tick 变化会清空盘口并重新订阅，等完整快照后恢复。事件和本机接收时间共同决定行情是否可用。 [官方市场元数据接口](https://docs.polymarket.com/api-reference/markets/get-market-by-slug) · [官方市场频道](https://docs.polymarket.com/api-reference/wss/market)

```sh
python3 -m polyagent discover
python3 -m polyagent capture --duration 30
```

`capture` 将原始事件写入 `data/btc5m/capture-raw.jsonl`，将可直接回放的行情写入 `data/btc5m/capture.jsonl`。省略 `--duration` 时持续采集，用 Ctrl-C 停止。默认按 0.25 秒取样，`--interval` 可调整。原始流保留采样间收到的消息。长时间运行时，原始日志和采样记录会持续增长。请为每组并行实验使用各自的日志文件和账本。电脑时钟需要同步。

### 运行只读行情上的模拟交易

```sh
python3 -m polyagent run --duration 60
python3 -m polyagent status
python3 -m polyagent report
```

`run` 使用同一公开采集流程，把决策、订单、逐档成交和结算写入 `data/btc5m/paper.sqlite`，并保存到独立的 `run.jsonl` 和 `run-raw.jsonl`。此命令在缺失基准价、参考价格历史、费率或任一方有效盘口时跳过开仓。仓位等到官方最终结算才释放风险额度。已观察市场的跟踪记录保存在账本里，重启后继续查询未结算市场。

市场实际结束后，采集器轮询 Gamma。只有市场明确关闭、`umaResolutionStatus=resolved` 且 Up / Down 的最终支付值为 0 和 1 时才落库。涉及非二元支付、争议未决或身份不一致时保留待处理状态。离线期间漏掉的市场可按 slug 补充，记录时间为本机首次查到结果的时间。实时周期由 slug 的五分钟时间戳定位，再与 Gamma 的结束时间以及已有的 `eventStartTime` 校验。slug 命名是当前市场约定，无法匹配时会跳过。 [官方 Gamma 字段](https://docs.polymarket.com/api-reference/markets/get-market-by-slug)

```sh
python3 -m polyagent settle --slug btc-updown-5m-1789746900
```

### 可选的 BTC 参考价格

公开盘口的成交价是 Up / Down 合约的价格。基准策略还需要与当期规则匹配的 BTC/USD 参考价格。部分市场使用 Chainlink 即时报价，另一些使用 60 秒时间加权均价（TWAP）。程序读取每期规则，并要求历史参考价格与开盘基准价都带有符合规则的来源标记。 [即时价格规则示例](https://polymarket.com/event/btc-updown-5m-1775352900) · [TWAP 规则示例](https://polymarket.com/event/btc-updown-5m-1789746900)

`tools/record-prices.mjs` 使用官方 PolyBolt 订阅 BTC/USD 即时价格和 60 秒 TWAP，记录原始数据、接收时间和按频道检查的序号。此可选路径需要已有 CLOB API 凭证和 Chainlink API Key，变量名见 `.env.example`。脚本只使用行情 WebSocket，身份验证帧不会写入日志。 [官方 PolyBolt 认证和频道](https://docs.polymarket.com/api-reference/live-data/overview) · [RTDS 迁移说明](https://docs.polymarket.com/migrate/rtds-to-polybolt)

```sh
node tools/record-prices.mjs data/btc5m/prices.jsonl 600
```

`examples/references.example.json` 展示开盘基准价格式。将逐期核验的记录保存在 `data/btc5m/references.json`，其中 `feed` 为 `spot` 或 `twap60`，`evidence` 记录可核验来源，`known_at` 是开盘基准价首次可知时间。当前没有自动获取官方 Price to Beat 的适配器。缺少该值时仍可采集。TWAP 基线以同源参考序列建立近似概率，规则中的最终对比值由官方结算确认。

## 风控与撮合

- 默认单笔含费成本上限 25 U，同一期至多提交一笔模拟买单，方向取 Up 或 Down。订单等待确认时保留预算并阻止其他开仓。持仓总含费成本上限 75 U。
- UTC 日开盘净值亏损达到 2%，或账本历史峰值回撤达到 5%，会锁定熔断。行情不可用时，缺失退出深度按零估值，因此行情缺口也可能触发保守熔断。当前现金、价格和费率不足时退出执行。
- 在配置文件所在目录运行 `touch .halt` 即可触发手动暂停，删除该文件解除手动暂停。已锁定的熔断需要用新账本开始新的实验。模拟结算仍可进行。
- 委托默认延迟 250 毫秒，有效窗口内等待交换时间和接收时间均在延迟结束后的盘口。这一参数可配置。执行按买入限价以内可见卖单逐档试算，默认最多使用每档深度的 10%，允许部分成交，其余撤销。延迟或数据缺口导致无法确认时，终结该模拟订单并记录未确认，不扣模拟资金。
- 费用使用交易市场的公开费率和 `份额 × 费率 × 价格 × (1 − 价格)`，每档保留 5 位小数。未知费率或未经支持的费率曲线会停止开仓。模拟器不估计真实订单排队位置、其他订单竞争、撮合回执或返佣。 [官方费用说明](https://docs.polymarket.com/trading/fees)
- 两次快照之间的改变、公开流没有序号时无法发现的深档丢失、采集期间停机、凭证不可用及未收录历史都是数据缺口。原始日志可审计，回放输入是采样后的行情记录。默认目录与早期原型的 100 U 模拟账本分开。

## 回放和复盘

```sh
python3 -m polyagent replay --input data/btc5m-demo/synthetic.jsonl --db data/btc5m-demo/replay.sqlite
python3 -m polyagent report --db data/btc5m-demo/replay.sqlite --output data/btc5m-demo/replay.html
python3 -m polyagent status --db data/btc5m-demo/replay.sqlite --from 2026-11-04 --to 2026-11-05
```

回放按记录的接收时序重新算信号和模拟订单。重复导入相同记录会去重，混合数据来源或配置会被拒绝。可重复传入 `--input`，按时间顺序提供行情和补充结算文件。若要比较参数，修改一份配置副本的策略版本标签，并使用全新的数据库和 `python3 -m polyagent --config 自己的配置.toml replay …`。

报告包含净已实现收益、胜率、每笔盈亏、最长连亏、成交率、手续费和最大回撤，支持按市场期、UTC 下单日及策略版本拆分。成交率以有任意成交的订单数除以提交订单数，胜率以净收益为正的已结算交易数除以已结算交易数。分组回撤按组内已实现损益计算，账本最大回撤按保守持仓估值计算。`--from` 和 `--to` 使用左闭右开的下单时间筛选，可以传带偏移量的 ISO 时间，日期简写使用 UTC。选中订单按账本中已知的结算结果汇总。

可选 AI 复盘单独运行，只读取账本的汇总指标并写出建议 JSON。配置与策略执行不会消费这些建议。需要在本机设置 `OPENAI_API_KEY` 和 `OPENAI_MODEL`。离线演示、回放和模拟交易不会发送模型请求。

```sh
python3 -m polyagent review --db data/btc5m-demo/replay.sqlite --output data/btc5m-demo/advice.json
```

## 代码入口

| 文件 | 用途 |
| --- | --- |
| `config.toml` | 25 U 单笔预算、其他风控、策略版本、采样时效和执行延迟 |
| `polyagent/client.py`、`collector.py`、`market_ws.mjs`、`stream.py` | 公开发现、盘口订阅、本地盘口及最终结算 |
| `polyagent/market_state.py`、`strategy.py` | 盘口指标、数据质量、策略接口和基线概率 |
| `polyagent/ledger.py`、`execution.py` | 风控、订单生命周期、模拟撮合和 SQLite 审计 |
| `polyagent/metrics.py`、`report.py`、`openai_review.py` | 回放指标、HTML 报告和只读 AI 复盘 |
| `tests/` | 市场数据、断线、模拟执行、风险、结算、报告和复盘测试 |

## 验证记录

- 42 项 Python 测试通过，两个 Node.js 脚本通过语法检查。
- 合成演示共提交 5 笔，3 笔全部成交、1 笔部分成交、1 笔未确认。离线回放的订单、成交、结算和指标与演示一致，重复回放的 16 条记录全部去重。
- 已获取并校验一条官方 Gamma 历史市场响应，其规则使用 60 秒 TWAP，官方已结算方向为 Down。测试环境在请求当前及下一期时遇到 TLS 连接错误，公开 WebSocket、带凭证的 PolyBolt 和实际模型调用尚未完成端到端验证。 [历史市场](https://polymarket.com/event/btc-updown-5m-1789746900)
