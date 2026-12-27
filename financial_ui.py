"""The current financial snapshot is independent of the historical selection sample."""

from __future__ import annotations

import json
import re

import pandas as pd
import streamlit as st

from financial_data import KIND, LABELS, get_many

STATUS = {
    "matched": "公告期已匹配",
    "unverified": "公告期未核对",
    "stale": "报告期过旧",
    "pending": "公告日期待确认",
    "lagging": "有更新公告",
    "unavailable": "未取到报表",
    "invalid": "代码有误",
}


def _summary(r):
    return {
        "报告期": r["period_end"],
        "累计期间": KIND[r["kind"]],
        "币种": r["currency"],
        **{label: r[k] for k, label in LABELS.items()},
        **({"营业总收入": r.get("total_revenue")} if r["market"] == "A" else {}),
    }


def _quality(results):
    from quant_core import quality_factors

    st.subheader("当前财务质量")
    grouped = {}
    for item in results:
        if item["status"] == "matched" and item["ttm"]:
            r = item["latest"]
            grouped.setdefault(r["market"], []).append(
                {"代码": item["key"], "公司": r["name"], **item["ttm"]}
            )
    st.caption(
        "仅比较同一市场、公告期已匹配且财务数据完整的公司。利润与经营现金流用近十二个月累计值，资产和负债取期末余额。"
    )
    if not any(len(rows) > 1 for rows in grouped.values()):
        st.info("同一市场至少需要两家可比公司。下方仍可查看逐家报表。")
        return
    for market, rows in grouped.items():
        if len(rows) < 2:
            continue
        x, _ = quality_factors(pd.DataFrame(rows))
        x["门槛"] = x.qualified.map({True: "通过", False: "利润或经营现金流非正"})
        x = x.sort_values(["qualified", "quality"], ascending=False)
        st.write({"A": "A 股", "HK": "港股", "US": "美股"}[market])
        frame = x[
            [
                "代码",
                "公司",
                "period_end",
                "basis",
                "roa",
                "cash_roa",
                "debt",
                "quality",
                "门槛",
            ]
        ].rename(
            columns={
                "period_end": "报告期",
                "basis": "口径",
                "roa": "利润/资产",
                "cash_roa": "经营现金/资产",
                "debt": "负债率",
                "quality": "质量分",
            }
        )
        st.dataframe(
            frame.style.format(
                {
                    c: "{:.2%}"
                    for c in ["利润/资产", "经营现金/资产", "负债率", "质量分"]
                }
            ),
            hide_index=True,
        )
    st.caption(
        "质量分是本组内利润/资产、经营现金/资产、低负债率三个百分位的平均值。未做行业调整，银行等金融企业建议单独比较。这里只看当前质量，不计算策略收益。"
    )


def _detail(item):
    r = item["latest"]
    for message in item["warnings"]:
        st.warning(message)
    if r:
        st.subheader(f"{r['name']} · {item['key']}")
        st.caption(
            f"东方财富三表　｜　{item['checked_at']} 查询　｜　{STATUS[item['status']]}　｜　披露日 {item['disclosed_on'] or '待核对'}"
        )
        st.write(
            f"截至 {r['period_end']}，本财年{KIND[r['kind']]}，金额单位为 {r['currency'] or '未提供'}。"
        )
        cols = st.columns(3)
        for col, key in zip(cols, ["revenue", "parent_profit", "cashflow"]):
            value = r[key]
            col.metric(LABELS[key], "—" if value is None else f"{value / 1e8:,.2f} 亿")
        if item["ttm"]:
            t = item["ttm"]
            st.caption(
                f"近十二个月（{t['basis']}）　净利润 {t['profit'] / 1e8:,.2f} 亿　·　经营现金流净额 {t['cashflow'] / 1e8:,.2f} 亿"
            )
        history = pd.DataFrame([_summary(row) for row in item["reports"]])
        st.dataframe(history, hide_index=True)
        st.caption(
            "利润与现金流按财年累计，资产和负债为期末余额。A 股另列营业总收入，可能包含利息等收入。空白表示本期未取到该项。"
        )
        st.download_button(
            "下载历期摘要 CSV",
            history.to_csv(index=False).encode("utf-8-sig"),
            r["symbol"] + "_reports.csv",
            "text/csv",
        )
        with st.expander("三张报表原始字段"):
            reports = item["reports"]
            idx = st.selectbox(
                "选择报告期",
                range(len(reports)),
                format_func=lambda i: (
                    reports[i]["period_end"] + " " + KIND[reports[i]["kind"]]
                ),
                key="period_" + item["key"],
            )
            for tab, raw in zip(
                st.tabs(["资产负债表", "利润表", "现金流量表"]),
                reports[idx]["statements"],
            ):
                if raw:
                    tab.dataframe(
                        pd.DataFrame(
                            [
                                {"字段": k, "源端值": "—" if v is None else str(v)}
                                for k, v in raw.items()
                            ]
                        ),
                        hide_index=True,
                    )
                else:
                    tab.info("数据源未提供本期这张表。")
    if item["filings"]:
        st.subheader("公告与原文")
        st.caption(
            item["filing_source"]
            + "　·　按披露日期倒序。公告期匹配只核对报告期，不代表逐项核对金额。"
        )
        docs = pd.DataFrame(item["filings"]).rename(
            columns={
                "filed": "披露日",
                "title": "文件",
                "period": "识别到的报告期",
                "url": "链接",
            }
        )
        st.dataframe(
            docs,
            hide_index=True,
            column_config={
                "链接": st.column_config.LinkColumn("链接", display_text="打开原文")
            },
        )


def render_financials(selection=False):
    if not selection:
        st.title("财报直查")
    st.write(
        "输入 A 股、港股或美股代码。每次点击都重新联网查询，可以混合输入，用空格或逗号分隔。"
    )
    st.caption(
        "示例　600519　00700　AAPL　｜　六位数字按 A 股识别，港股可写 0700.HK。查询结果只在当前会话展示，不写入历史回测。"
    )
    with st.form("finance_query"):
        raw = st.text_input("股票代码", placeholder="600519 002594 0700.HK AAPL")
        run = st.form_submit_button("联网查财报", type="primary")
    if run:
        st.session_state.pop("finance_snapshot", None)
        codes = [s for s in re.split(r"[\s,，、;；]+", raw.strip()) if s]
        if not codes:
            st.info("请输入股票代码。")
            return
        with st.spinner("正在按代码查询三张报表与披露公告…"):
            st.session_state.finance_snapshot = get_many(codes)
    results = st.session_state.get("finance_snapshot")
    if not results:
        return
    st.caption(
        "上次提交的查询　" + "　".join(x["key"] for x in results) + "。点击查询可刷新。"
    )
    if len(results) > 1:
        overview = pd.DataFrame(
            [
                {
                    "代码": x["key"],
                    "公司": (x["latest"] or {}).get("name"),
                    "状态": STATUS[x["status"]],
                    "披露日": x.get("disclosed_on"),
                    **(_summary(x["latest"]) if x["latest"] else {}),
                }
                for x in results
            ]
        )
        st.dataframe(overview, hide_index=True)
    if selection:
        _quality(results)
    st.download_button(
        "保存本次完整结果 JSON",
        json.dumps(results, ensure_ascii=False, allow_nan=False).encode("utf8"),
        "financials.json",
        "application/json",
    )
    idx = 0
    if len(results) > 1:
        idx = st.selectbox(
            "查看公司", range(len(results)), format_func=lambda i: results[i]["key"]
        )
    _detail(results[idx])
