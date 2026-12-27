"""Small artificial ledgers plus dated exchange calendar integrity checks."""

from datetime import date
from io import BytesIO
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pytest

import a_share_replay as api
import annual_reports
import chinext50 as history
from market_data import read_selection_files
from quant_core import PASSIVE_NAME, SELECTION_NAMES, run_selection
from selection_review import reconcile

M, Q, C, E = SELECTION_NAMES


def test_announcement_is_not_the_inclusion_date():
    original = history.members_on(history.FIRST)
    assert len(original) == 50 and "302132" in original and "300114" not in original
    for pub, eff, ins, outs, _ in history.CHANGES:
        prior = history.members_on(date.fromisoformat(pub))
        actual = history.members_on(date.fromisoformat(eff))
        assert set(ins.split()) == actual - prior
        assert set(outs.split()) == prior - actual
        assert len(actual) == 50
    assert "300751" not in history.members_on(date(2025, 6, 16))
    assert "300751" in history.members_on(date(2026, 6, 15))
    assert history.sectors_on(date(2026, 9, 30))["302132"][0].startswith("C39")
    assert history.sectors_on(date(2026, 10, 1))["302132"][0].startswith("C37")
    assert set(history.revisions(date(2025, 6, 10)).reason) == {"起始名单", "代码变更"}


def test_calendar_cannot_extend_or_replace_members():
    for day in [date(2025, 3, 31), date(2026, 12, 25)]:
        with pytest.raises(ValueError, match="不能外推"):
            history.members_on(day)
    with pytest.raises(ValueError, match="调出"):
        history._apply(
            history.BASE, ("2025-03-01", "2025-03-02", "300001", "300002", "")
        )
    with pytest.raises(ValueError, match="调出"):
        history._apply(
            history.BASE, ("2025-03-03", "2025-03-02", "300024", "300002", "")
        )
    days = pd.DataFrame({"date": pd.bdate_range("2025-04-01", "2025-06-30")})
    pool = history.plan(days, history.FIRST, date(2025, 6, 30))
    assert len(pool) == 100 and "300024" not in set(pool.symbol)
    assert pool.signal.min() == pd.Timestamp("2025-04-30")
    with pytest.raises(ValueError, match="下月"):
        history.plan(days, history.FIRST, date(2025, 4, 30))


def test_calendar_halts_need_exact_exchange_dates():
    dates = pd.to_datetime(["2026-02-05", "2026-02-06", "2026-02-09", "2026-02-24"])
    x = pd.DataFrame(
        {
            "date": dates,
            "symbol": "300442",
            "open": 1.0,
            "close": 1.0,
            "sector": "unknown",
        }
    )
    p = history.mark_prices(x.iloc[[0, 3]], dates)
    assert list(p.event) == ["", "suspend", "suspend", ""]
    assert p.loc[p.event == "suspend", "open"].isna().all()
    assert p.eligible.eq(1).all()
    with pytest.raises(ValueError, match="停牌日存在成交"):
        history.mark_prices(x, dates)
    with pytest.raises(ValueError, match="300442.*02-05"):
        history.mark_prices(x.iloc[[3]], dates)


def test_report_choice_keeps_the_revision_barrier():
    docs = [
        {"period_end": "2022-12-31", "filed_at": "2023-03-31"},
        {"period_end": "2023-12-31", "filed_at": "2024-03-31"},
        {"period_end": "2023-12-31", "filed_at": "2024-04-30", "full": False},
        {"period_end": "2022-12-31", "filed_at": "2024-05-02"},
    ]
    visible = annual_reports._visible_documents
    assert visible(docs, [date(2024, 4, 30)]) == docs[1:2]
    assert visible(docs, [date(2024, 5, 31)]) == docs[2:3]
    assert visible(docs, [date(2026, 5, 31)]) == []


def test_annual_layout_and_reversed_columns():
    pages = (
        ["示例 2025 年年度报告"]
        + ["目录"] * 12
        + [
            "股票代码 300015",
            "合并资产负债表\n单位：元\n项目 期末余额 期初余额\n资产总计 150,000 140,000\n负债合计 80,000 90,000\n所有者权益合计 70,000 50,000",
            "合并利润表\n2025年度 人民币元\n项目 2025年 2024年\n所得税费用 10,000 21,000 五、净利润（净亏损以负号填列） 32,000 33,000 （一）按经营持续性分类 37,000 80,000",
            "合并现金流量表\n单位：元\n2025年 2024年\n流出小计 66,000 77,000 经营活动产生的现金流量净额 17,000 27,000 二、投资活动产生的现金流量： 80,000 90,000",
        ]
    )
    row = annual_reports.extract_statement(pages, "300015", 2025)
    assert row["profit"] == 32000 and row["cashflow"] == 17000
    pages[14] = pages[14].replace("期末余额 期初余额", "期初余额 期末余额")
    with pytest.raises(ValueError):
        annual_reports.extract_statement(pages, "300015", 2025)


def test_disordered_pdf_uses_physical_position():
    class Search:
        calls = 0

        def get_next(self):
            self.calls += 1
            return (0, 8) if self.calls == 1 else None

        def close(self):
            pass

    class Page:
        def get_charbox(self, i):
            return (10, 100, 17, 108)

        def search(self, label):
            return Search()

        def get_text_bounded(self, bottom=None, top=None):
            higher = "经营活动产生的现金流量净额 85,000 81,000"
            lower = "母公司现金流量表\n本期金额"
            if bottom:
                return higher
            if top:
                return lower
            return lower + "\n" + higher

    s = annual_reports._read_page(Page())
    assert s.startswith("经营活动") and s.index("母公司") > 0


@pytest.fixture
def ledger():
    days = pd.bdate_range("2020-01-01", "2021-07-12")

    def series(s, rate):
        levels = 100 * np.cumprod(1 + rate + 0.004 * np.sin(np.arange(len(days))))
        return pd.DataFrame(
            {
                "date": days,
                "symbol": s,
                "sector": s,
                "open": levels,
                "close": levels,
                "eligible": 1,
                "event": "",
                "known_on": "",
                "event_source": "",
                "cash_per_share": np.nan,
            }
        )

    p = pd.concat(
        [series("A", 0.002), series("B", 0.0005), series("ETF", 0)], ignore_index=True
    )
    f = pd.DataFrame(
        {
            "symbol": ["A", "B"],
            "period_end": "2020-12-31",
            "filed_at": "2021-02-01",
            "assets": 100,
            "liabilities": 20,
            "profit": 12,
            "cashflow": 15,
        }
    )
    return p, f


def event(p, day, kind, value=np.nan):
    hit = p.symbol.eq("A") & p.date.eq(day)
    p.loc[
        hit, ["event", "known_on", "event_source", "open", "close", "cash_per_share"]
    ] = [kind, day, "测试公告", np.nan, np.nan, value]
    if kind in ("settle", "delist"):
        p.drop(p.index[p.symbol.eq("A") & p.date.gt(day)], inplace=True)


def simulate(p, f):
    return run_selection(p, f, "ETF", count=1, fee_bps=10, compare_hold=True)


def test_suspension_freezes_marks_and_defers_the_order(ledger):
    p, f = ledger
    p.loc[p.symbol.eq("A") & p.date.ge("2021-03-31"), "eligible"] = 0
    for d in ("2021-04-01", "2021-04-02", "2021-04-05"):
        event(p, d, "suspend")
    r = simulate(p, f)
    assert r.nav.loc["2021-03-31":"2021-04-05", M].nunique() == 1
    assert r.gaps.empty
    exit_trade = r.trades.query("portfolio==@M and symbol=='A' and amount<0").iloc[0]
    assert exit_trade.signal == pd.Timestamp(
        "2021-03-31"
    ) and exit_trade.date == pd.Timestamp("2021-04-06")
    assert not r.trades.date.between("2021-04-01", "2021-04-05").any()
    assert (r.events.action == "延后调仓执行").any()
    assert r.trades[r.trades.portfolio == PASSIVE_NAME].date.nunique() == 1
    reconcile(r, p)


@pytest.mark.parametrize("cash", [0.0, 132.25])
def test_settlement_clears_units_once_without_a_fake_trade(ledger, cash):
    p, f = ledger
    before = simulate(p, f)
    event(p, "2021-03-12", "settle", cash)
    r = simulate(p, f)
    pd.testing.assert_frame_equal(
        before.nav.loc[:"2021-03-11"], r.nav.loc[:"2021-03-11"]
    )
    paid = r.events.query("portfolio==@M and action=='现金清偿'")
    assert len(paid) == 1
    qty = -paid.qty.iloc[0]
    assert qty > 0 and paid.cash.iloc[0] == pytest.approx(qty * cash)
    assert r.nav.loc["2021-03-12", M] == pytest.approx(qty * cash)
    assert not r.trades.date.eq("2021-03-12").any()
    assert not (r.trades.date.ge("2021-03-12") & r.trades.symbol.eq("A")).any()
    reconcile(r, p)


def test_no_delisting_value_means_no_nav(ledger):
    p, f = ledger
    event(p, "2021-03-12", "delist")
    with pytest.raises(ValueError, match="2021-03-12.*A.*清偿"):
        simulate(p, f)


@pytest.mark.parametrize(
    "field,value",
    [
        ("cash_per_share", np.nan),
        ("cash_per_share", -1),
        ("cash_per_share", np.inf),
        ("known_on", "2021-03-13"),
        ("event_source", ""),
        ("event", "unknown"),
        ("close", 110),
    ],
)
def test_reject_invalid_terminal_events(ledger, field, value):
    p, f = ledger
    event(p, "2021-03-12", "settle", 120)
    p.loc[p.event.eq("settle"), field] = value
    with pytest.raises(ValueError):
        simulate(p, f)


def test_no_post_terminal_quotes(ledger):
    p, f = ledger
    extra = p.iloc[[len(p) // 3 - 1]].copy()
    event(p, "2021-03-12", "settle", 1)
    with pytest.raises(ValueError, match="终止事件"):
        simulate(pd.concat([p, extra]), f)


@pytest.fixture
def network(monkeypatch):
    requested = {}

    def prices(s, start, end, benchmark):
        days = pd.bdate_range(start, end)
        for sym, begin, resume, _, _ in history.HALTS:
            if s == sym:
                days = days[(days < begin) | (days >= resume)]
        n = int(s[-3:])
        levels = 100 * np.cumprod(
            1 + 0.005 * np.cos(np.arange(len(days))) + n * 0.000002
        )
        return pd.DataFrame(
            {
                "symbol": s,
                "date": days,
                "open": levels,
                "close": levels,
                "sector": "-",
                "price_source": "test",
            }
        )

    def filings(s, start, end, *, signals):
        requested[s] = signals
        return [
            {
                "symbol": s,
                "period_end": "2024-12-31",
                "filed_at": "2025-03-01",
                "assets": 100,
                "profit": 10,
                "liabilities": 33,
                "cashflow": 15,
                "pdf_pages": "1,2,3,4",
                "source_url": "https://example.org",
                "audit": "通过",
            }
        ]

    monkeypatch.setattr(api, "fetch_replay_prices", prices)
    monkeypatch.setattr(api, "annual_reports", filings)
    return requested


def test_dynamic_pool_and_bundle_roundtrip(network):
    run = api.run_replay("", "2025-04-01", "2025-08-04", historical=True)
    r = run.result
    assert len(network) == 55 and min(network["300024"]) == date(2025, 6, 30)
    assert max(network["300003"]) == date(2025, 5, 30)
    assert len(run.audit["monthly"]) == 4 and len(run.audit["members"]) == 200
    assert len(run.audit["exits"].query("reason=='调出成分' and portfolio==@E")) == 5
    assert len(r.trades[r.trades.portfolio == PASSIVE_NAME]) == 49
    assert r.rankings.query("symbol=='300024'").signal.min() == pd.Timestamp(
        "2025-06-30"
    )
    assert r.rankings.query("symbol=='300003'").signal.max() == pd.Timestamp(
        "2025-05-30"
    )
    with ZipFile(BytesIO(run.bundle())) as z:
        assert not z.testzip()
        assert {
            "events.csv",
            "monthly.csv",
            "members.csv",
            "exits.csv",
            "changes.csv",
            "suspensions.csv",
        } <= set(z.namelist())
        p, f = read_selection_files(
            BytesIO(z.read("prices.csv")), BytesIO(z.read("reports.csv"))
        )
    q = run_selection(
        p, f, "510300", "2025-04-01", "2025-08-04", 2, 2, 0.4, 10, compare_hold=True
    )
    np.testing.assert_allclose(r.nav, q.nav, atol=1e-10, rtol=0)
    reconcile(q, p)


def test_online_historical_mode_runs_only_on_submit(network):
    from streamlit.testing.v1 import AppTest

    a = AppTest.from_file("app.py", default_timeout=70).run()
    a.sidebar.radio[0].set_value("组合选股").run()
    next(x for x in a.radio if x.label == "数据").set_value("历史成分回测").run()
    assert not a.exception and not network
    a.date_input[1].set_value(date(2025, 8, 4))
    a.button[0].click().run()
    assert not a.exception and not a.error and len(a.metric) == 3
    assert len(a.get("download_button")) == 5
    a.selectbox[0].select_index(1).run()
    assert not a.exception and not a.error
    a.date_input[1].set_value(date(2025, 4, 10))
    a.button[0].click().run()
    assert a.error and not a.metric


def test_recover_same_filing_only(monkeypatch):
    rows = [
        {
            "symbol": "300750",
            "period_end": "2024-12-31",
            "source_url": "exact",
            "audit": "原文请求失败",
        },
        {
            "symbol": "300750",
            "period_end": "2023-12-31",
            "source_url": "skip",
            "audit": "通过",
        },
    ]
    calls = []

    def fetch(url):
        calls.append(url)
        if len(calls) == 1:
            raise annual_reports.requests.Timeout()
        return b"pdf"

    def facts(blob, symbol, year):
        assert (blob, symbol, year) == (b"pdf", "300750", 2024)
        return {"profit": 331}

    monkeypatch.setattr(annual_reports, "_pdf_facts", facts)
    annual_reports.retry_downloads(rows, fetch=fetch, pause=lambda n: None)
    assert (
        calls == ["exact", "exact"]
        and rows[0]["profit"] == 331
        and rows[0]["audit"] == "通过"
    )


def test_download_outage_blocks_returns():
    rows = [
        {
            "symbol": "300750",
            "period_end": "2024-12-31",
            "source_url": "exact",
            "audit": "未取得 PDF 原文",
        }
    ]
    calls = []

    def fail(url):
        calls.append(url)
        raise annual_reports.requests.Timeout()

    with pytest.raises(ValueError, match="300750/2024.*停止计算"):
        annual_reports.retry_downloads(rows, fetch=fail, pause=lambda n: None)
    assert calls == ["exact", "exact"]


def test_incomplete_candidate_coverage_is_not_a_valid_run(network, monkeypatch):
    provider = api.annual_reports

    def broken(*a, **kw):
        rows = provider(*a, **kw)
        if a[0] == "300750":
            rows[0].update(audit="版式未知", profit=None)
        return rows

    monkeypatch.setattr(api, "annual_reports", broken)
    with pytest.raises(ValueError, match="停止展示收益.*300750"):
        api.run_replay("", "2025-04-01", "2025-08-04", historical=True)


def test_suspension_does_not_disclose_future_opening(network):
    run = api.run_replay("", "2025-04-01", "2026-02-11", historical=True)
    halts = run.audit["suspensions"].set_index("symbol")
    assert halts.loc["300442", "resume"] == ""
    assert halts.loc["300442", "resume_source"] == ""
    assert run.audit["changes"].effective.max() == "2025-12-15"
    assert run.result.nav.index.max() == pd.Timestamp("2026-02-11")
