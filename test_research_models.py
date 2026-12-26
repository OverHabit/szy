import numpy as np
import pandas as pd
import pytest

from daily_signal import evaluate_entry, format_report, run_once
from quant_core import run_research_strategy
from research_models import MODELS
from watchlist_store import export_watchlist, replace_watchlist, save_watchlist_entry


def prices(close):
    close = np.asarray(close, dtype=float)
    return pd.DataFrame({
        "date": pd.bdate_range("2024-01-02", periods=len(close)),
        "open": close, "high": close + 0.3, "low": close - 0.3,
        "close": close, "volume": 10000,
    })


def sample(key):
    if key == "regression_momentum":
        return prices(np.r_[100 * np.exp(0.002 * np.arange(151)), 130, 128, 127])
    if key == "band_recovery":
        return prices(np.r_[np.linspace(60, 100, 130), [100] * 20, 90, 97, 98, 101, 102])
    breakout = prices(np.r_[[100] * 100, 104, 105, 99, 98])
    breakout.loc[100, ["open", "low"]] = [101, 100.8]
    return breakout


@pytest.mark.parametrize("key,entry,exit_bar", [
    ("regression_momentum", 119, 151),
    ("band_recovery", 151, 153),
    ("squeeze_breakout", 100, 102),
])
def test_signals_fills_report_and_costs(key, entry, exit_bar):
    frame = sample(key)
    result, metrics, trades = run_research_strategy(frame, key, fee_bps=10)
    assert result.index[result.signal.diff() == 1].tolist() == [entry]
    assert result.index[result.exit_signal].tolist() == [exit_bar]
    assert result.index[result.trade != 0].tolist() == [entry + 1, exit_bar + 1]
    assert result.trail.iloc[entry + 1:exit_bar + 1].is_monotonic_increasing
    expected = frame.open.iloc[exit_bar + 1] * 0.999 / (frame.open.iloc[entry + 1] * 1.001) - 1
    assert trades["收益率"].item() == pytest.approx(expected)
    assert metrics.total_return == pytest.approx(expected)
    for index, action in [(entry, "策略买入信号"), (exit_bar, "策略卖出信号")]:
        prefix = frame.iloc[:index + 1]
        if len(prefix) < result.attrs["warmup"] + 1:
            continue
        partial, _, _ = run_research_strategy(prefix, key, fee_bps=10)
        pd.testing.assert_frame_equal(partial, result.iloc[:index + 1])
        item = evaluate_entry({"strategy_id": key, "fee_bps": 10}, prefix)
        assert item.action == action
        assert result.event.iloc[index] in item.reason


def test_regression_known_slope_and_flat_window():
    data, _, _ = run_research_strategy(sample("regression_momentum"), "regression_momentum")
    assert data.slope_pct.iloc[119] == pytest.approx(0.2)
    assert data.r2.iloc[119] == pytest.approx(1)
    assert data.fit.iloc[119] == pytest.approx(data.close.iloc[119])
    assert data.event.iloc[151] == "收盘触及跟踪退出线"
    assert data.event.iloc[152] == "跟踪退出后冷静期"
    flat, _, trades = run_research_strategy(prices([100] * 180), "regression_momentum")
    assert flat.r2.iloc[-1] == 0 and trades.empty


def test_recovery_waits_for_reentry_and_limits_holding_period():
    frame = prices(np.r_[np.linspace(60, 100, 130), [100] * 20, 90, [97] * 13])
    result, _, _ = run_research_strategy(frame, "band_recovery")
    assert not result.signal.iloc[150] and result.signal.iloc[151]
    assert result.event.iloc[161] == "持满 10 根日线"
    assert result.trade.iloc[162] == -1


def test_squeeze_rejects_weak_finish_and_never_uses_current_high_for_channel():
    frame = sample("squeeze_breakout")
    frame.loc[100, "high"] = 110
    data, _, _ = run_research_strategy(frame, "squeeze_breakout")
    assert data.ceiling.iloc[100] == pytest.approx(100.3)
    assert data.compressed.iloc[100] and not data.signal.iloc[100]


@pytest.mark.parametrize("key", MODELS)
def test_future_prices_do_not_change_history(key):
    random = np.random.default_rng(424)
    frame = prices(100 * np.exp(random.normal(0.001, 0.015, 440).cumsum()))
    baseline, _, _ = run_research_strategy(frame, key)
    frame.loc[300:, ["open", "high", "low", "close"]] *= 2
    revised, _, _ = run_research_strategy(frame, key)
    pd.testing.assert_frame_equal(baseline.iloc[:300], revised.iloc[:300])


@pytest.mark.parametrize("key", MODELS)
def test_data_quality_and_watchlist_roundtrip(key, tmp_path):
    frame = sample(key)
    with pytest.raises(ValueError, match="预热"):
        run_research_strategy(frame.iloc[:50], key)
    with pytest.raises(ValueError, match="退出倍数"):
        run_research_strategy(frame, key, stop_atr=np.nan)
    invalid = frame.copy()
    invalid.loc[5, "high"] = 0
    with pytest.raises(ValueError, match="最高价"):
        run_research_strategy(invalid, key)
    path = tmp_path / "test.db"
    replace_watchlist([], path)
    item = dict(strategy_id=key, symbol="510300", instrument_type="etf", stop_atr=2.5)
    ident = save_watchlist_entry(item, path)
    save_watchlist_entry(dict(item, id=ident, stop_atr=3.5), path)
    exported = export_watchlist(path)
    assert exported[0]["stop_atr"] == 3.5
    replace_watchlist(exported, path)
    assert export_watchlist(path) == exported
    quotes = frame.iloc[:-1].copy()
    today = quotes.date.iloc[-1].date()
    results = run_once(database_path=path, run_date=today, fetcher=lambda *a, **kw: quotes)
    assert results[0].status == "成功"
    assert results[0].action == evaluate_entry(exported[0], quotes).action
    assert MODELS[key]["name"] in format_report(results, run_date=today)


@pytest.mark.parametrize("key", MODELS)
def test_etf_backtest_page(key, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import market_data

    def fetch(symbol, *args, **kwargs):
        assert symbol == "510300" and kwargs["instrument_type"] == "etf"
        return prices(100 + 4 * np.sin(np.arange(240) / 12))

    monkeypatch.setattr(market_data, "fetch_a_share_history", fetch)
    app = AppTest.from_file("app.py", default_timeout=15).run()
    app.selectbox[0].set_value(key)
    app.selectbox[1].set_value("etf").run()
    next(b for b in app.button if b.label == "运行回测").click().run()
    assert not app.exception and not app.error
    assert len(app.metric) == 7
    assert any("收盘判断" in info.value for info in app.info)
    daily = next(f.value for f in app.dataframe if "模拟成交价" in f.value)
    assert {"跟踪退出线", "触发原因", "ATR14"}.issubset(daily)


def test_models_share_quotes_only_within_one_report(tmp_path):
    path = tmp_path / "research.db"
    replace_watchlist([dict(symbol="600519", strategy_id=k) for k in MODELS], path)
    frame = prices(np.linspace(50, 70, 200))
    day = frame.date.iloc[-1].date()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(args)
        return frame

    for expected in (1, 2):
        results = run_once(database_path=path, run_date=day, fetcher=fetch)
        assert len(calls) == expected
        assert len(results) == 3 and all(item.status == "成功" for item in results)


def test_new_strategy_can_be_selected_in_watchlist(tmp_path, monkeypatch):
    import watchlist_store
    from streamlit.testing.v1 import AppTest

    path = tmp_path / "watch.db"
    monkeypatch.setattr(watchlist_store, "DATABASE_PATH", path)
    replace_watchlist([], path)
    app = AppTest.from_string(
        "from watchlist_ui import render_watchlist_page\nrender_watchlist_page()"
    ).run()
    app.selectbox(key="strategy_new").set_value("squeeze_breakout").run()
    app.text_input[0].set_value("600519")
    app.number_input(key="stop_atr_new").set_value(2.5)
    next(b for b in app.button if b.label == "保存配置").click().run()
    assert not app.exception and not app.error
    saved = export_watchlist(path)
    assert saved[0]["strategy_id"] == "squeeze_breakout"
    assert saved[0]["stop_atr"] == 2.5
