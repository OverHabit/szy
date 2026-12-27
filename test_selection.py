from io import StringIO

import numpy as np
import pandas as pd
import pytest

from quant_core import SELECTION_NAMES, _simulate_selection, run_selection
from selection_review import reconcile

M, Q, C, E = SELECTION_NAMES


@pytest.fixture()
def data():
    days = pd.bdate_range("2020-01-01", "2021-07-15")
    blocks, records = [], []
    for i, symbol in enumerate(["B", "A", "C", "D", "SPY"]):
        close = 100 * np.cumprod(
            1 + 0.001 * (4 - i) + np.sin(np.arange(len(days))) * 0.005
        )
        blocks.append(
            pd.DataFrame(
                {
                    "symbol": symbol,
                    "date": days,
                    "open": close * 0.98,
                    "close": close,
                    "sector": "XX" if i < 2 else "YY",
                }
            )
        )
        if symbol != "SPY":
            records.append(
                [symbol, "2020-12-31", "2021-02-02", 100, 10 + i, 4 + i, 50 - i]
            )
    f = pd.DataFrame(
        records,
        columns=[
            "symbol",
            "period_end",
            "filed_at",
            "assets",
            "profit",
            "cashflow",
            "liabilities",
        ],
    )
    return pd.concat(blocks, ignore_index=True), f


def test_start_gap_fee_and_no_phantom_end_trade(data):
    p, f = data
    r = run_selection(p, f, count=1, fee_bps=10)
    assert r.nav.index[0] == pd.Timestamp("2021-02-26")
    assert r.nav.iloc[0].eq(1).all()
    assert r.nav.iloc[1][M] == pytest.approx(1 / 0.98 / 1.001)
    assert r.rankings.signal.max() == pd.Timestamp("2021-06-30")
    assert (r.trades.date > r.trades.signal).all()
    assert r.trades.fee.to_numpy() == pytest.approx(
        r.trades.amount.abs().to_numpy() * 0.001
    )
    assert (r.metrics["累计收益"] - (r.nav.iloc[-1] - 1)).abs().max() < 1e-10
    np.testing.assert_allclose((r.annual + 1).prod(), r.nav.iloc[-1])
    reconcile(r, p)


def test_month_boundary_and_unchanged_past(data):
    p, f = data
    r = run_selection(p, f, count=2)
    p.loc[p.date >= "2021-05-01", "close"] *= 5
    q = run_selection(p, f, count=2)
    pd.testing.assert_frame_equal(r.nav.loc[:"2021-04-30"], q.nav.loc[:"2021-04-30"])
    pd.testing.assert_frame_equal(
        r.rankings.query("signal <= '2021-04-30'"),
        q.rankings.query("signal <= '2021-04-30'"),
    )
    s = run_selection(p, f, end="2021-04-30")
    assert s.rankings.signal.max() == pd.Timestamp("2021-03-31")


def test_filing_time_and_restatement(data):
    p, f = data
    later = f[f.symbol == "A"].assign(filed_at="2021-03-31", profit=-2)
    r = run_selection(p, pd.concat([f, later]), count=2)
    x = r.rankings.query("symbol=='A'").set_index("signal")
    assert x.loc["2021-03-31", "profit"] == 11
    assert x.loc["2021-04-30", "profit"] == -2
    assert x.loc["2021-04-30", Q] == 0
    assert (r.rankings.filed_at < r.rankings.signal).all()


def test_quality_tilt_and_sector_cap(data):
    p, f = data
    r = run_selection(p, f, count=2, sector_max=1, quality_weight=1)
    day = r.rankings[r.rankings.signal == r.nav.index[0]].set_index("symbol")
    assert set(day.index[day[M] > 0]) == {"B", "C"}
    assert set(day.index[day[Q] > 0]) == {"A", "D"}
    assert day[Q].sum() == 1 and day[E].eq(0.25).all()
    assert day.loc["D", "quality"] == 1
    pd.testing.assert_series_equal(r.nav[M], r.nav[C], check_names=False)


def test_missing_and_stale_reports_leave_cash(data):
    p, f = data
    f.loc[f.symbol == "A", "cashflow"] = np.nan
    f.loc[f.symbol == "D", "period_end"] = "2018-12-31"
    f.loc[f.symbol == "C", "profit"] = -1
    r = run_selection(p, f, count=4)
    day = r.rankings[r.rankings.signal == r.nav.index[0]]
    assert day[Q].sum() == 0.25
    assert day[C].sum() == 0.5
    assert day[M].sum() == 1
    reconcile(r, p)


def test_dynamic_membership_and_skip_recent_month(data):
    p, f = data
    p["eligible"] = 1
    p.loc[(p.symbol == "B") & (p.date < "2021-04-01"), "eligible"] = 0
    r = run_selection(p, f, count=1)
    p.loc[(p.symbol == "D") & (p.date >= "2021-02-01"), "close"] *= 10
    q = run_selection(p, f, count=1)
    x = q.rankings
    assert "B" not in set(x[x.signal < "2021-04-01"].symbol)
    assert "B" in set(x[x.signal >= "2021-04-01"].symbol)
    pd.testing.assert_frame_equal(
        x[x.signal == q.nav.index[0]], r.rankings[r.rankings.signal == r.nav.index[0]]
    )


def test_overnight_sell_and_two_sided_rebalance():
    days = pd.date_range("2024-01-01", periods=3)
    op = pd.DataFrame({"A": [1, 10, 8], "B": [1, 50, 20]}, index=days)
    cl = pd.DataFrame({"A": [1, 15, 7], "B": [1, 80, 21]}, index=days)
    targets = {days[0]: pd.Series({"A": 1.0}), days[1]: pd.Series({"B": 1.0})}
    nav, logs, _ = _simulate_selection(op, cl, targets, 0.001, M)
    assert nav[2] == pytest.approx(8 / 10 * 0.999 / 1.001**2 * 21 / 20)
    assert len(logs) == 3


def test_missing_execution_price_stops(data):
    p, f = data
    p = p[~((p.symbol == "A") & (p.date == "2021-03-01"))]
    with pytest.raises(ValueError, match="缺开盘价"):
        run_selection(p, f, count=4)


def test_stale_close_only_one_day(data):
    p, f = data
    missing = (p.symbol == "B") & (p.date == "2021-03-02")
    r = run_selection(p[~missing], f, count=4)
    assert set(r.gaps.symbol) == {"B"}
    with pytest.raises(ValueError, match="缺收盘价"):
        run_selection(
            p[~(missing | ((p.symbol == "B") & (p.date == "2021-03-03")))], f, count=4
        )


def test_bad_inputs(data):
    p, f = data
    with pytest.raises(ValueError, match="重复"):
        run_selection(p, pd.concat([f, f]))
    with pytest.raises(ValueError, match="早于"):
        run_selection(p, f.assign(filed_at="2019-01-01"))
    with pytest.raises(ValueError, match="无可执行"):
        run_selection(p, f, end="2020-10-01")
    with pytest.raises(ValueError, match="无效"):
        run_selection(p, f, fee_bps=-1)
    with pytest.raises(ValueError, match="基准"):
        run_selection(p, f, benchmark="XX")


def test_csv_preserves_codes():
    from market_data import read_selection_files

    p, f = read_selection_files(
        StringIO("symbol,sector\n000001,01\n"), StringIO("symbol,assets\n000001,\n")
    )
    assert p.symbol[0] == f.symbol[0] == "000001"
    assert p.sector[0] == "01" and pd.isna(f.assets[0])


def test_selection_panel_offline(tmp_path, monkeypatch, data):
    from streamlit.testing.v1 import AppTest

    import selection_ui

    p, f = data
    monkeypatch.setattr(selection_ui, "SAMPLE", tmp_path)
    p.to_csv(tmp_path / "prices.csv", index=False)
    f.to_csv(tmp_path / "reports.csv", index=False)
    app = AppTest.from_file("app.py", default_timeout=30).run()
    app.radio[0].set_value("组合选股").run()
    next(x for x in app.radio if x.label == "数据").set_value("美股历史样本").run()
    app.button[0].click().run()
    assert not app.exception and not app.error
    assert len(app.get("plotly_chart")) == 1
    assert app.dataframe[0].value.index[0] == M
    app.selectbox[0].select_index(2).run()
    assert not app.exception
    assert len(app.get("download_button")) == 4
