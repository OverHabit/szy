import numpy as np
import pandas as pd
import pytest

from quant_core import run_ma_crossover, run_volume_breakout


def sample_prices(rows: int = 80) -> pd.DataFrame:
    close = np.concatenate(
        [np.linspace(100, 90, rows // 2), np.linspace(90, 125, rows // 2)]
    )
    dates = pd.bdate_range("2024-01-02", periods=rows)
    return pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 100_000,
        }
    )


def test_ma_crossover_generates_delayed_position_and_metrics():
    result, metrics, trades = run_ma_crossover(
        sample_prices(), short_window=5, long_window=15, fee_bps=3
    )

    first_signal = result.index[result["signal"].diff() == 1][0]
    assert result.loc[first_signal, "position"] == 0
    assert result.loc[first_signal + 1, "position"] == 1
    assert metrics.trade_count == 1
    assert len(trades) == 1
    assert result["strategy_equity"].iloc[-1] > 1


def test_rejects_invalid_windows():
    try:
        run_ma_crossover(sample_prices(), short_window=20, long_window=10)
    except ValueError as exc:
        assert "短期均线" in str(exc)
    else:
        raise AssertionError("Expected ValueError")


def test_volume_breakout_uses_prior_high_and_prior_average_volume():
    prices = sample_prices(rows=30)
    prices["close"] = [10.0] * 20 + [11.0, 11.5, 12.0] + [9.0] * 7
    prices["open"] = prices["close"]
    prices["high"] = prices["close"] + 0.5
    prices["low"] = prices["close"] - 0.5
    prices["volume"] = [100] * 20 + [200] + [100] * 9

    result, _, _ = run_volume_breakout(
        prices,
        breakout_window=5,
        volume_window=5,
        volume_multiple=1.5,
        exit_window=3,
    )

    breakout_index = 20
    assert result.loc[breakout_index, "entry_signal"]
    assert result.loc[breakout_index, "position"] == 0
    assert result.loc[breakout_index + 1, "position"] == 1
    assert result.loc[breakout_index, "volume_ratio"] == 2.0
    assert result.loc[23, "signal"] == 0
    assert result.loc[24, "position"] == 0


def test_volume_breakout_rejects_nonpositive_volume_multiple():
    try:
        run_volume_breakout(sample_prices(), volume_multiple=0)
    except ValueError as exc:
        assert "放量倍数" in str(exc)
    else:
        raise AssertionError("Expected ValueError")


def gap_prices():
    close = [100] * 5 + [102, 110, 106, 104]
    opening = [100] * 6 + [108, 110, 105]
    return pd.DataFrame({
        "date": pd.bdate_range("2026-01-05", periods=9),
        "open": opening, "close": close,
        "high": np.maximum(opening, close), "low": np.minimum(opening, close),
        "volume": [100] * 5 + [200, 100, 100, 100],
    })


@pytest.mark.parametrize("bps", [0, 3, 50])
def test_gap_fill_prices_and_fees_reconcile(bps):
    data = gap_prices()
    result, metrics, trades = run_volume_breakout(data, 5, 5, 1.5, 2, bps)
    fee = bps / 10_000
    cost = 108 * (1 + fee)
    final = 105 * (1 - fee) / cost
    np.testing.assert_allclose(result.strategy_equity, [1] * 6 + [110 / cost, 106 / cost, final])
    assert result.trade.tolist() == [0] * 6 + [1, 0, -1]
    assert result.fill_price.dropna().tolist() == [108, 105]
    assert trades["买入日期"].item() == data.date.iloc[6]
    assert trades["卖出日期"].item() == data.date.iloc[8]
    assert trades["买入价"].item() == 108 and trades["卖出价"].item() == 105
    assert trades["收益率"].item() == pytest.approx(final - 1)
    assert metrics.total_return == pytest.approx(final - 1)
    assert metrics.max_drawdown == pytest.approx(105 * (1 - fee) / 110 - 1)
    assert metrics.win_rate == 0


def test_no_last_bar_fill_or_fictitious_sale():
    data = gap_prices()
    result, metrics, trades = run_volume_breakout(data.iloc[:6], 5, 5, 1.5, 2, 3)
    assert result.signal.iloc[-1] == 1 and trades.empty and metrics.total_return == 0
    for n in (7, 8):
        result, metrics, trades = run_volume_breakout(data.iloc[:n], 5, 5, 1.5, 2, 3)
        expected = data.close.iloc[n - 1] / (108 * 1.0003) - 1
        assert metrics.total_return == pytest.approx(expected)
        assert trades["收益率"].item() == pytest.approx(expected)
        assert trades["状态"].item() == "持仓中"
        assert pd.isna(trades["卖出日期"].item()) and pd.isna(trades["卖出价"].item())


def test_multiple_ma_trades_match_independent_cash_ledger():
    data = sample_prices(120)
    data["close"] = 100 + 5 * np.sin(np.arange(len(data)) / 3)
    data["open"] = data.close + np.cos(np.arange(len(data)))
    data["high"], data["low"] = data.close + 1, data.close - 1
    result, metrics, trades = run_ma_crossover(data, 3, 8, 10)
    cash, shares, target = 1.0, 0.0, 0
    for bar in result.itertuples():
        if target and not shares:
            shares, cash = cash / (bar.open * 1.001), 0
        elif not target and shares:
            cash, shares = shares * bar.open * 0.999, 0
        assert bar.strategy_equity == pytest.approx(cash + shares * bar.close)
        target = bar.signal
    assert len(trades) > 2
    assert (1 + trades["收益率"]).prod() == pytest.approx(1 + metrics.total_return)


@pytest.mark.parametrize("column,bad", [("open", 0), ("open", np.nan), ("close", np.inf)])
def test_bad_prices_cannot_create_fills(column, bad):
    data = gap_prices().astype({"open": float, "close": float})
    data.loc[6, column] = bad
    with pytest.raises(ValueError, match=column):
        run_ma_crossover(data, 2, 3)


def test_reject_duplicate_bar_and_negative_fee():
    data = gap_prices()
    with pytest.raises(ValueError, match="费用"):
        run_ma_crossover(data, 2, 3, -1)
    data.loc[1, "date"] = data.date.iloc[0]
    with pytest.raises(ValueError, match="日期"):
        run_ma_crossover(data, 2, 3)
