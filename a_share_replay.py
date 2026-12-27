"""On-demand A-share portfolio research. Inputs remain in memory unless explicitly exported."""

from __future__ import annotations

import argparse
import io
import json
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

from annual_reports import annual_reports, retry_downloads
from financial_data import CN_TIME
from financial_sources import symbol_key
from market_data import fetch_replay_prices
from quant_core import SelectionResult, run_selection

BENCHMARK = "510300"


def parse_codes(raw):
    codes = []
    for token in re.split(r"[,，、;；\s]+", raw.strip()):
        if not token:
            continue
        market, s = symbol_key(token).split(":")
        if market != "A" or not s.startswith(("60", "68", "00", "30")):
            raise ValueError("请填写沪深 A 股六位代码，不能混入 ETF、港股或美股。")
        if s not in codes:
            codes.append(s)
    if len(codes) < 2:
        raise ValueError("去重后请至少输入两只不同的股票。")
    return codes


@dataclass
class Replay:
    result: SelectionResult
    prices: pd.DataFrame
    reports: pd.DataFrame
    config: dict
    audit: dict = field(default_factory=dict)

    def bundle(self):
        """Portable CSVs plus inputs for reproduction in the existing CSV mode."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr(
                "settings.json", json.dumps(self.config, ensure_ascii=False, indent=2)
            )
            for k, v in {
                "prices": self.prices,
                "reports": self.reports,
                **vars(self.result),
                **self.audit,
            }.items():
                out.writestr(
                    k + ".csv",
                    v.to_csv(
                        index=k in {"nav", "annual", "metrics"}, date_format="%Y-%m-%d"
                    ).encode("utf-8-sig"),
                )
        return buf.getvalue()


def run_replay(
    raw,
    start,
    end,
    count=2,
    weight=40,
    fee=10,
    progress=None,
    *,
    historical=False,
    sector_max=None,
):
    codes = [] if historical else parse_codes(raw)
    start, end = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    if start >= end or end >= datetime.now(CN_TIME).date():
        raise ValueError("起始日须早于截止日，截止日最晚为北京时间昨天。")
    if (
        not 1 <= count <= (50 if historical else len(codes))
        or not 0 <= weight <= 100
        or not 0 <= fee <= 100
    ):
        raise ValueError(
            "持股数需在 1 和去重后的股票数之间，权重和单边成本需在 0 至 100 之间。"
        )
    warmup = (start - timedelta(days=470)).replace(day=1)
    if sector_max is None:
        sector_max = count
    if not 1 <= sector_max <= count or (not historical and sector_max != count):
        raise ValueError("历史行业上限需在 1 和持股数之间，固定名单不支持行业限制。")
    if historical:
        import chinext50 as calendar

        if raw or not calendar.FIRST <= start < end <= calendar.LAST:
            raise ValueError(
                f"历史模式无需额外代码，可选区间为 {calendar.FIRST} 至 {calendar.LAST}。"
            )

    def update(n, label):
        if progress:
            progress(n, 2 * len(codes) + 1, label)

    def quotes(s):
        return fetch_replay_prices(s, warmup, end, benchmark=s == BENCHMARK)

    update(0, "读取基准与股票后复权行情")
    prices = [quotes(BENCHMARK)]
    idx = pd.DatetimeIndex(prices[0].date)
    if historical:
        members = calendar.plan(prices[0], start, end)
        dates = {s: g.signal.dt.date.tolist() for s, g in members.groupby("symbol")}
        codes = sorted(dates)
        prices[0] = prices[0].assign(eligible=1)
    update(1, "已获取基准 " + BENCHMARK)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for n, frame in enumerate(pool.map(quotes, codes), 2):
            prices.append(calendar.mark_prices(frame, idx) if historical else frame)
            update(n, "已获取 " + codes[n - 2] + " 行情")
    p = pd.concat(prices, ignore_index=True)
    if not p.date.isin(idx).all():
        raise ValueError("基准交易日期不完整，不能确认成交时间。")
    rows = []
    for n, s in enumerate(codes, len(prices)):
        update(n, "核对 " + s + " 历年公告及合并报表")
        try:
            docs = (
                annual_reports(s, start, end, signals=dates[s])
                if historical
                else annual_reports(s, start, end)
            )
        except (
            requests.RequestException,
            LookupError,
            TypeError,
            ValueError,
            AttributeError,
        ) as exc:
            raise ValueError(
                f"{s} 公告目录读取失败，请稍后重试（{type(exc).__name__}）。"
            ) from exc
        if not docs:
            raise ValueError(
                f"{s} 没有找到对应区间的年报，未自动删股。请核对代码、上市时间和回测日期。"
            )
        rows.extend(docs)
    if any(d["audit"] in {"原文请求失败", "未取得 PDF 原文"} for d in rows):
        update(2 * len(codes), "重新获取未成功下载的原始年报")
        retry_downloads(rows)
    reports = pd.DataFrame(rows)
    update(2 * len(codes), "逐月筛选、模拟成交并计算基准")
    if not reports.audit.eq("通过").any():
        raise ValueError("没有可确认的年报，停止回测。请核对 PDF 来源或改用历史 CSV。")
    result = run_selection(
        p,
        reports,
        BENCHMARK,
        start,
        end,
        count,
        sector_max,
        weight / 100,
        fee,
        compare_hold=True,
    )
    config = {
        "codes": codes,
        "benchmark": BENCHMARK,
        "start": str(start),
        "end": str(end),
        "count": count,
        "sector_max": sector_max,
        "quality_weight": weight / 100,
        "fee_bps": fee,
        "compare_hold": True,
        "adjust": "hfq",
        "queried_at": datetime.now(CN_TIME).isoformat(timespec="seconds"),
    }
    audit = {}
    if historical:
        from selection_review import reconcile

        monthly, detail = calendar.audit_pool(members, p, result)
        if not monthly.scored.eq(monthly.candidates).all():
            missing = detail.loc[detail.candidate & ~detail.scored, "symbol"].unique()
            raise ValueError(
                "以下候选股存在不能确认的历史年报，已停止展示收益，请核对原文或使用历史 CSV。"
                + "、".join(missing)
            )
        reconcile(result, p)
        config.update(
            universe=calendar.INDEX,
            calendar_end=str(calendar.LAST),
            version="2026.12.27.2",
        )
        audit = {
            "monthly": monthly,
            "members": detail,
            "changes": calendar.revisions(end),
            "exits": calendar.exits(result, members),
            "suspensions": pd.DataFrame(
                [
                    row if row[2] <= str(end) else (row[0], row[1], "", row[3], "")
                    for row in calendar.HALTS
                    if row[0] in codes
                    and row[1] <= str(end)
                    and row[2] > str(idx.min().date())
                ],
                columns=["symbol", "begin", "resume", "source", "resume_source"],
            ),
        }
    update(2 * len(codes) + 1, "完成")
    return Replay(result, p, reports, config, audit)


def main():
    parser = argparse.ArgumentParser(
        description="按沪深 A 股代码联网回测，使用原始年报和后复权行情"
    )
    parser.add_argument("codes", nargs="*")
    parser.add_argument(
        "--chinext50", action="store_true", help="创业板50历史成分，不另填代码"
    )
    parser.add_argument("--sector-max", type=int, help="历史模式每行业持股上限")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--count", type=int, default=2)
    parser.add_argument("--weight", type=int, default=40, help="质量权重百分数")
    parser.add_argument("--fee", type=int, default=10, help="模拟单边成本，基点")
    parser.add_argument("--out", type=Path, help="可选，保存为新的 ZIP 文件")
    args = parser.parse_args()
    if args.chinext50:
        from chinext50 import FIRST, LAST

        args.start = args.start or str(FIRST)
        args.end = args.end or str(LAST)
    else:
        args.start = args.start or "2022-01-01"
        args.end = args.end or str(datetime.now(CN_TIME).date() - timedelta(days=1))
    try:
        run = run_replay(
            " ".join(args.codes),
            args.start,
            args.end,
            args.count,
            args.weight,
            args.fee,
            historical=args.chinext50,
            sector_max=args.sector_max,
        )
        r = run.result
        pool = "创业板50历史成分" if args.chinext50 else "固定股票池"
        print(
            f"{r.nav.index[0]:%Y-%m-%d} 至 {r.nav.index[-1]:%Y-%m-%d}，基准 {BENCHMARK}，{pool}，不代表全市场。"
        )
        print("可评分记录", r.rankings.quality.count(), "/", len(r.rankings))
        print(r.metrics.round(5).to_string())
        issues = run.reports[run.reports.audit != "通过"]
        if not issues.empty:
            print("以下版本已停用，报告缺项影响质量覆盖")
            print(
                issues[["symbol", "period_end", "filed_at", "audit"]].to_string(
                    index=False
                )
            )
        if args.out:
            if args.out.suffix.lower() != ".zip":
                parser.error("--out 请指定新的 .zip 文件")
            with args.out.open("xb") as out:
                out.write(run.bundle())
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
