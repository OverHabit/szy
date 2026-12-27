"""Public statement and filing feeds. No account, secret or proxy configuration."""

from __future__ import annotations

import html
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

EM = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
CN = "https://www.cninfo.com.cn/new/fulltextSearch/full"
HK = "https://www1.hkexnews.hk"
FORMS = {"10-Q", "10-K", "20-F", "40-F", "6-K", "8-K"}
FIELDS = ("assets", "liabilities", "profit", "cashflow")
TABLES = {
    "A": ("F10_FINANCE_GBALANCE", "F10_FINANCE_GINCOME", "F10_FINANCE_GCASHFLOW"),
    "US": ("USF10_FN_BALANCE", "USF10_FN_INCOME", "USSK_FN_CASHFLOW"),
    "HK": ("HKF10_FN_BALANCE", "HKF10_FN_INCOME", "HKSK_FN_CASHFLOW"),
}
PERIODS = {"001": "FY", "002": "H1", "003": "Q1", "004": "9M"}
A_PERIODS = {"年报": "FY", "半年报": "H1", "中报": "H1", "一季报": "Q1", "三季报": "9M"}


def symbol_key(code: str) -> str:
    """Require six digits for mainland stocks so leading zeros are never lost."""
    if not isinstance(code, str):
        raise TypeError("代码请用字符串，保留 A 股前导零")
    key = code.strip().upper()
    match = re.fullmatch(r"(?:(A|SH|SZ|BJ):?)?([0-9]{6})(?:\.(SH|SZ|BJ))?", key)
    if match:
        prefix, symbol, suffix = match.groups()
        exchange = {
            "6": "SH",
            "0": "SZ",
            "3": "SZ",
            "4": "BJ",
            "8": "BJ",
            "9": "BJ",
        }.get(symbol[0])
        if any(part not in (None, "A", exchange) for part in (prefix, suffix)):
            raise ValueError("市场后缀与 A 股代码不符")
        return "A:" + symbol
    match = re.fullmatch(r"(?:HK:?)?([0-9]{1,5})(?:\.HK)?", key)
    if match:
        return "HK:" + match[1].zfill(5)
    key = key.removeprefix("US:")
    if re.fullmatch(r"[A-Z][A-Z0-9]{0,9}(?:[._-][A-Z])?", key):
        return "US:" + key.replace("-", ".").replace("_", ".")
    raise ValueError(
        "请用六位 A 股代码、港股数字代码或美股代码，如 600519、0700.HK、AAPL"
    )


def request(url, **params):
    for attempt in range(2):
        try:
            r = requests.get(
                url,
                params=params,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                timeout=(5, 12),
            )
            r.raise_for_status()
            if url.endswith("prefix.do"):
                if "(" not in r.text:
                    raise ValueError("披露易返回格式异常")
                return json.loads(r.text.split("(", 1)[1].rsplit(")", 1)[0])
            return r.json()
        except (
            requests.Timeout,
            requests.ConnectionError,
            requests.HTTPError,
            ValueError,
        ) as exc:
            if attempt or (
                isinstance(exc, requests.HTTPError) and exc.response.status_code < 500
            ):
                raise
            time.sleep(0.6)


def _day(s):
    return date.fromisoformat(str(s)[:10]).isoformat()


def _us_date(s):
    return datetime.strptime(s, "%m/%d/%Y").date().isoformat()


def _number(v):
    if v is None or v in ("", "--", "-"):
        return None
    result = float(v)
    if not math.isfinite(result):
        raise ValueError("非有限财务值")
    return result


def _table(market, symbol, table, now, get):
    long = market != "A"
    # Retrieve all fields in a bounded rolling window. Do not split a period at page 1.
    query = f'(SECURITY_CODE="{symbol}")'
    if long:
        query += '(DATE_TYPE_CODE in ("001","002","003","004"))'
    query += f"(REPORT_DATE>='{(now - timedelta(days=850)).isoformat()}')"
    result = []
    for page in range(1, 9):
        obj = get(
            EM,
            reportName="RPT_" + table,
            columns="ALL",
            filter=query,
            source="SECURITIES" if long else "HSF10",
            client="PC",
            pageNumber=page,
            pageSize=500 if long else 20,
            sortTypes="-1,1" if long else "-1",
            sortColumns="REPORT_DATE,STD_ITEM_CODE" if long else "REPORT_DATE",
        )
        block = obj.get("result")
        if not block and market == "A" and obj.get("code") == 9201:
            alias = "RPT_DMSK_FN_" + table.split("_")[-1][1:]
            block = get(
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                reportName=alias,
                columns="ALL",
                filter=query,
                pageSize=20,
                pageNumber=page,
                sortTypes="-1",
                sortColumns="REPORT_DATE",
                source="WEB",
                client="PC",
            ).get("result")
        if not block or not block["data"]:
            if page == 1:
                return []
            raise ValueError(f"{table} 报表缺页")
        result.extend(block["data"])
        if page >= int(block["pages"]):
            if len(result) != int(block["count"]):
                raise ValueError("财报分页不完整")
            break
    else:
        raise ValueError("财报分页超限")
    if (
        any(x["SECURITY_CODE"] != symbol for x in result)
        or len({x["SECUCODE"] for x in result}) != 1
    ):
        raise ValueError("返回代码与请求不一致或有歧义")
    return result


def normalize(market, symbol, tables, now):
    """Keep cumulative Q1, half, nine months and FY separate even at an identical endpoint."""
    periods = {}
    accounts = set()
    for i, rows in enumerate(tables):
        for x in rows:
            accounts.add(x["SECUCODE"])
            end = _day(x["REPORT_DATE"])
            kind = (
                A_PERIODS.get(x["REPORT_TYPE"])
                if market == "A" and x.get("REPORT_TYPE")
                else PERIODS.get(x.get("DATE_TYPE_CODE"))
            )
            if not kind or end > now.isoformat():
                continue
            rec = periods.setdefault(
                (end, kind),
                {
                    "market": market,
                    "symbol": symbol,
                    "name": x["SECURITY_NAME_ABBR"],
                    "period_end": end,
                    "kind": kind,
                    "currency": None,
                    "notice": None,
                    "assets": None,
                    "profit": None,
                    "cashflow": None,
                    "liabilities": None,
                    "revenue": None,
                    "total_revenue": None,
                    "parent_profit": None,
                    "start": None,
                    "statements": [{}, {}, {}],
                },
            )
            currency = (
                x.get("CURRENCY_CODE") or x.get("CURRENCY_ABBR") or x.get("CURRENCY")
            )
            if not currency and market == "A":
                currency = "CNY"
            if currency and rec["currency"] not in [None, currency]:
                raise ValueError("三表币种不一致")
            if currency:
                rec["currency"] = currency
            if x.get("START_DATE"):
                start = _day(x["START_DATE"])
                if rec["start"] and rec["start"] != start:
                    raise ValueError("利润和现金流起点不一致")
                rec["start"] = start
            if x.get("NOTICE_DATE"):
                rec["notice"] = max(rec["notice"] or "", _day(x["NOTICE_DATE"]))
            if market == "A":
                rec["statements"][i] = x
                values = (
                    {
                        "assets": x.get("TOTAL_ASSETS"),
                        "liabilities": x.get("TOTAL_LIABILITIES"),
                    },
                    {
                        "profit": x.get("NETPROFIT"),
                        "parent_profit": x.get("PARENT_NETPROFIT"),
                        "revenue": x.get("OPERATE_INCOME"),
                        "total_revenue": x.get("TOTAL_OPERATE_INCOME"),
                    },
                    {"cashflow": x.get("NETCASH_OPERATE")},
                )[i]
            else:
                label = x["ITEM_NAME"]
                amount = x["AMOUNT"]
                rec["statements"][i][x["STD_ITEM_CODE"] + " " + label] = amount
                key = (
                    {
                        "总资产": "assets",
                        "资产总计": "assets",
                        "总负债": "liabilities",
                        "负债合计": "liabilities",
                    },
                    {
                        "净利润": "profit",
                        "除税后溢利": "profit",
                        "营业收入": "revenue",
                        "营运收入": "revenue",
                        "经营收入总额": "revenue",
                        "收入总额": "revenue",
                        "股东应占溢利": "parent_profit",
                        "归属于母公司股东净利润": "parent_profit",
                    },
                    {
                        "经营活动产生的现金流量净额": "cashflow",
                        "经营业务现金净额": "cashflow",
                    },
                )[i].get(label)
                values = {key: amount} if key else {}
            for key, v in values.items():
                val = _number(v)
                if val is not None:
                    if rec[key] is not None and rec[key] != val:
                        raise ValueError(f"{end} {key} 数值冲突")
                    rec[key] = val
    if len(accounts) != 1 or not periods:
        raise ValueError("公司数据不一致或缺少可识别报告期")
    return sorted(periods.values(), key=lambda x: x["period_end"], reverse=True)


def statements(key, now, get=request):
    market, symbol = symbol_key(key).split(":")
    provider_code = symbol.replace(".", "_")
    with ThreadPoolExecutor(max_workers=3) as pool:
        tables = list(
            pool.map(
                lambda t: _table(market, provider_code, t, now, get), TABLES[market]
            )
        )
    if not any(tables):
        raise ValueError("近 850 天未查到三表，请核对股票代码或稍后重试")
    return normalize(market, symbol, tables, now)


def _cn_period(title):
    title = title.replace("年三季度", "年第三季度").replace("年一季度", "年第一季度")
    m = re.search(r"(20\d\d)年?(第一季度|第三季度|半年度|年度|度)报告", title)
    if m and not re.search(
        "摘要|意见|说明|取消|延期|提示|问询|预告|承诺|公告|决议|审核", title
    ):
        return (
            m[1]
            + {
                "第一季度": "-03-31",
                "第三季度": "-09-30",
                "半年度": "-06-30",
                "年度": "-12-31",
                "度": "-12-31",
            }[m[2]]
        )
    return None


def _cninfo(symbol, get):
    results = []
    for page in (1, 2, 3):
        data = get(CN, searchkey=symbol, pageNum=page, pageSize=100)
        items = data["announcements"] or []
        for item in items:
            if item["secCode"] != symbol:
                continue
            title = re.sub("<[^>]+>", "", html.unescape(item["announcementTitle"]))
            if not re.search(
                "年度报告|季度报告|半年度报告|业绩快报|业绩预告|财务报表", title
            ):
                continue
            path = item["adjunctUrl"]
            if not path or not path.startswith("finalpage/"):
                continue
            dt = _day(path.split("/")[1])
            end = _cn_period(title)
            results.append(
                {
                    "filed": dt,
                    "title": title,
                    "period": end,
                    "url": "https://static.cninfo.com.cn/" + path,
                }
            )
        if len(items) < 100 or sum(bool(x["period"]) for x in results) >= 4:
            break
    return results


def _em_announcements(symbol, get):
    data = get(
        "https://np-anotice-stock.eastmoney.com/api/security/ann",
        stock_list=symbol,
        page_index=1,
        page_size=100,
        ann_type="A",
        client_source="web",
        f_node=1,
    )
    items = []
    for row in data["data"]["list"]:
        if not any(c["stock_code"] == symbol for c in row["codes"]):
            continue
        end = _cn_period(row["title"])
        article = row["art_code"]
        if end and re.fullmatch("AN[0-9]+", article):
            items.append(
                {
                    "period": end,
                    "title": row["title"],
                    "filed": _day(row["notice_date"]),
                    "url": f"https://data.eastmoney.com/notices/detail/{symbol}/{article}.html",
                }
            )
    return items


def _cn_filings(symbol, get):
    items = []
    for feed in (_cninfo, _em_announcements):
        try:
            for doc in feed(symbol, get):
                if feed == _em_announcements and any(
                    x["period"] == doc["period"] and x["filed"] == doc["filed"]
                    for x in items
                ):
                    continue
                items.append(doc)
        except (requests.RequestException, LookupError, ValueError, TypeError):
            continue
    return items


def _hk_filings(symbol, now, get):
    found = get(
        HK + "/search/prefix.do",
        lang="ZH",
        type="A",
        name=symbol,
        market="SEHK",
        callback="callback",
    )
    sid = next((s["stockId"] for s in found["stockInfo"] if s["code"] == symbol), None)
    if not sid:
        raise ValueError("披露易未匹配到代码")
    data = get(
        HK + "/search/titleSearchServlet.do",
        sortDir="0",
        sortByOptions="DateTime",
        category="0",
        market="SEHK",
        stockId=sid,
        documentType="-1",
        fromDate=(now - timedelta(days=550)).strftime("%Y%m%d"),
        toDate=now.strftime("%Y%m%d"),
        title="",
        searchType="0",
        t1code="-2",
        t2Gcode="-2",
        t2code="-2",
        rowRange="500",
        lang="EN",
    )
    items = []
    for row in json.loads(data["result"]):
        title = html.unescape(row["TITLE"])
        if re.search(
            "poll results|sustainability|environmental|ESG report", title, re.IGNORECASE
        ):
            continue
        if not re.search(
            r"annual results|final results|interim results|quarterly results|annual report|interim.{1,15}report|quarterly report|financial statements|results for",
            title + " " + row["LONG_TEXT"],
            re.IGNORECASE,
        ):
            continue
        if not row["FILE_LINK"].startswith("/listedco/"):
            continue
        dt = datetime.strptime(row["DATE_TIME"][:10], "%d/%m/%Y").date().isoformat()
        match = re.search(
            r"ended\s+(\d{1,2}\s+[A-Za-z]+\s+20\d\d|[A-Za-z]+\s+\d{1,2},?\s+20\d\d)",
            title,
            re.IGNORECASE,
        )
        end = None
        if match:
            try:
                end = (
                    datetime.strptime(
                        match[1].replace(",", ""),
                        "%d %B %Y" if match[1][0].isdigit() else "%B %d %Y",
                    )
                    .date()
                    .isoformat()
                )
            except ValueError:
                pass
        items.append(
            {"filed": dt, "title": title, "period": end, "url": HK + row["FILE_LINK"]}
        )
    return items


def _us_filings(symbol, get):
    data = get(
        f"https://api.nasdaq.com/api/company/{symbol}/sec-filings",
        limit=200,
        sortColumn="filed",
        sortOrder="desc",
    )["data"]
    if not data or (data.get("symbol") or "").upper().replace("/", ".") != symbol:
        raise ValueError("Nasdaq 返回证券不匹配")
    items = []
    for row in data["rows"]:
        form = row["formType"]
        base = form.removesuffix("/A")
        if base not in FORMS:
            continue
        url = (row.get("view") or {}).get("htmlLink", "")
        if not url or not url.startswith("https://app.quotemedia.com/"):
            url = f"https://www.nasdaq.com/market-activity/stocks/{symbol}/sec-filings"
        end = None
        if base not in ("6-K", "8-K") and row.get("period") not in (
            None,
            "",
            "N/A",
            "--",
        ):
            try:
                end = _us_date(row["period"])
            except ValueError:
                pass
        items.append(
            {
                "filed": _us_date(row["filed"]),
                "title": form + " · " + row["companyName"],
                "period": end,
                "url": url,
            }
        )
    return items


def filings(key, now, get=request):
    market, symbol = symbol_key(key).split(":")
    if market == "A":
        items = _cn_filings(symbol, get)
    elif market == "HK":
        items = _hk_filings(symbol, now, get)
    else:
        items = _us_filings(symbol, get)
    items = [x for x in items if x["filed"] <= now.isoformat()]
    if not items:
        raise ValueError("公告源未返回可识别的公告")
    return sorted(items, key=lambda x: x["filed"], reverse=True)
