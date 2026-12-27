"""Dated research calendar for the ChiNext 50. No prices or financial statements."""

import itertools
from datetime import date

import pandas as pd

FIRST = date(2025, 4, 1)
LAST = date(2026, 12, 24)
INDEX = "399673"
BASE_SOURCE = "https://static.cninfo.com.cn/finalpage/2025-03-31/1222938870.PDF"
RENAME_SOURCE = "https://static.cninfo.com.cn/finalpage/2025-02-15/1222544408.PDF"
# 159949 report §8.3.1 (2024-12-31, published 2025-03-31), excluding active holdings.
# Code 300114 became 302132 on 2025-02-17, before any usable signal.
BASE = frozenset(
    [
        "300001",
        "300002",
        "300003",
        "300014",
        "300015",
        "300017",
        "300033",
        "300059",
        "300073",
        "300118",
        "300122",
        "300124",
        "300136",
        "300142",
        "300207",
        "300223",
        "300274",
        "300308",
        "300316",
        "300339",
        "300346",
        "300347",
        "300373",
        "300394",
        "300408",
        "300413",
        "300418",
        "300433",
        "300442",
        "300450",
        "300474",
        "300476",
        "300496",
        "300502",
        "300573",
        "300604",
        "300724",
        "300735",
        "300750",
        "300751",
        "300759",
        "300760",
        "300763",
        "300782",
        "300803",
        "300896",
        "301236",
        "301301",
        "301308",
        "302132",
    ]
)
# Published on, effective from, additions, removals, exchange announcement.
CHANGES = [
    (
        "2025-06-03",
        "2025-06-16",
        "300024 300058 300115 300251 300458",
        "300003 300118 300142 300573 300751",
        "https://www.szse.cn/marketServices/message/index/dynamic/t20250603_613877.html",
    ),
    (
        "2025-11-28",
        "2025-12-15",
        "300255 300395 300548 300748 300857",
        "300001 300413 300735 300896 301301",
        "https://www.szse.cn/www/marketServices/message/index/dynamic/t20251128_617545.html",
    ),
    (
        "2026-05-29",
        "2026-06-15",
        "300390 300475 300620 300751 300757",
        "300002 300024 300122 300347 300759",
        "https://www.szse.cn/disclosure/notice/t20260529_620819.html",
    ),
    (
        "2026-11-27",
        "2026-12-14",
        "300285 300570 300666 301217 301526",
        "300015 300073 300251 300474 302132",
        "https://www.szse.cn/www/disclosure/notice/t20261127_624123.html",
    ),
]

# CNINFO p_stock2110, 008001, industry group. Effective date, category, symbols.
# Require a later signal date as the source has no intraday publication timestamp.
INDUSTRIES = [
    ("2024-02-08", "C26 化学原料和化学制品制造业", "300285"),
    ("2024-02-08", "C27 医药制造业", "300122 300142 300255 300573 301301"),
    ("2024-02-08", "C30 非金属矿物制品业", "300395 300748 301526"),
    ("2024-02-08", "C34 通用设备制造业", "300024"),
    (
        "2024-02-08",
        "C35 专用设备制造业",
        "300003 300316 300450 300604 300724 300751 300757 300760 300896",
    ),
    (
        "2024-02-08",
        "C38 电气机械和器材制造业",
        "300001 300014 300118 300124 300207 300274 300750 300763",
    ),
    (
        "2024-02-08",
        "C39 计算机、通信和其他电子设备制造业",
        "300073 300115 300136 300223 300308 300346 300373 300390 300394 300408 300433 300458 300474 300476 300502 300548 300570 300620 300666 300735 300782 300857 301217 301308 302132",
    ),
    ("2024-02-08", "F51 批发业", "300475"),
    ("2024-02-08", "I64 互联网和相关服务", "300002 300413 300418 300442"),
    ("2024-02-08", "I65 软件和信息技术服务业", "300017 300339 300496 301236"),
    ("2024-02-08", "J67 资本市场服务", "300059"),
    ("2024-02-08", "J69 其他金融业", "300033 300803"),
    ("2024-02-08", "L72 商务服务业", "300058"),
    ("2024-02-08", "M73 研究和试验发展", "300347 300759"),
    ("2024-02-08", "Q84 卫生", "300015"),
    ("2024-02-08", "R87 广播、电视、电影和录音制作业", "300251"),
    ("2024-04-11", "I65 软件和信息技术服务业", "300442"),
    ("2026-09-30", "C37 铁路、船舶、航空航天和其他运输设备制造业", "302132"),
]


def _apply(members, change):
    announced, effective, added, removed, _ = change
    new, old = set(added.split()), set(removed.split())
    if (
        announced >= effective
        or len(old) != len(new)
        or not old <= members
        or members & new
        or len(old) != len(removed.split())
        or len(new) != len(added.split())
    ):
        raise ValueError("成分调整的日期、调入或调出名单不一致")
    return (members - old) | new


def members_on(day):
    if not FIRST <= day <= LAST:
        raise ValueError(f"创业板50历史名单仅核对到 {FIRST} 至 {LAST}，不能外推。")
    members = BASE
    for change in CHANGES:
        if change[1] <= day.isoformat():
            members = _apply(members, change)
    if len(members) != 50:
        raise ValueError("创业板50名单数量异常。")
    return members


def sectors_on(day):
    return {
        s: (label, d)
        for d, label, symbols in INDUSTRIES
        if d < day.isoformat()
        for s in symbols.split()
    }


def snapshot(day):
    sectors = sectors_on(day)
    members = members_on(day)
    if not members <= sectors.keys():
        raise ValueError(f"{day} 缺少已生效行业记录。")
    return pd.DataFrame(
        [(pd.Timestamp(day), s, *sectors[s]) for s in sorted(members)],
        columns=["signal", "symbol", "sector", "sector_since"],
    )


def revisions(end=LAST):
    rows = [
        ("2025-03-31", str(FIRST), "起始名单", " ".join(sorted(BASE)), "", BASE_SOURCE),
        ("2025-02-15", "2025-02-17", "代码变更", "302132", "300114", RENAME_SOURCE),
    ]
    rows.extend(
        (a, e, "定期调整", ins, outs, url)
        for a, e, ins, outs, url in CHANGES
        if e <= str(end)
    )
    return (
        pd.DataFrame(
            rows,
            columns=[
                "announced",
                "effective",
                "reason",
                "added",
                "removed",
                "source_url",
            ],
        )
        .sort_values("effective")
        .reset_index(drop=True)
    )


def plan(benchmark, start, end):
    """Include only signal dates confirmed by the next benchmark session."""
    if not FIRST <= start < end <= LAST:
        raise ValueError(f"请选择 {FIRST} 至 {LAST} 以内的有效区间。")
    ts = pd.DatetimeIndex(benchmark.date).sort_values()
    ts = ts[ts <= pd.Timestamp(end)]
    days = [
        a.date()
        for a, b in itertools.pairwise(ts)
        if a.month != b.month and a.date() >= start
    ]
    if not days:
        raise ValueError("所选区间需要包含月末及下月首个交易日。")
    return pd.concat([snapshot(day) for day in days], ignore_index=True)


# First suspended date through (but excluding) actual reopening. A missing
# quote outside these intervals must not be reclassified as a suspension.
HALTS = [
    (
        "300373",
        "2025-03-13",
        "2025-03-27",
        "https://static.cninfo.com.cn/finalpage/2025-03-13/1222784401.PDF",
        "https://static.cninfo.com.cn/finalpage/2025-03-27/1222913618.PDF",
    ),
    (
        "300620",
        "2025-07-29",
        "2025-08-12",
        "https://static.cninfo.com.cn/finalpage/2025-07-29/1224318639.PDF",
        "https://pdf.dfcfw.com/pdf/H2_AN202508111725648195_1.pdf",
    ),
    (
        "300442",
        "2026-02-06",
        "2026-02-24",
        "https://static.cninfo.com.cn/finalpage/2026-02-06/1224969514.PDF",
        "https://static.cninfo.com.cn/finalpage/2026-02-14/1224982016.PDF",
    ),
    (
        "300142",
        "2026-03-17",
        "2026-03-19",
        "https://pdf.dfcfw.com/pdf/H2_AN202603161820577646_1.pdf",
        "https://static.cninfo.com.cn/finalpage/2026-03-19/1225016639.PDF",
    ),
]


def mark_prices(prices, sessions):
    """Keep inactive bars for momentum history, marks, disposal and passive holdings."""
    x = prices.copy()
    symbol = x.symbol.iloc[0]
    x["event"] = ""
    x["event_source"] = ""
    x["known_on"] = ""
    for ticker, begin, resume, url, _ in HALTS:
        if ticker != symbol:
            continue
        halt = sessions[(sessions >= begin) & (sessions < resume)]
        if halt.empty:
            continue
        if x.date.isin(halt).any():
            raise ValueError(f"{ticker} 停牌日存在成交，需核对公告与行情。")
        missing = pd.DataFrame(
            {
                "date": halt,
                "symbol": symbol,
                "open": float("nan"),
                "close": float("nan"),
                "event": "suspend",
                "known_on": begin,
                "event_source": url,
                "price_source": "停牌公告",
            }
        )
        x = (
            pd.concat([x, missing], ignore_index=True)
            .sort_values("date")
            .reset_index(drop=True)
        )
    unknown = sessions.difference(pd.DatetimeIndex(x.date))
    if not unknown.empty:
        raise ValueError(
            f"{symbol} 在 {unknown[0].date()} 等 {len(unknown)} 天无行情且未核实停牌。停止回测，未删除该股票。"
        )
    dates = x.date.dt.strftime("%Y-%m-%d")
    x["eligible"] = ((dates >= str(FIRST)) & (symbol in BASE)).astype(int)
    for _, effective, ins, outs, _ in CHANGES:
        if symbol in ins.split() or symbol in outs.split():
            x.loc[dates >= effective, "eligible"] = int(symbol in ins.split())
    x["sector"] = "未生效"
    for d, label, symbols in INDUSTRIES:
        if symbol in symbols.split():
            x.loc[dates > d, "sector"] = label
    return x


def audit_pool(pool, prices, result):
    """Classify every expected constituent, including those with no quote or score."""
    actual = result.rankings
    observed = prices[["date", "symbol", "close", "eligible"]].rename(
        columns={"date": "signal"}
    )
    table = pool.merge(observed, on=["signal", "symbol"], how="left", validate="1:1")
    if not table.loc[table.close.notna(), "eligible"].eq(1).all():
        raise ValueError("行情入池标志与当期成分不符")
    table = table.merge(
        actual[
            ["signal", "symbol", "sector", "quality", "quality_status", "qualified"]
        ],
        on=["signal", "symbol", "sector"],
        how="outer",
        validate="1:1",
        indicator=True,
    )
    if table._merge.eq("right_only").any():
        raise ValueError("候选股或行业不属于当期成分")
    table["candidate"] = table._merge.eq("both")
    table["scored"] = table.quality.notna()
    table["passed"] = table.qualified.eq(True)
    table["reason"] = table.quality_status.fillna("动量历史不足或波动无效")
    table.loc[table.close.isna(), "reason"] = "信号日无行情"
    table = table.drop(columns=["_merge", "eligible", "quality_status", "qualified"])
    monthly = (
        table.groupby("signal")
        .agg(
            members=("symbol", "size"),
            candidates=("candidate", "sum"),
            scored=("scored", "sum"),
            passed=("passed", "sum"),
        )
        .reset_index()
    )
    monthly["coverage"] = monthly.scored / monthly.candidates
    monthly["missing_quotes"] = (
        monthly.signal.map(table[table.close.isna()].groupby("signal").size())
        .fillna(0)
        .astype(int)
    )
    prev = None
    for i, day in enumerate(monthly.signal):
        now = set(table.loc[table.signal.eq(day), "symbol"])
        prior = prev if prev is not None else now
        monthly.loc[i, "added"] = " ".join(sorted(now - prior))
        monthly.loc[i, "removed"] = " ".join(sorted(prior - now))
        prev = now
    return monthly, table


def exits(result, members):
    """Explain each actual full disposal using only information available at signal time."""
    sales = result.trades.query("amount < 0 and target == 0").copy()
    membership = set(zip(members.signal, members.symbol))
    scores = result.rankings.set_index(["signal", "symbol"])

    def why(row):
        key = (row.signal, row.symbol)
        if key not in membership:
            return "调出成分"
        if key not in scores.index:
            return "动量历史不足或信号日无行情"
        if row.portfolio in ("动量＋质量", "有财报的动量"):
            candidate = scores.loc[key]
            if pd.isna(candidate.quality) or (
                row.portfolio == "动量＋质量" and not candidate.qualified
            ):
                return candidate.quality_status
        return "排名或行业上限"

    sales["reason"] = [why(row) for row in sales.itertuples()]
    return sales
