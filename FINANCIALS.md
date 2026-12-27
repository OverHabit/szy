# 按股票代码查询财报

本页用于查现在能拿到的财务数据。历史回测另走 [按披露日读取年报](SELECTION.md) 的入口。两者的报告期间、更新方式和财务口径不同。

## 快速开始

Windows 解压验收包后双击 review.bat。macOS 或 Linux 在解压目录执行 bash review.sh。首次启动会在 app 目录创建虚拟环境并安装依赖，需要 Python 3.11 或 3.12 和网络。打开左侧「财报直查」，输入代码，点「联网查财报」。查看多家公司时可切换公司和报告期，下载历期摘要 CSV 或全量结果 JSON。

- 试查三地公司可输入 `600519 00700 AAPL`。A 股保留六位数字和前导零，1 至 5 位数字按港股识别。也支持 `000001.SZ`、`HK:700`、`0700.HK`、`TSLA`、`BRK-B` 等写法。基金和指数没有对应的上市公司三表。
- 对同一市场的多家公司，进入「组合选股 → 按代码查当前财报」即可比较当前质量。例如输入 `AAPL MSFT GOOGL`。两个页面共用最近一次提交的结果。重新提交同一代码也会联网，切换页签不重新请求。
- 不需要注册、密钥、预建财报库、历史样本或自选清单。系统把指定的代码发给第三方数据源。查询不修改自选、邮件、定时任务或历史回测。

## 直接在脚本中调用

验收包先进入 app 目录。若只用命令行或 Python 函数，只需要 financial_sources.py、financial_data.py 和 requests。

```bash
python -m pip install "requests>=2.31,<3"
python financial_data.py 600519 0700.HK AAPL
python financial_data.py BRK.B --json
python financial_data.py 002594 --no-filings
```

```python
from financial_data import get_financials, get_many

result = get_financials("00700")
print(result["status"], result["checked_at"], result["warnings"])
if result["latest"]:
    row = result["latest"]
    print(row["period_end"], row["currency"], row["revenue"], row["parent_profit"])
    balance, income, cashflow = row["statements"]

pool = get_many(["600519", "000001.SZ", "0700.HK", "AAPL"])
for item in pool:
    if item["status"] == "matched" and item["ttm"]:
        print(item["key"], item["ttm"])
```

单个代码格式错误会抛出异常。批量调用会按提交顺序去重，格式错误标记为 invalid，其他代码继续查询。命令行 --json 始终输出数组。任一代码未能取到报表时退出码为 1，已有结果仍会输出。--no-filings 跳过公告，不能用来证明报表已更新。

## 如何读结果

- reports 按报告期倒序排列，latest 为其中最新的一期。财报按代码请求最近 850 天，保留本财年一季度、上半年、前九个月、年报的累计口径，非自然年公司按自己的财年。资产负债表为期末数。金额以报告币种的基本单位表示，不折汇。网页指标卡换算为亿。
- revenue 是营收，A 股另列 total_revenue（营业总收入）。profit 为合并净利润，parent_profit 为归母净利润，cashflow 为经营活动现金流量净额。缺项为空。三表原始明细按资产负债表、利润表、现金流量表排列，A 股保留数据源字段，港美股保留科目代码和名称。
- ttm 对年报直接取全年利润与经营现金流。中间期按本期累计＋上财年全年－上财年同期计算两项流量，总资产和负债仍取本期末。关键字段、期间或币种不合要求时不计算。避免将单季值乘四或将缺失填零。
- filings 是本次查到的公告及原文入口，disclosed_on 优先取同一报告期匹配公告的最早日期，缺失时使用报表源标注的日期。checked_at 是本次查询的北京时间。公告日期没有时分秒，不能用作精确成交时点。

| 状态 | 含义 | 当前质量比较 |
| --- | --- | --- |
| matched | 找到同一报告期的公告，未识别到更晚期公告 | 有可用全年或滚动数据时参与 |
| unverified | 未找到同一期公告、未识别其报告期，或跳过核对 | 跳过 |
| lagging | 公告报告期比取到的报表更新 | 跳过 |
| pending / stale | 源端标注日期尚未到，或期末距今超过 550 天 | 跳过 |
| unavailable / invalid | 无可用三表或代码格式错误 | 跳过 |

同市场至少两家符合要求才展示比较。沿用原项目的质量分公式，用利润/资产、经营现金流/资产、低负债率三项百分位的均值。利润或经营现金流非正的公司会标注未通过。行业差异、不同财政年度和披露频率会影响可比性。历史选股仍依赖按信号日可知的历史数据，当前查询返回的重述数据不能倒填。

## 数据来源与边界

三张表来自东方财富数据中心的网页接口。A 股查巨潮资讯与东方财富公告，港股查港交所披露易，美股查 Nasdaq 的 SEC Filings 列表。会请求多份报表和有限条近期公告，不能当作完整公告档案。美股 6-K、8-K 可能包含业绩，程序不把表单的事件日当作财报期末。无法从标题确定港股报告期时同样保留原文入口。

这些公开接口可能限流、变更、暂时不可用或晚于公司披露。匹配只检查报告期，不验证每个科目、同一期更正和全部最新公告，也不能保证披露后立即有数字。重要数据请核对公告原文。当前版本不提供历史时点快照、后台监控或自动交易。
