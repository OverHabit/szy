# A股策略实验室

个人使用的 Streamlit 策略研究工具，支持 A 股和 ETF 回测、自选信号与本地收盘报告。

- 在线网页：https://9s5ky5xuwk4ohrjj5sdk8t.streamlit.app
- GitHub：https://github.com/OverHabit/szy
- 仅用于研究，不构成投资建议，不自动下单。

## 主要功能

- 双均线趋势、放量突破两种策略。
- K 线、成交量、买卖点、收益、回撤、指标和交易记录。
- 页面内解释策略、参数和绩效指标。
- 自选股与 ETF 配置，可一键运行全部启用项目。
- 正式日线优先；收盘后日线尚未更新时，用腾讯实时收盘行情临时计算并标注“预估”和报价时刻。
- 行情失败时自动尝试备用来源及本地缓存。

## 本地启动

```bash
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

浏览器访问 `http://localhost:8501`。Windows 也可以运行 `start_app.bat`。

自选配置保存在 `.data/watchlist.db`。配置同步令牌后会通过 GitHub 的 `watchlist-state` 分支同步清单。公开仓库中的清单可被他人读取。仅做本地验收时请设置环境变量 `WATCHLIST_SYNC_DISABLED=1`，使用独立目录，避免与日常自选混用。

## WorkBuddy 收盘邮件

当前只保留本地 WorkBuddy 流程，暂不做云端定时推送：

1. WorkBuddy 在工作日收盘后调用 `run_daily_signal.sh`。
2. 脚本读取本机自选配置并运行一次，输出报告，同时保存到 `.data/reports/日期.txt`。
3. WorkBuddy 读取标准输出，通过已连接的邮箱发送。

脚本本身不含邮箱地址、授权码或发信功能。它不会等待正式日线：若当日日线尚未发布，会使用 15:00 后的实时收盘价预估；实时行情也不可用时会明确标注旧日线或数据异常。

手动验证：

```bash
bash run_daily_signal.sh
```

退出码 `0` 表示报告已生成，`10` 表示非交易日跳过，其他值表示运行失败。WorkBuddy 是否已经启用、触发时间和邮箱投递状态属于客户端配置，不保存在本仓库。

## 核心文件

| 文件 | 用途 |
|---|---|
| `app.py` | Streamlit 主页面 |
| `watchlist_ui.py` | 自选配置与一键运行 |
| `watchlist_store.py` | 本地 SQLite 配置 |
| `market_data.py` | 行情获取、回退与缓存 |
| `quant_core.py` | 策略和回测计算 |
| `daily_signal.py` | 收盘信号报告 |
| `run_daily_signal.sh` | WorkBuddy 本地调用入口 |
| `PROJECT_STATUS.md` | 当前状态与待办 |

## 回测口径

- 收盘产生目标仓位，下一根日线开盘模拟全仓买入或卖出。最后一根日线产生的信号不提前成交。
- 单边费率为 f，按成交额计费。投入金额为 1 时买入份额为 1 / [买入开盘价 × (1 + f)]，卖出所得为份额 × 卖出开盘价 × (1 - f)。允许小数份额。
- 持仓中按期末收盘价估值，卖出日期与卖出价留空。逐笔收益连乘（含未平仓浮动收益）与期末净值一致。基准仍按首尾收盘价计算，不扣费用。
- 默认使用前复权日线。
- 尚未完整模拟滑点、停牌、涨跌停、税费差异和实际成交价格。

## 验收 2026.12.26.1

安装本项目依赖后运行 `python -m pip install pytest` 和 `python -m pytest -q`。测试使用模拟行情和临时数据库，不需要 GitHub 令牌。

在 `test_quant_core.py` 的跳空样例中，收盘 102 触发买入，下一日开盘 108 成交。收盘 106 触发卖出，下一日开盘 105 成交。零费用时，净值和交易记录均为 105 / 108 − 1，约 −2.78%。

跨设备安装和 GitHub 使用见 [CROSS_DEVICE_SETUP.md](CROSS_DEVICE_SETUP.md)。
