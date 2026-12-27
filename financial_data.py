"""On-demand statements for a single code or an explicit list. No data files required."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from requests import RequestException

from financial_sources import FIELDS, filings, statements, symbol_key

CN_TIME = timezone(timedelta(hours=8))
KIND = {"Q1": "一季度", "H1": "上半年", "9M": "前九个月", "FY": "全年"}
LABELS = {
    "revenue": "营业收入",
    "profit": "净利润",
    "parent_profit": "归母净利润",
    "cashflow": "经营现金流净额",
    "assets": "总资产",
    "liabilities": "总负债",
}
DOC_SOURCES = {
    "A": "巨潮资讯 / 东方财富公告",
    "HK": "港交所披露易",
    "US": "Nasdaq SEC Filings",
}


def _days(a, b):
    return (date.fromisoformat(a) - date.fromisoformat(b)).days


def trailing(rows):
    """Never mix currencies, quarter-only flows or unmatched fiscal periods."""
    if not rows:
        return None
    current = rows[0]
    if (
        not current["currency"]
        or any(current.get(c) is None for c in FIELDS)
        or current["assets"] <= 0
        or current["liabilities"] < 0
    ):
        return None
    out = {k: current[k] for k in ("symbol", "period_end", "currency", *FIELDS)}
    out["basis"] = current["kind"]
    if current["kind"] == "FY":
        if (
            current.get("start")
            and not 350 <= _days(current["period_end"], current["start"]) <= 380
        ):
            return None
        return out
    previous = next(
        (
            x
            for x in rows
            if x["kind"] == current["kind"]
            and 350 <= _days(current["period_end"], x["period_end"]) <= 380
        ),
        None,
    )
    annual = next(
        (
            x
            for x in rows
            if x["kind"] == "FY" and x["period_end"] < current["period_end"]
        ),
        None,
    )
    if (
        not previous
        or not annual
        or previous["period_end"] >= annual["period_end"]
        or any(
            x["currency"] != current["currency"]
            or x.get("profit") is None
            or x.get("cashflow") is None
            for x in (annual, previous)
        )
    ):
        return None
    if current["market"] != "A" and not current.get("start"):
        return None
    if current.get("start") and (
        _days(current["start"], annual["period_end"]) != 1
        or not previous.get("start")
        or previous["start"] != annual.get("start")
        or not 350 <= _days(annual["period_end"], annual["start"]) <= 380
    ):
        return None
    for field in ("profit", "cashflow"):
        out[field] += annual[field] - previous[field]
    out["basis"] = "TTM"
    return out


def _read(future, label, warnings):
    try:
        return future.result()
    except (
        RequestException,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
    ) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        warnings.append(f"{label}未取到（{reason}）")
        return []


def get_financials(code: str, *, include_filings: bool = True) -> dict:
    """Always query upstream. Report dates identify periods, never historical availability."""
    key = symbol_key(code)
    market = key.split(":")[0]
    today = datetime.now(CN_TIME).date()
    warnings = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        data = pool.submit(statements, key, today)
        news = pool.submit(filings, key, today) if include_filings else None
        rows = _read(data, "财务报表", warnings)
        docs = _read(news, "披露公告", warnings) if news else []
    now = datetime.now(CN_TIME)
    latest = rows[0] if rows else None
    period = latest["period_end"] if latest else ""
    known = max((d["period"] for d in docs if d["period"]), default=None)
    matches = [d for d in docs if d["period"] == period]
    filed = min((d["filed"] for d in matches), default=None)
    matched = bool(matches)
    ttm = None
    if not latest:
        status = "unavailable"
        if docs:
            warnings.append("本次只有公告，请打开原文查看。")
    elif known and known > period:
        status = "lagging"
        warnings.append(f"已发现截至 {known} 的公告，三表只到 {period}，暂不评分。")
    elif latest.get("notice") and latest["notice"] > today.isoformat() and not matched:
        status = "pending"
        warnings.append("源端标记的公告日期尚未到，暂不评分。")
    elif _days(today.isoformat(), period) > 550:
        status = "stale"
        warnings.append("报告期距今超过 550 天，暂不评分。")
    else:
        status = "matched" if matched else "unverified"
        if not matched:
            warnings.append("未核对到同一报告期的公告，无法确认是否有更新。")
        ttm = trailing(rows)
        if not ttm:
            warnings.append(
                "三表不全、财期或币种不匹配，无法计算近十二个月指标，暂不评分。"
            )
    if latest:
        missing = [v for k, v in LABELS.items() if latest.get(k) is None]
        if missing:
            warnings.append("本期未取到" + "、".join(missing) + "，缺项保留为空。")
    return {
        "key": key,
        "checked_at": now.isoformat(timespec="seconds"),
        "source": "东方财富",
        "filing_source": DOC_SOURCES[market] if include_filings else None,
        "status": status,
        "latest": latest,
        "latest_filing_period": known,
        "disclosed_on": filed or (latest and latest["notice"]),
        "ttm": ttm,
        "reports": rows,
        "filings": docs,
        "warnings": warnings,
    }


def get_many(codes, *, include_filings=True):
    """De-duplicate within one submission. Never reuse a previous submission."""
    if isinstance(codes, str):
        codes = [codes]
    out = {}
    for code in codes:
        try:
            key = symbol_key(code)
        except (TypeError, ValueError) as exc:
            out[str(code)] = {
                "key": str(code),
                "status": "invalid",
                "warnings": [str(exc)],
                "latest": None,
                "reports": [],
                "filings": [],
                "ttm": None,
            }
            continue
        if key not in out:
            out[key] = get_financials(key, include_filings=include_filings)
    return list(out.values())


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="输入股票代码，在线获取 A 股、港股和美股财务报表"
    )
    parser.add_argument("codes", nargs="+", help="示例 600519 0700.HK AAPL")
    parser.add_argument(
        "--json", action="store_true", help="输出每家公司的三表、状态和公告链接"
    )
    parser.add_argument(
        "--no-filings", action="store_true", help="只取报表，跳过公告核对"
    )
    args = parser.parse_args(argv)
    data = get_many(args.codes, include_filings=not args.no_filings)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, allow_nan=False))
    else:
        for item in data:
            latest = item["latest"]
            print(item["key"], item.get("checked_at", ""), item["status"])
            if latest:
                print(
                    latest["name"],
                    latest["period_end"],
                    KIND[latest["kind"]],
                    latest["currency"],
                    "披露日",
                    item["disclosed_on"] or "待核对",
                )
                if latest.get("total_revenue") is not None:
                    print("  营业总收入", latest["total_revenue"])
                for k, v in LABELS.items():
                    print(" ", v, latest[k] if latest[k] is not None else "—")
            for w in item["warnings"]:
                print("  提示", w)
            if item["filings"]:
                doc = next(
                    (
                        d
                        for d in item["filings"]
                        if d["period"] == item["latest_filing_period"]
                    ),
                    item["filings"][0],
                )
                print(" ", doc["title"], doc["url"])
    return int(any(not x["latest"] for x in data))


if __name__ == "__main__":
    raise SystemExit(main())
