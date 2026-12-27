"""Hermetic tests for live queries, no API keys, databases or requests."""

from datetime import date, timedelta

import pytest
from requests import Timeout

import financial_data as data
import financial_sources as source


@pytest.mark.parametrize(
    "raw,key",
    [
        ("600519", "A:600519"),
        ("000001.SZ", "A:000001"),
        ("sh600519", "A:600519"),
        ("BJ:920118", "A:920118"),
        ("0700.HK", "HK:00700"),
        ("HK:700", "HK:00700"),
        ("00700", "HK:00700"),
        ("TSLA", "US:TSLA"),
        ("us:aapl", "US:AAPL"),
        ("BRK.B", "US:BRK.B"),
        ("brk-b", "US:BRK.B"),
    ],
)
def test_code(raw, key):
    assert source.symbol_key(raw) == key
    assert source.symbol_key(key) == key


@pytest.mark.parametrize(
    "bad",
    [
        "600519.SZ",
        "A:7",
        "",
        "000001.HK",
        'x")(',
        "US:../../",
        "HK:000001",
        "AAPL,TSLA",
        "6005197",
        1,
    ],
)
def test_invalid_code(bad):
    with pytest.raises((ValueError, TypeError)):
        source.symbol_key(bad)


def _report(end, kind="FY", start=None, profit=20, cashflow=35):
    return {
        "market": "US",
        "symbol": "TEST",
        "name": "Example",
        "currency": "USD",
        "assets": 200,
        "liabilities": 100,
        "revenue": 300,
        "profit": profit,
        "parent_profit": profit,
        "cashflow": cashflow,
        "kind": kind,
        "period_end": end,
        "start": start,
        "notice": None,
        "statements": [{"A": 200}, {"B": profit}, {"C": cashflow}],
    }


def test_fiscal_roll_and_no_mixing():
    rows = [
        _report("2026-09-30", "Q1", "2026-07-01", 16, 18),
        _report("2026-06-30", "FY", "2025-07-01", 31, 48),
        _report("2025-09-30", "Q1", "2025-07-01", 10, 11),
    ]
    t = data.trailing(rows)
    assert (t["basis"], t["profit"], t["cashflow"], t["assets"]) == ("TTM", 37, 55, 200)
    assert rows[0]["profit"] == 16
    assert data.trailing(rows[:2]) is None
    for change in [
        {"currency": "HKD"},
        {"cashflow": None},
        {"start": "2025-08-01"},
        {"kind": "H1"},
    ]:
        assert data.trailing([*rows[:2], dict(rows[2], **change)]) is None
    assert data.trailing([_report("2026-09-30", start="2026-07-01")]) is None


def test_stock_and_period_guards():
    day = date(2026, 12, 1)
    row = {
        "SECURITY_CODE": "00700",
        "SECUCODE": "00700.HK",
        "SECURITY_NAME_ABBR": "测试",
        "REPORT_DATE": "2026-06-30",
        "CURRENCY_ABBR": "HKD",
        "DATE_TYPE_CODE": "002",
        "ITEM_NAME": "总资产",
        "STD_ITEM_CODE": "100",
        "AMOUNT": 10,
    }
    table = [
        [
            row,
            dict(row, DATE_TYPE_CODE="005", AMOUNT=999),
            dict(row, REPORT_DATE="2027-01-01"),
        ],
        [],
        [],
    ]
    records = source.normalize("HK", "00700", table, day)
    assert len(records) == 1 and records[0]["assets"] == 10
    assert records[0]["profit"] is None
    with pytest.raises(ValueError, match="币种"):
        source.normalize("HK", "00700", [[row], [dict(row, CURRENCY_ABBR="USD")]], day)
    with pytest.raises(ValueError, match="代码"):
        source._table(
            "HK",
            "09988",
            "test",
            day,
            lambda *a, **kw: {"result": {"data": [row], "pages": 1, "count": 1}},
        )
    with pytest.raises(ValueError, match="分页"):
        source._table(
            "HK",
            "00700",
            "test",
            day,
            lambda *a, **kw: {"result": {"data": [row], "pages": 1, "count": 2}},
        )


def test_three_statements_and_broker_alias():
    def get(url, **params):
        assert 'SECURITY_CODE="BRK_B"' in params["filter"]
        table = params["reportName"].split("_")[-1]
        label = {
            "BALANCE": "总资产",
            "INCOME": "净利润",
            "CASHFLOW": "经营活动产生的现金流量净额",
        }[table]
        row = {
            "SECURITY_CODE": "BRK_B",
            "SECUCODE": "BRK_B.N",
            "SECURITY_NAME_ABBR": "Example",
            "REPORT_DATE": "2025-12-31",
            "CURRENCY_ABBR": "USD",
            "DATE_TYPE_CODE": "001",
            "ITEM_NAME": label,
            "STD_ITEM_CODE": "001",
            "AMOUNT": 30,
        }
        return {"result": {"pages": 1, "count": 1, "data": [row]}}

    report = source.statements("BRK-B", date(2026, 1, 30), get)[0]
    assert report["symbol"] == "BRK.B"
    assert report["profit"] == report["assets"] == report["cashflow"] == 30


def test_filing_types():
    assert source._cn_period("2026年三季度报告") == "2026-09-30"
    assert source._cn_period("2025年年度报告") == "2025-12-31"
    assert source._cn_period("2026年半年度报告摘要") is None
    assert source._cn_period("关于2026年第一季度报告的提示公告") is None

    def get(url, **params):
        row = {"companyName": "Demo", "filed": "10/30/2026", "period": "09/30/2026"}
        return {
            "data": {
                "symbol": "BRK/B",
                "rows": [dict(row, formType=k) for k in ["8-K", "6-K", "10-Q", "4"]],
            }
        }

    docs = source.filings("BRK.B", date(2026, 12, 1), get)
    assert [x["period"] for x in docs] == [None, None, "2026-09-30"]


@pytest.fixture
def feeds(monkeypatch):
    def reports(key, now):
        calls.append(key)
        return [
            dict(
                _report((now - timedelta(days=50)).isoformat(), profit=len(calls)),
                symbol=key.split(":")[1],
            )
        ]

    def docs(key, now):
        return [
            {
                "period": (now - timedelta(days=50)).isoformat(),
                "title": "Annual Report",
                "filed": (now - timedelta(days=1)).isoformat(),
                "url": "https://example.org/",
            }
        ]

    calls = []
    monkeypatch.setattr(data, "statements", reports)
    monkeypatch.setattr(data, "filings", docs)
    return calls


def test_no_previous_files_or_sticky_values(tmp_path, monkeypatch, feeds):
    monkeypatch.chdir(tmp_path)
    first, bad = data.get_many(["TEST", "US:test", "../"])
    again = data.get_financials("test")
    assert first["status"] == "matched" and bad["status"] == "invalid"
    assert first["latest"]["profit"] == 1 and again["latest"]["profit"] == 2
    assert feeds == ["US:TEST", "US:TEST"] and not list(tmp_path.iterdir())


def test_lag_disables_scoring_and_errors_are_independent(feeds, monkeypatch):
    monkeypatch.setattr(
        data,
        "filings",
        lambda key, now: [{"period": now.isoformat(), "filed": now.isoformat()}],
    )
    result = data.get_financials("TEST")
    assert result["latest"] and result["status"] == "lagging" and result["ttm"] is None

    def timeout(key, now):
        raise Timeout

    monkeypatch.setattr(data, "statements", timeout)
    docs = data.get_financials("TEST")
    assert (
        docs["filings"] and docs["status"] == "unavailable" and docs["latest"] is None
    )
    monkeypatch.setattr(data, "filings", timeout)
    assert not data.get_financials("TEST")["reports"]


def test_cli_and_optional_filings(feeds, monkeypatch, capsys):
    import json

    monkeypatch.setattr(data, "filings", lambda *_: pytest.fail("unexpected lookup"))
    assert data.main(["TEST", "--json", "--no-filings"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["status"] == "unverified" and not payload[0]["filings"]


def test_interactive_lookup_and_quality(feeds):
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file("app.py", default_timeout=30).run()
    app.sidebar.radio[0].set_value("财报直查").run()
    assert feeds == []
    app.text_input[0].set_value("TEST, ABC")
    app.button[0].click().run()
    assert not app.exception and len(app.metric) == 3
    assert feeds == ["US:TEST", "US:ABC"]
    app.selectbox[0].select_index(1).run()
    app.sidebar.radio[0].set_value("组合选股").run()
    assert not app.exception and any("质量分" in f.value for f in app.dataframe)
    assert len(feeds) == 2
    app.text_input[0].set_value("TEST")
    app.button[0].click().run()
    assert not app.exception and len(feeds) == 3
    app.text_input[0].set_value("???")
    app.button[0].click().run()
    assert not app.exception and not app.metric and app.warning


def test_mainland_operating_income_excludes_interest():
    base = {
        "SECUCODE": "600519.SH",
        "SECURITY_NAME_ABBR": "测试",
        "REPORT_TYPE": "三季报",
        "REPORT_DATE": "2026-09-30",
    }
    rows = source.normalize(
        "A",
        "600519",
        [
            [dict(base, TOTAL_ASSETS=100, TOTAL_LIABILITIES=30)],
            [
                dict(
                    base,
                    OPERATE_INCOME=40,
                    TOTAL_OPERATE_INCOME=42,
                    INTEREST_INCOME=2,
                    NETPROFIT=21,
                    PARENT_NETPROFIT=20,
                )
            ],
            [dict(base, NETCASH_OPERATE=0)],
        ],
        date(2026, 12, 1),
    )
    assert rows[0]["revenue"] == 40
    assert rows[0]["total_revenue"] == 42
    assert rows[0]["cashflow"] == 0
    assert rows[0]["parent_profit"] != rows[0]["profit"]


def test_announcement_unavailable_and_updated_quarter_is_partial(feeds, monkeypatch):
    def no_docs(key, today):
        raise Timeout

    monkeypatch.setattr(data, "filings", no_docs)
    snapshot = data.get_financials("test")
    assert snapshot["status"] == "unverified" and snapshot["latest"]
    monkeypatch.setattr(
        data,
        "statements",
        lambda k, day: [
            _report((day - timedelta(days=28)).isoformat(), "Q1", cashflow=None),
            _report((day - timedelta(days=119)).isoformat()),
        ],
    )
    partial = data.get_financials("test")
    assert partial["latest"]["cashflow"] is None
    assert partial["ttm"] is None
