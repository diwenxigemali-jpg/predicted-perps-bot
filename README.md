# diwen-perps

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/diwenxigemali-jpg/predicted-perps-bot/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/diwenxigemali-jpg/predicted-perps-bot/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

[永续周赛](https://make.fun/bounty/predicted-perps-week-01) · 北京时间 2027-01-03 07:48 截止。只处理 Hyperliquid 的 BTC、ETH 线性永续。

每 60 秒读取 [Kraken Futures](https://futures.kraken.com/api/charts/v1/trade/PF_XBTUSD/15m) 的 15 分钟 K 线。用 120 根已收盘数据计算 EMA12/36，偏差超过 ±0.1% 才顺势开仓，反向信号平仓。96 个对数收益率的样本标准差乘 √96 作为日波动率，设 0.5% 下限。

单腿名义仓位取权益的 9%、0.15% 除以日波动率、0.5% 除以 2% 三者最小值。组合开仓预算 18%，已持仓按标记检查 20% 上限。止损 1.5%，止盈 3%，超时 12 小时，冷却 2 小时。3% 回撤时已有仓位减半一次，新预算减半。5% 时尝试全平并停开。按轮询执行，跨场所基差、跳空、断线可能使实际损失或敞口超过计划。

干跑用示例步长 0.0001，假定可做空。鉴权列表中 BTC、ETH 数量步长分别为 0.00001、0.0001，均未返回 shortable。未明确允许做空时，策略跳过空头入场。模拟模式只认列表中精确匹配、可交易且乘数为 1 的永续，不做现货。

## 运行与安全

推荐 Python 3.13，仅用标准库。在本目录执行。默认单轮退出，`DRY_RUN=1`，即使环境里有密钥也不读取。干跑从空仓和 100,000 模拟美元开始，只打印决策，不模拟成交。无网络时用 `--demo`。

| 命令 | 用途 |
| --- | --- |
| `python main.py` | 默认使用免费公开行情做一轮决策 |
| `python main.py --demo` | 离线合成数据，强制要求干跑 |
| `python main.py --loop` | 常驻轮询，默认仍然干跑 |

只有显式设置 `DRY_RUN=0` 才能访问 predicted.gg 的账户及模拟交易接口。仅通过环境变量 `PREDICTED_API_KEY` 注入本 agent 的密钥，代码会核对账户 ID。不要把凭证写进源码、日志或仓库。已核对账户和绑定回执。未运行策略交易。

- **提交前**设置 `MF_COMMIT8` 为对应策略 Git commit 的前八位小写十六进制字符。缺省 `00000000` 仅供干跑。每笔开仓、减仓和平仓使用 `client_order_id=mf1.<commit8>.<n>`，n 持久递增。
- `STATE_DIR` 默认脚本目录。纸面交易必须指定仓库外的持久目录，每个 agent 只运行一个实例。按 handle 与 demo、dry、paper 分开保存 JSON。请勿提交或重置运行状态。日志写标准错误。
- 实例持有独占锁。账户不符或鉴权失败时退出码为 78。GET 超时自动退避，循环在故障后重试。发送前原子保存意图，重启时按 ID 查询终态，按账户实际持仓继续。未确认、部分成交都会暂停决策，包括退出单。长期查不到 ID 时须人工核对订单与状态，避免重复交易。
- SIGINT/SIGTERM 默认停机保仓，`CLOSE_ON_EXIT=1` 额外尝试一次全平。常驻模拟模式在截止前 60 分钟停止新开、前 30 分钟起尝试全平，截止后不再发单。停机、断网或市场不可交易时不能保证平仓。
- 赛窗目标为至少 10 笔成交，已接受订单中至少 80% 的标签合规。成交次数、正收益和排名均无保证。

## 文件与核验

`PREDICTED.json` 含公开 handle、绑定请求及平台签名回执。BTC-USD 的 1 美元限价绑定买单已撤销，成交量为零。入口在存在 `/bot/PREDICTED.json` 和 `/output` 的默认沙箱调用中原样复制文件后退出，不联网。程序没有绑定或签名功能。

[公开 API](https://predicted.gg/openapi.json) 定义了 Bearer 鉴权、`/v1/account`、`/v1/positions`、`/v1/instruments` 和 `/v1/orders`。代码用字符串数量、市价、gtc 和 open/close。接口路径见 main.py，运行和对账逻辑见 runtime.py。已查验合约类型、场所和绑定单撤单终态。持仓标记和策略成交仍需在运行时核对。缺少类型或场所确认时停止相关操作。
