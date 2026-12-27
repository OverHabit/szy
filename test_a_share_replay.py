"""Offline checks of annual statement boundaries, execution and the new UI."""

import io
import json
import zipfile
from datetime import date

import numpy as np
import pandas as pd
import pytest
import requests

import a_share_replay as live
import annual_reports as annual
import market_data
from quant_core import PASSIVE_NAME, SELECTION_NAMES, run_selection
from selection_review import reconcile

PAGES = [
    "测试股份 证券代码 600519 公司 2023 年年度报告",
    """合并资产负债表
单位：人民币千元
项目 2023年12月31日 2022年12月31日
资产总计 610,000 604,000
负债合计 310,000 304,000
所有者权益（或股东权
益）合计
300,000 300,000
母公司资产负债表
资产总计 450,000 410,000""",
    """合并利润表
单位：元
项目 2023年度 2022年度
五、净利润（净亏损以“－”号填
列）
-13,001,992.57 14,302,255.00
母公司利润表
四、净利润 16,999,999.00 1,234,567.00""",
    """合并现金流量表
单位：万元
2023年度 2022年度
经营活动产生的现金流量净额 61 (18,500) 22,999
母公司现金流量表
经营活动产生的现金流量净额 92,349 80,000""",
]


def test_original_consolidated_column_sign_dates_and_units():
    row = annual.extract_statement(PAGES, "600519", 2023)
    assert row == {
        "assets": 610000000.0,
        "liabilities": 310000000.0,
        "profit": -13001992.57,
        "cashflow": -185000000.0,
        "pdf_pages": "2,2,3,4",
    }


@pytest.mark.parametrize(
    "index,old,new",
    [
        (0, "600519", "600518"),
        (0, "2023 年年度报告", "2022 年年度报告"),
        (1, "310,000", "320,000"),
        (2, "-13,001,992.57", "—"),
        (2, "-13,001,992.57", ""),
        (3, "2023年度 2022年度", "2022年度 2023年度"),
        (3, "单位：万元", ""),
        (3, "合并现金流量表", "母公司现金流量表"),
    ],
)
def test_do_not_guess(index, old, new):
    pages = PAGES.copy()
    pages[index] = pages[index].replace(old, new)
    with pytest.raises(ValueError):
        annual.extract_statement(pages, "600519", 2023)


def test_consolidated_and_standalone_on_same_line():
    pages = PAGES.copy()
    pages[2] = """2023年度合并及公司利润表
除特别注明外，金额单位为人民币千元
2023年 2022年 2023年 2022年
合并 合并 公司 公司
四、净利润 38,757 33,745 28,517 17,326"""
    assert annual.extract_statement(pages, "600519", 2023)["profit"] == 38757000
    pages[2] = pages[2].replace("合并 合并 公司 公司", "公司 公司 合并 合并")
    with pytest.raises(ValueError):
        annual.extract_statement(pages, "600519", 2023)


def _item(day, num, title="2023年年度报告", symbol="600519", name="年度报告全文"):
    return {
        "notice_date": day,
        "art_code": "AN" + str(num),
        "title": title,
        "codes": [{"stock_code": symbol}],
        "columns": [{"column_name": name}],
    }


def test_correction_supersedes_earlier_filing_only_when_public(monkeypatch):
    rows = [
        _item("2024-05-18", 5, "2023年年度报告（修订版）"),
        _item("2024-04-10", 4, "2023年年度报告更正公告", name="更正公告"),
        _item("2024-04-02", 3, "2023年年度报告摘要"),
        _item("2024-04-02", 2),
        _item("2024-04-01", 1, symbol="002594"),
    ]

    def get(*a, **kw):
        return {"data": {"list": rows, "total_hits": len(rows)}}

    monkeypatch.setattr(
        annual, "_pdf_facts", lambda url, *args: {"profit": 5 if "AN5_" in url else 2}
    )
    values = annual.annual_reports(
        "600519", date(2024, 1, 1), date(2024, 6, 30), get=get, fetch=lambda url: url
    )
    assert [(x["filed_at"], x["profit"]) for x in values] == [
        ("2024-04-02", 2),
        ("2024-04-10", None),
        ("2024-05-18", 5),
    ]
    cutoff = annual.annual_reports(
        "600519", date(2024, 1, 1), date(2024, 4, 30), get=get, fetch=lambda url: url
    )
    assert values[:2] == cutoff


def test_pdf_problem_keeps_audit_record():
    def get(*a, **kw):
        return {"data": {"list": [_item("2024-04-05", 1)], "total_hits": 1}}

    rows = annual.annual_reports(
        "600519",
        date(2024, 1, 1),
        date(2024, 6, 1),
        get=get,
        fetch=lambda url: b"bad pdf",
    )
    assert rows[0]["profit"] is None and "原文无法读取" in rows[0]["audit"]


def test_codes_and_limits():
    assert live.parse_codes("000333,600519.SH，sz000333") == ["000333", "600519"]
    for bad in [
        "000333",
        "600519 510300",
        "AAPL 600519",
        "600519 0700.HK",
        "000333 sz000333",
    ]:
        with pytest.raises(ValueError):
            live.parse_codes(bad)
    with pytest.raises(ValueError, match="持股数"):
        live.run_replay("600519 000333", "2022-01-01", "2023-01-01", 3)
    with pytest.raises(ValueError, match="截止日"):
        live.run_replay("600519 000333", "2022-01-01", "2099-01-01")


def test_fallback_and_no_raw_quote_substitution(monkeypatch):
    class Response:
        text = 'a={"data":{"sh600519":{"day":[["2024-02-05",11,12,13,10,50]]}}}'

        def raise_for_status(self):
            pass

    monkeypatch.setattr(market_data.requests, "get", lambda *a, **k: Response())

    def fallback(s, start, end, adjust):
        assert adjust == "hfq" and s == "600519"
        return pd.DataFrame(
            {
                "date": ["2024-02-05"],
                "open": [25],
                "high": [29],
                "low": [22],
                "close": [28],
                "volume": [10],
            }
        )

    monkeypatch.setattr(market_data, "_fetch_history_eastmoney", fallback)
    p = market_data.fetch_replay_prices("600519", date(2024, 2, 1), date(2024, 2, 6))
    assert p["close"].iloc[0] == 28 and p.price_source.iloc[0] == "东方财富"


@pytest.fixture
def feeds(monkeypatch):
    calls = []

    def quotes(s, start, end, benchmark):
        i = int(s[-2:]) + 1
        days = pd.bdate_range(start, end)
        price = 100 * np.exp(
            np.arange(len(days)) * 0.00001 * i + np.sin(np.arange(len(days))) * 0.01
        )
        return pd.DataFrame(
            {
                "symbol": s,
                "sector": "ETF" if benchmark else "未分行业",
                "date": days,
                "price_source": "Test",
                "close": price,
                "open": price * 0.995,
            }
        )

    def docs(s, start, end):
        calls.append(s)
        base = {
            "symbol": s,
            "period_end": "2023-12-31",
            "filed_at": "2024-02-01",
            "assets": 100,
            "profit": 10,
            "liabilities": 50,
            "cashflow": 15,
            "title": "测试",
            "audit": "通过",
            "source_url": "https://example.org/filing",
            "pdf_pages": "1,2,3,4",
        }
        if s == "600519":
            return [
                base,
                dict(base, filed_at="2024-04-30", profit=None, audit="未核对"),
            ]
        return [base]

    monkeypatch.setattr(live, "fetch_replay_prices", quotes)
    monkeypatch.setattr(live, "annual_reports", docs)
    return calls


def test_online_hold_no_rebalance_and_reproduction(feeds, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run = live.run_replay("600519,000333 600519", "2024-02-01", "2024-09-11", 1)
    r = run.result
    assert not list(tmp_path.iterdir())
    assert feeds == ["600519", "000333"]
    block = r.rankings.query("symbol=='600519'").set_index("signal")
    assert block.loc["2024-04-30", "profit"] == 10
    assert pd.isna(block.loc["2024-05-31", "profit"])
    assert (r.trades.date > r.trades.signal).all()
    buys = r.trades[r.trades.portfolio == PASSIVE_NAME]
    assert len(buys) == 2 and buys.date.nunique() == 1 and buys.amount.gt(0).all()
    assert r.nav[PASSIVE_NAME].iloc[1] == pytest.approx(1 / 0.995 / 1.001)
    assert r.nav[PASSIVE_NAME].iloc[1] == pytest.approx(
        r.nav[SELECTION_NAMES[3]].iloc[1]
    )
    assert r.nav[PASSIVE_NAME].iloc[-1] != r.nav[SELECTION_NAMES[3]].iloc[-1]
    reconcile(r, run.prices)
    with zipfile.ZipFile(io.BytesIO(run.bundle())) as z:
        assert z.testzip() is None
        cfg = json.loads(z.read("settings.json"))
        p, f = market_data.read_selection_files(
            io.BytesIO(z.read("prices.csv")), io.BytesIO(z.read("reports.csv"))
        )
    assert "000333" in set(f.symbol)
    q = run_selection(
        p,
        f,
        **{k: v for k, v in cfg.items() if k not in ("codes", "adjust", "queried_at")},
    )
    np.testing.assert_allclose(r.nav, q.nav, rtol=0, atol=1e-11)


def test_announcement_failure_is_not_silent_exclusion(feeds, monkeypatch):
    def fail(*args):
        raise requests.Timeout

    monkeypatch.setattr(live, "annual_reports", fail)
    with pytest.raises(ValueError, match="600519 公告目录读取失败"):
        live.run_replay("600519 000333", "2024-02-01", "2024-09-11")


def test_page_no_network_before_submit_and_no_old_results(feeds):
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file("app.py", default_timeout=30).run()
    app.sidebar.radio[0].set_value("组合选股").run()
    next(x for x in app.radio if x.label == "数据").set_value("A 股联网回测").run()
    assert not app.exception and not feeds and not app.metric
    app.text_input[0].set_value("600519 000333")
    app.date_input[0].set_value(date(2024, 2, 1))
    app.date_input[1].set_value(date(2024, 9, 11))
    app.button[0].click().run()
    assert not app.exception and not app.error
    assert len(app.metric) == 3 and app.warning
    assert len(app.get("download_button")) == 5
    app.selectbox[0].select_index(1).run()
    assert len(feeds) == 2 and not app.exception
    app.text_input[0].set_value("600519")
    app.button[0].click().run()
    assert app.error and not app.metric and not app.exception
