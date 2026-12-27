"""A-share annual filings. Extract dated consolidated statements, never today's revision history."""

from __future__ import annotations

import re
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from unicodedata import normalize

import requests

from financial_sources import FIELDS, request

ANNOUNCEMENTS = "https://np-anotice-stock.eastmoney.com/api/security/ann"
# PDFium calls must be serialized across Streamlit sessions.
PDF_LOCK = threading.Lock()
UNITS = {"元": 1, "千元": 1000, "万元": 10000, "百万元": 1000000}
UNIT = re.compile(r"单位(?:为:?|:|是|均以)?(?:人民币)?(百万元|千元|万元|元)")
FORM = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[、.])?(?:20\d{2}年度)?(合并(?:及(?:母|本)?公司)?|母公司|本公司|公司)(资产负债表|利润表|现金流量表|所有者权益变动表|股东权益变动表)(?:\(续\))?$"
)
NUMBER = re.compile(
    r"(?<![\d,.])(?:\(|-)?(?:\d{1,3}(?:,\d{3})+|\d{5,})(?:\.\d{1,2})?\)?(?![\d,.])"
)
LABELS = {
    "资产负债表": {
        "assets": r"资产(?:总计|合计|总额)",
        "liabilities": r"负债(?:合计|总计|总额)",
        "equity": r"(?:所有者权益(?:\(或股东权益\))?|股东权益|权益)(?:合计|总计)",
    },
    "利润表": {"profit": r"(?:[三四五六七]、)?净利润(?:\(净亏损以[^()]{0,18}填列\))?"},
    "现金流量表": {"cashflow": r"经营活动产生(?:/\(使用\))?的现金流量净额"},
}


def _compact(line):
    return re.sub(r"\s+", "", normalize("NFKC", line)).replace("−", "-")


def _amount(line, label, columns):
    # The first amount must follow the caption or a short note number. Reject
    # blanks and dashes in the current column instead of shifting the prior year left.
    line = normalize("NFKC", line).replace("−", "-").replace("–", "-")
    numbers = list(NUMBER.finditer(line))
    if len(numbers) != columns:
        return None
    prefix = _compact(line[: numbers[0].start()])
    if not re.fullmatch(
        label + r"(?:[一二三四五六七八九十]{0,3}\(?\d{1,3}\)?(?:\([a-z]\))?)?", prefix
    ):
        return None
    value = numbers[0].group().replace(",", "")
    if value.startswith("(") != value.endswith(")"):
        return None
    return Decimal(value.replace("(", "-").replace(")", ""))


def extract_statement(pages, symbol, year):
    """Read only the current column in each consolidated section of a full report."""
    front = _compact("".join(pages[:12]))
    # Some annual reports place the stock-code line after a long glossary.
    code_ok = re.search(rf"(?<!\d){symbol}(?!\d)", front) or re.search(
        rf"(?:股票|证券)代码:?{symbol}(?!\d)", _compact("".join(pages[:30]))
    )
    if not code_ok or not re.search(rf"{year}年(?:年)?度报告", front):
        raise ValueError("封面报告年度或证券代码不匹配")
    lines = [
        (n, x.strip())
        for n, page in enumerate(pages, 1)
        for x in re.split(
            r"[\r\n]+|\s+(?=五、净利润[（(]|（一）按经营持续性分类|经营活动产生的现金流量净额\s|二、投资活动产生的现金流量)",
            page,
        )
        if x.strip()
    ]
    forms = [
        (i, m)
        for i, (_, line) in enumerate(lines)
        if (m := FORM.fullmatch(_compact(line)))
    ]
    found = {}
    refs = {}
    # Some companies state the default unit only in the accounting policy note.
    declared = set(
        re.findall(
            r"均以人民币(百万元|千元|万元|元)为单位表示", _compact("".join(pages))
        )
    )
    shared = next(iter(declared)) if len(declared) == 1 else None
    for j, (begin, m) in enumerate(forms):
        section = m[2]
        if section in ("所有者权益变动表", "股东权益变动表") and "cashflow" in found:
            break
        if not m[1].startswith("合并") or section not in LABELS:
            continue
        stop = forms[j + 1][0] if j + 1 < len(forms) else len(lines)
        head = _compact("".join(x for _, x in lines[begin : min(stop, begin + 14)]))
        nearby = _compact("".join(x for _, x in lines[max(0, begin - 12) : begin]))
        common = re.search(
            r"财务附注中报表的单位(?:为)?[:：]?(?:人民币)?(百万元|千元|万元|元)", nearby
        )
        if common:
            shared = common[1]
        unit = UNIT.search(head) or re.search(
            r"\d{4}年(?:度|12月31日)人民币(百万元|千元|万元|元)", head
        )
        unit_name = unit[1] if unit else shared
        if not unit_name or re.search(r"美元|港币|欧元|港元", head):
            continue
        years = re.findall(r"(20\d{2})年", head)
        # The annual balance sheet may explicitly name the current and opening
        # columns instead of repeating the year. Never infer a reversed order.
        current_first = section == "资产负债表" and "项目期末余额期初余额" in head
        if (
            (not years and not current_first)
            or (years and years[0] != str(year))
            or re.search(
                "期初余额.*期末余额|上期金额.*本期金额|上年同期.*本年同期", head
            )
            or (str(year - 1) + "年" + str(year) + "年") in head[:90]
            and "及" not in m[1]
        ):
            continue
        if "及" in m[1] and not re.search(
            r"合并合并(?:母|本)?公司|合并(?:母|本)?公司合并", head
        ):
            continue
        for i in range(begin + 1, stop):
            page, line = lines[i]
            if page > lines[begin][0] + 4:
                break
            for key, label in LABELS[section].items():
                if key in found and section == "利润表":
                    continue
                if not re.match(
                    {
                        "assets": "资",
                        "liabilities": "负",
                        "equity": "[所股权]",
                        "profit": "[三四五六七净]",
                        "cashflow": "经",
                    }[key],
                    line,
                ):
                    continue
                text = line
                # A caption may end after a page break, below a repeated heading.
                if (
                    key == "profit"
                    and re.search(r"净利润.*号填\s+[-(]?\d", line)
                    and any(
                        n == page + 1 and _compact(s) == "列)"
                        for n, s in lines[i + 1 : min(i + 5, stop)]
                    )
                ):
                    text = re.sub(r"号填(?=\s+[-(]?\d)", "号填列）", line, count=1)
                for k in range(i + 1, min(i + 3, stop)):
                    if re.search(r"\d", text):
                        break
                    text += " " + lines[k][1]
                amount = _amount(text, label, 4 if "及" in m[1] else 2)
                if amount is None:
                    continue
                amount *= UNITS[unit_name]
                if key in found and amount != found[key]:
                    raise ValueError(f"合并报表 {key} 有冲突")
                found[key] = amount
                refs[key] = page
        if len(found) == 5:
            break
    if len(found) != 5:
        missing = [
            name
            for k, name in zip(
                (*FIELDS, "equity"), ("资产", "负债", "净利润", "经营现金流", "权益")
            )
            if k not in found
        ]
        raise ValueError("未确认合并表本期数或单位（" + "、".join(missing) + "）")
    if (
        found["assets"] <= 0
        or found["liabilities"] < 0
        or abs(found["assets"] - found["liabilities"] - found["equity"])
        > Decimal("0.02")
    ):
        raise ValueError("资产与负债加权益不符")
    return {
        **{k: float(found[k]) for k in FIELDS},
        "pdf_pages": ",".join(str(refs[k]) for k in FIELDS),
    }


def _read_page(tp):
    """Separate visually lower standalone headings stored first in the PDF text stream."""
    text = tp.get_text_bounded()
    heading = "母公司现金流量表"
    line = "经营活动产生的现金流量净额"
    if not (0 <= text.find(heading) < text.find(line)):
        return text
    search = tp.search(heading)
    try:
        match = search.get_next()
        if not match or search.get_next():
            return text
        top = tp.get_charbox(match[0])[3] + 2
    finally:
        search.close()
    above, below = tp.get_text_bounded(bottom=top), tp.get_text_bounded(top=top)
    if heading in below and heading not in above and line in above:
        return above + "\n" + below
    return text


def _pdf_facts(blob, symbol, year):
    import pypdfium2 as pdf

    pages = []
    with PDF_LOCK:
        try:
            with pdf.PdfDocument(blob) as doc:
                for i in range(len(doc)):
                    pg = doc[i]
                    try:
                        tp = pg.get_textpage()
                        try:
                            pages.append(_read_page(tp))
                        finally:
                            tp.close()
                    finally:
                        pg.close()
                    if (
                        i > 10
                        and "经营活动产生的现金流量净额" in _compact(pages[-1])
                        and any(
                            "合并现金流量表" in _compact(page) for page in pages[-4:]
                        )
                    ):
                        try:
                            return extract_statement(pages, symbol, year)
                        except ValueError:
                            pass
        except pdf.PdfiumError as exc:
            raise ValueError("原文无法读取") from exc
    return extract_statement(pages, symbol, year)


def _fetch_pdf(url):
    with requests.get(url, timeout=(5, 25), stream=True) as r:
        r.raise_for_status()
        data = bytearray()
        for part in r.iter_content(chunk_size=1024 * 128):
            data.extend(part)
            if len(data) > 64 * 1024 * 1024:
                raise ValueError("原文超过 64 MB")
    if not data.startswith(b"%PDF-"):
        raise ValueError("未取得 PDF 原文")
    return bytes(data)


def _documents(symbol, start, end, get):
    earliest = start - timedelta(days=550)
    docs = {}
    for page in range(1, 11):
        block = get(
            ANNOUNCEMENTS,
            stock_list=symbol,
            page_index=page,
            page_size=100,
            ann_type="A",
            client_source="web",
            f_node=1,
        )["data"]
        items = block["list"]
        for row in items:
            if not any(c["stock_code"] == symbol for c in row["codes"]):
                continue
            title = _compact(row["title"])
            m = re.search(r"(20\d\d)年(?:年)?度报告", title)
            if not m or re.search("摘要|英文|英语|境外|H股|取消|说明会", title):
                continue
            full = any(c["column_name"] == "年度报告全文" for c in row["columns"])
            if not full and not re.search("更正|修订|补充公告", title):
                continue
            period = date(int(m[1]), 12, 31)
            filed = date.fromisoformat(row["notice_date"][:10])
            if not earliest <= period <= filed <= end:
                continue
            article = row["art_code"]
            if not re.fullmatch(r"AN[0-9]+", article):
                raise ValueError("公告编号异常")
            key = (period, filed)
            doc = {
                "symbol": symbol,
                "period_end": str(period),
                "filed_at": str(filed),
                "source_url": f"https://pdf.dfcfw.com/pdf/H2_{article}_1.pdf",
                "title": row["title"],
                "full": full,
            }
            previous = docs.get(key)
            if previous and previous["full"] and not full:
                continue
            if (
                previous
                and previous["full"]
                and full
                and previous["source_url"] != doc["source_url"]
            ):
                raise ValueError(f"{filed} 同一天存在多份年报全文")
            docs[key] = doc
        if not items and page > 1:
            raise ValueError("公告列表缺页")
        if (
            not items
            or page * 100 >= int(block["total_hits"])
            or min(x["notice_date"][:10] for x in items) < str(earliest)
        ):
            break
    else:
        raise ValueError("公告列表分页不完整")
    return [docs[d] for d in sorted(docs)]


def _visible_documents(docs, signals):
    """Choose by disclosure dates before parsing, even when the latest version fails."""
    if signals is None:
        return docs
    used = set()
    for day in signals:
        candidates = [
            (d["period_end"], d["filed_at"], i)
            for i, d in enumerate(docs)
            if d["filed_at"] < day.isoformat()
            and (day - date.fromisoformat(d["period_end"])).days <= 550
        ]
        if candidates:
            used.add(max(candidates)[2])
    return [d for i, d in enumerate(docs) if i in used]


def annual_reports(symbol, start, end, *, get=request, fetch=_fetch_pdf, signals=None):
    """Keep a blank row on failure. It supersedes an older filing from that date on."""
    rows = []
    for doc in _visible_documents(_documents(symbol, start, end, get), signals):
        full = doc.pop("full")
        try:
            if not full:
                raise ValueError("更正公告未附可确认的完整报表")
            facts = _pdf_facts(
                fetch(doc["source_url"]), symbol, int(doc["period_end"][:4])
            )
            rows.append({**doc, **facts, "audit": "通过"})
        except (ValueError, requests.RequestException) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "原文请求失败"
            rows.append(
                {**doc, **dict.fromkeys(FIELDS), "pdf_pages": "", "audit": reason}
            )
    return rows


def retry_downloads(rows, *, fetch=_fetch_pdf, pause=time.sleep):
    """Retry only broken transports, never substitute another filing or another vintage."""
    failed = [d for d in rows if d["audit"] in {"原文请求失败", "未取得 PDF 原文"}]
    for delay in (1.0, 3.0):
        if not failed:
            break
        pause(delay)
        for row in failed.copy():
            try:
                facts = _pdf_facts(
                    fetch(row["source_url"]), row["symbol"], int(row["period_end"][:4])
                )
            except requests.RequestException:
                continue
            except ValueError as exc:
                if str(exc) == "未取得 PDF 原文":
                    continue
                row["audit"] = str(exc)
            else:
                row.update(facts, audit="通过")
            failed.remove(row)
    if failed:
        names = "、".join(d["symbol"] + "/" + d["period_end"][:4] for d in failed)
        raise ValueError(
            f"{names} 年报原文重试两次后仍不可用。已停止计算，请稍后重试。"
        )
