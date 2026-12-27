"""Portfolio research, isolated from watchlists and notifications."""

from datetime import date
from io import BytesIO
from pathlib import Path

import pandas as pd
import streamlit as st

SAMPLE = Path(__file__).resolve().parent / ".data/selection"
LABELS = {
    "symbol": "代码",
    "sector": "行业",
    "signal": "信号日",
    "execution": "成交日",
    "period_end": "报告期",
    "filed_at": "披露日",
    "momentum": "动量分值",
    "momentum_rank": "动量排名",
    "quality": "质量分",
    "combined": "综合分",
    "quality_status": "质量筛选",
    "roa": "利润/资产",
    "cash_roa": "经营现金/资产",
    "debt": "负债/资产",
    "date": "日期",
    "portfolio": "组合",
    "price": "复权开盘",
    "amount": "成交额（正买负卖）",
    "fee": "费用",
    "target": "目标权重",
}


def _download(frame, name, index=False):
    csv = frame.to_csv(index=index).encode("utf-8-sig")
    st.download_button("导出" + name, csv, name + ".csv", "text/csv")


def _format(frame):
    formats = {c: "{:.2%}" for c in frame if c != "成交笔数"}
    return frame.style.format(formats, na_rep="—")


def _results(r, benchmark):
    import plotly.express as px

    from quant_core import PASSIVE_NAME, SELECTION_NAMES

    nav = r.nav.rename(columns={"基准": benchmark})
    st.caption(
        f"{nav.index[0]:%Y-%m-%d} 至 {nav.index[-1]:%Y-%m-%d}　·　"
        f"{r.rankings.signal.nunique()} 次月度决策　·　实际模拟起点为首个可调仓月末"
    )
    st.dataframe(_format(r.metrics.rename(index={"基准": benchmark})), width="stretch")
    st.caption(
        "累计超额为相对基准的收益率差。同池等权按月恢复等权。有财报的动量只要求指标齐全，未按质量打分。"
    )
    if PASSIVE_NAME in r.nav:
        st.caption(
            "同池买入持有按首月符合动量历史要求的股票等额建仓。基准按首个信号日收盘价起算，不计费。"
        )
    if not r.gaps.empty:
        st.warning("持仓个别交易日没有收盘价，沿用上一日收盘估值，不用于成交。")
        with st.expander("检查缺失行情"):
            st.dataframe(r.gaps.rename(columns=LABELS), hide_index=True)
    curve, ranking, orders, annual = st.tabs(
        ["净值与回撤", "选股依据", "模拟成交", "年度表现"]
    )
    with curve:
        mode = st.radio("图表", ["累计收益", "回撤"], horizontal=True)
        y = nav - 1 if mode == "累计收益" else nav / nav.cummax() - 1
        fig = px.line(
            y,
            color_discrete_sequence=[
                "#087862",
                "#2563bd",
                "#a87527",
                "#9462a3",
                "#586679",
                "#533b91",
            ],
        )
        fig.update_layout(
            height=430,
            hovermode="x unified",
            margin={"l": 10, "r": 15, "t": 10, "b": 10},
            legend={"orientation": "h", "title": None},
            xaxis_title=None,
            yaxis_title=None,
            yaxis_tickformat=".0%",
        )
        st.plotly_chart(fig, width="stretch")
        _download(nav, "每日净值", True)
    with ranking:
        dates = sorted(r.rankings.signal.unique(), reverse=True)
        day = st.selectbox(
            "历史信号日",
            dates,
            format_func=lambda d: pd.Timestamp(d).strftime("%Y-%m-%d"),
        )
        x = r.rankings[r.rankings.signal == day].copy()
        st.caption(
            f"动量候选 {len(x)} 只　·　年报完整 {x.quality.count()} 只　·　"
            f"通过质量门槛 {x.qualified.sum()} 只　·　下次模拟成交 {x.execution.iloc[0]:%Y-%m-%d}"
        )
        of = st.radio("按组合查看", SELECTION_NAMES[:3], horizontal=True)
        st.write(
            "目标持仓　"
            + "、".join(x.loc[x[of] > 0, "symbol"])
            + f"　｜　现金 {max(0, 1 - x[of].sum()):.1%}"
        )
        x = x.sort_values(
            [of, "combined" if of == SELECTION_NAMES[1] else "momentum"],
            ascending=False,
        )
        cols = [
            "symbol",
            of,
            "sector",
            "momentum_rank",
            "momentum",
            "quality",
            "combined",
            "quality_status",
            "period_end",
            "filed_at",
            "roa",
            "cash_roa",
            "debt",
        ]
        st.dataframe(x[cols].rename(columns=LABELS), hide_index=True, width="stretch")
        _download(r.rankings, "全部选股评分")
    with orders:
        st.caption(
            "期初净值为 1。成交额与费用均按净值单位列示。收盘后产生目标，下一交易日开盘模拟。"
        )
        book = st.radio("查看成交", list(r.nav.columns.drop("基准")), horizontal=True)
        st.dataframe(
            r.trades[r.trades.portfolio == book].iloc[::-1].rename(columns=LABELS),
            hide_index=True,
            width="stretch",
        )
        _download(r.trades, "全部模拟成交")
    with annual:
        st.caption("首尾年份可能不足一年。")
        st.dataframe(
            _format(r.annual.rename(columns={"基准": benchmark})),
            width="stretch",
        )
        _download(r.annual, "分年收益", True)


def _event_log(r):
    if not r.events.empty:
        with st.expander("停牌、延后成交与现金清偿"):
            st.dataframe(
                r.events.rename(
                    columns={
                        **LABELS,
                        "action": "处理",
                        "qty": "份额变化",
                        "cash": "到账金额",
                        "source": "依据",
                    }
                ),
                hide_index=True,
                width="stretch",
            )


def _pool_review(report):
    audit = report.audit
    monthly = audit["monthly"]
    st.subheader("每个月能选哪些股票？")
    st.caption(
        f"共 {len(monthly)} 个月末，{len(report.config['codes'])} 家公司曾经入池。财报覆盖率的分母是满足动量条件的候选股。"
    )
    st.dataframe(
        monthly.rename(
            columns={
                **LABELS,
                "members": "成分数",
                "candidates": "可选",
                "scored": "可评分",
                "passed": "过质量门槛",
                "coverage": "财报覆盖率",
                "missing_quotes": "无行情",
                "added": "较上月调入",
                "removed": "较上月调出",
            }
        ).style.format({"财报覆盖率": "{:.1%}"}),
        hide_index=True,
        width="stretch",
    )
    with st.expander("逐股核对入池、行业与未选原因"):
        day = st.selectbox(
            "查看成分月份",
            list(monthly.signal)[::-1],
            format_func=lambda day: day.strftime("%Y-%m-%d"),
        )
        x = audit["members"]
        st.dataframe(
            x[x.signal == day]
            .sort_values(["candidate", "scored", "passed", "symbol"])
            .rename(
                columns={
                    **LABELS,
                    "sector_since": "行业变更日",
                    "close": "收盘价",
                    "candidate": "可选",
                    "scored": "可评分",
                    "passed": "过质量门槛",
                    "reason": "检查结果",
                }
            ),
            hide_index=True,
            width="stretch",
        )
        st.caption("未通过财务门槛仍可参加纯动量排序。入选与权重见下方「选股依据」。")
    with st.expander("调出原因与实际清仓"):
        st.caption(
            "调出名单只影响后续月末决策。首月买入持有不随调样卖出。此表只列全部卖出的交易。"
        )
        st.dataframe(
            audit["exits"].rename(columns={**LABELS, "reason": "原因"}),
            hide_index=True,
            width="stretch",
        )
    _event_log(report.result)


def _online_replay(historical=False):
    from datetime import datetime, timedelta

    from financial_data import CN_TIME

    yesterday = datetime.now(CN_TIME).date() - timedelta(days=1)
    if historical:
        import chinext50 as calendar

        first, last = calendar.FIRST, min(calendar.LAST, yesterday)
        st.subheader("创业板50 · 历史成分回测")
        st.write("按每个月末已生效的成分和当时的行业选股，价格与年报按需联网读取。")
        st.caption(
            f"名单核对期为 {first} 至 {last}。全区间需下载百余份 PDF，可能耗时数分钟、消耗数百 MB 流量。可先缩短区间。"
        )
        with st.expander("查看调样时间与来源"):
            st.write(
                "以已披露的 159949 年报指数投资部分为起点，按深交所调样公告向前更新，2026 年 11 月末与国证名单核对。行业按巨潮历史变更日的下一天起使用。"
            )
            st.dataframe(
                calendar.revisions(last).rename(
                    columns={
                        "announced": "公告日",
                        "effective": "采用起日",
                        "reason": "事项",
                        "added": "调入",
                        "removed": "调出",
                        "source_url": "依据",
                    }
                ),
                column_config={
                    "依据": st.column_config.LinkColumn("依据", display_text="原文")
                },
                hide_index=True,
                width="stretch",
            )
            st.caption(
                "最后一个未完成的调仓月不生成交易。已知停牌沿用上一有效收盘估值，涉及停牌股的整组调仓顺延。未核实缺价则停止。未自动抓取退市清偿。"
            )
        st.caption(
            "同池买入持有从首月可选股票等额建仓。510300 为宽基参照，和创业板50指数的收益口径不同。"
        )
    else:
        first, last = date(2005, 1, 1), yesterday
        st.subheader("沪深 A 股 · 按代码回测")
        st.write(
            "输入股票池，程序按需读取原始年报和后复权日线。默认示例是茅台、美的、比亚迪、宁德时代。"
        )
        st.caption(
            "固定股票池，不限制行业。示例仅用于检查计算过程，不能代表历史全市场。基准为 510300，下载年报可能需要几十秒。"
        )
    with st.expander("规则与计算范围"):
        st.write(
            "每个完整月末，用跳过最近一个月的 12 个月涨幅除以同期年化波动率。"
            "质量组合要求合并净利润和经营现金流均为正，再按动量与质量的百分位加权。"
            "质量分考虑利润/资产、经营现金流/资产及低负债率。只读取信号日前已披露且期末距信号不超过 550 天的年报。"
        )
        st.caption(
            "下一交易日开盘模拟成交。目标等额，缺额留现金，按成交额双向分别计费。"
            "1 bp 等于 0.01%。未模拟涨跌停、滑点、税差和实际成交限制。"
        )
    session_key = "historical_replay" if historical else "a_replay"
    with st.form("online_" + session_key):
        codes = (
            ""
            if historical
            else st.text_input(
                "股票池",
                "600519 000333 002594 300750",
                help="至少两只沪深 A 股，空格或逗号分隔。保留六位数字。",
            )
        )
        a, b = st.columns(2)
        start = a.date_input(
            "起始日期",
            first if historical else date(2022, 1, 1),
            min_value=first,
            max_value=last,
        )
        end = b.date_input("截止日期", last, min_value=first, max_value=last)
        a, b, c = st.columns(3)
        count = a.number_input("目标持股数", 1, 50 if historical else 100, 2)
        weight = b.number_input("质量权重 %", 0, 100, 40)
        fee = c.number_input("单边成本 bp", 0, 100, 10)
        sector = (
            st.number_input("每行业最多（0 表示不限制）", 0, 50, 0) if historical else 0
        )
        run = st.form_submit_button(
            "联网运行历史成分回测" if historical else "联网运行组合回测", type="primary"
        )
    key = (codes, start, end, count, weight, fee, sector)
    if run:
        st.session_state.pop(session_key, None)
        progress = st.progress(0, text="检查股票池")
        try:
            from a_share_replay import run_replay

            result = run_replay(
                *key[:6],
                historical=historical,
                sector_max=sector or count,
                progress=lambda i, n, msg: progress.progress(i / n, text=msg),
            )
        except AssertionError:
            st.error("逐笔复算与净值不一致，已停止展示收益。请核对成交与事件数据。")
            return
        except (OSError, ValueError, TypeError, KeyError, ImportError) as exc:
            st.error(f"回测未完成。{exc}")
            return
        finally:
            progress.empty()
        st.session_state[session_key] = (key, result)
    old, report = st.session_state.get(session_key, (None, None))
    if old != key:
        return
    from quant_core import PASSIVE_NAME, SELECTION_NAMES

    r = report.result
    filings = report.reports
    ok = filings.audit.eq("通过")
    st.subheader("这次选股有帮助吗？")
    returns = r.metrics["累计收益"]
    for col, name in zip(
        st.columns(3), [SELECTION_NAMES[0], SELECTION_NAMES[1], PASSIVE_NAME]
    ):
        diff = returns[name] - returns[PASSIVE_NAME]
        col.metric(
            name,
            f"{returns[name]:.2%}",
            None if name == PASSIVE_NAME else f"{diff * 100:+.2f} 个百分点",
        )
    st.caption(
        "箭头表示与同池买入持有的累计收益差。买入持有只在首个执行日等额买入一次，收取同样的建仓费用。月度等权则每月调仓。"
    )
    st.caption(
        f"年报核对通过 {ok.sum()}/{len(filings)}　·　可评分 {r.rankings.quality.count()}/{len(r.rankings)} 条股票月度记录　·　查询于 {report.config['queried_at']}"
    )
    if (~ok).any() or r.rankings.quality.isna().any():
        st.warning(
            "部分时点无可用年报。缺失值未补零，请核对下方明细，并比较「有财报的动量」与「横截面动量」。"
        )
    skipped = sorted(set(report.config["codes"]) - set(r.rankings.symbol))
    if skipped:
        st.warning("这些代码在区间内从未满足动量历史要求：" + "、".join(skipped))
    if historical:
        _pool_review(report)
    with st.expander("核对年报原文、日期与行情来源", expanded=bool((~ok).any())):
        st.write(
            "按公告日使用当时发布的版本。仅纳入信号日前已披露的年报。页码按资产、负债、净利润、经营现金流排列，按 PDF 的实际页序计数，金额单位为元。"
        )
        audit = filings[
            [
                "symbol",
                "period_end",
                "filed_at",
                "audit",
                "source_url",
                "pdf_pages",
                "assets",
                "liabilities",
                "profit",
                "cashflow",
            ]
        ].rename(
            columns={
                **LABELS,
                "audit": "核对结果",
                "source_url": "年报",
                "pdf_pages": "PDF 页码",
                "assets": "总资产",
                "liabilities": "总负债",
                "profit": "净利润",
                "cashflow": "经营现金流",
            }
        )
        st.dataframe(
            audit,
            hide_index=True,
            column_config={
                "年报": st.column_config.LinkColumn("年报", display_text="查看原文")
            },
        )
        quotes = (
            report.prices.dropna(subset=["close"])
            .groupby("symbol", sort=False)
            .agg(
                来源=("price_source", "first"),
                起始=("date", "min"),
                截止=("date", "max"),
                日线数=("date", "size"),
            )
        )
        st.dataframe(quotes.rename_axis("代码"))
        st.caption(
            "按表头、单位和资产负债勾稽关系筛查，无法保证识别全部更正或复杂版式。原文链接可能失效，重要数据请复核。"
        )
    st.download_button(
        "导出复算包（行情、年报数据、参数与结果）",
        report.bundle(),
        "chinext50_replay.zip" if historical else "a_share_replay.zip",
        "application/zip",
    )
    _results(r, report.config["benchmark"])


def render_selection():
    st.title("组合选股")
    mode = st.radio(
        "数据",
        [
            "按代码查当前财报",
            "A 股联网回测",
            "历史成分回测",
            "美股历史样本",
            "导入 CSV",
        ],
        horizontal=True,
    )
    if mode in ("A 股联网回测", "历史成分回测"):
        _online_replay(mode == "历史成分回测")
        return
    if mode == "按代码查当前财报":
        from financial_ui import render_financials

        render_financials(selection=True)
        return
    st.write("对比横截面动量与动量＋质量，检查财务筛选是否提高了收益。")
    sample = mode == "美股历史样本"
    if sample:
        st.warning(
            "固定研究样本 · 68 只美股，主要为代码 A 至 C 开头的非金融公司。"
            "含幸存者和行业偏差，财报与日线截至 2026-08-14。仅作历史验证。"
        )
        paths = (SAMPLE / "prices.csv", SAMPLE / "reports.csv")
        if not all(x.exists() for x in paths):
            st.info(
                "本包不含固定美股样本。在项目目录运行 python build_selection_sample.py 可另行生成。A 股联网回测无需准备样本。"
            )
            return
    else:
        st.info(
            "请提供同一市场的两张 UTF-8 CSV，价格含基准。代码保持一致，日期用 YYYY-MM-DD。"
        )
        st.code(
            "date,symbol,open,close,sector,eligible\nsymbol,period_end,filed_at,assets,profit,cashflow,liabilities"
        )
        st.caption(
            "eligible 可选。1 表示当日入池，0 只供估值和退出。财务数据用年报和真实披露日，金额单位一致。"
        )
        st.caption(
            "可导入含停牌与终止事件的复算包数据。suspend 逐日冻结估值及相关调仓，settle 按实际到账清偿，持仓遇未知价格的 delist 会停止。字段见 SELECTION.md。"
        )
        files = [st.file_uploader(k, type=["csv"]) for k in ["复权日线", "历年年报"]]
        if any(x is None for x in files):
            return
    with st.expander("选股、成交与异常处理规则"):
        st.write(
            "跳过最近一个月，用之前 12 个月的复权收益除以同期年化波动率。"
            "质量组合要求净利润和经营现金流为正，按利润/总资产、经营现金流/资产、"
            "低负债率三项百分位的均值计算质量分，再与动量百分位加权。仅采用信号日前披露、"
            "距期末不超过 550 天的最近年报。行业和个股限额按调仓目标约束，缺额保留现金。"
        )
        st.caption(
            "每月末收盘选股，下一交易日开盘调仓，最后一个未确认结束的月份不触发交易。"
            "无杠杆，现金零息，单边按成交额收费。基准不扣费。未模拟滑点、涨跌停、税差与汇率。"
        )
    with st.form("selection_run"):
        a, b, c = st.columns(3)
        start = a.date_input("起始日期", date(2016, 7, 1), min_value=date(1990, 1, 1))
        end = b.date_input(
            "截止日期",
            date(2026, 8, 14) if sample else date.today(),
            min_value=date(1990, 1, 1),
        )
        benchmark = c.text_input("基准代码", "SPY", disabled=sample).strip()
        a, b, c, d = st.columns(4)
        count = a.number_input("目标持股数", 1, 100, 10)
        sector = b.number_input("每行业最多", 1, 100, 3)
        weight = c.number_input("质量权重 %", 0, 100, 40)
        fee = d.number_input("单边成本 bp", 0, 100, 10)
        compare_hold = st.checkbox("增加同池买入持有对照", value=not sample)
        run = st.form_submit_button("运行组合回测", type="primary")
    params = (benchmark, start, end, count, sector, weight, fee, compare_hold)
    key = (
        sample,
        params,
        tuple(p.stat().st_mtime_ns for p in paths)
        if sample
        else tuple(f.file_id for f in files),
    )
    if run:
        st.session_state.pop("selection_result", None)
        with st.spinner("正在逐月核对披露日期与开盘成交…"):
            from market_data import read_selection_files
            from quant_core import run_selection

            try:
                price, report = read_selection_files(
                    *(paths if sample else (BytesIO(f.getvalue()) for f in files))
                )
                result = run_selection(
                    price,
                    report,
                    benchmark,
                    start,
                    end,
                    count,
                    sector,
                    weight / 100,
                    fee,
                    compare_hold=compare_hold,
                )
            except (ValueError, TypeError, OSError, KeyError) as exc:
                st.error(f"无法计算组合。{exc}")
                return
            st.session_state.selection_result = (key, result)
    old, result = st.session_state.get("selection_result", (None, None))
    if old == key:
        _event_log(result)
        _results(result, benchmark)
