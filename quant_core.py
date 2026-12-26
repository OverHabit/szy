from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


REQUIRED_COLUMNS = {"date", "open", "high", "low", "close", "volume"}


@dataclass(frozen=True)
class BacktestMetrics:
    total_return: float
    benchmark_return: float
    annual_return: float
    max_drawdown: float
    sharpe: float
    trade_count: int
    win_rate: float


def run_ma_crossover(
    price_data: pd.DataFrame,
    short_window: int = 10,
    long_window: int = 30,
    fee_bps: float = 3.0,
) -> tuple[pd.DataFrame, BacktestMetrics, pd.DataFrame]:
    """Run a long-only moving-average crossover backtest.

    Signals observed at today's close are executed for the next trading day.
    Trading fees are charged once whenever the position changes.
    """
    if short_window >= long_window:
        raise ValueError("短期均线必须小于长期均线")
    if short_window < 2:
        raise ValueError("短期均线至少为 2 日")
    result = _prepare_price_data(price_data)
    if len(result) <= long_window:
        raise ValueError(f"有效行情不足，至少需要 {long_window + 1} 个交易日")

    result["ma_short"] = result["close"].rolling(short_window).mean()
    result["ma_long"] = result["close"].rolling(long_window).mean()
    result["signal"] = (result["ma_short"] > result["ma_long"]).astype(int)
    return _run_signal_backtest(result, fee_bps)


def run_volume_breakout(
    price_data: pd.DataFrame,
    breakout_window: int = 20,
    volume_window: int = 20,
    volume_multiple: float = 1.5,
    exit_window: int = 10,
    fee_bps: float = 3.0,
) -> tuple[pd.DataFrame, BacktestMetrics, pd.DataFrame]:
    """Run a long-only price breakout strategy confirmed by volume.

    A buy signal needs today's close to exceed the previous breakout-window
    high and today's volume to exceed the previous average volume by the
    configured multiple. Positions close when the close falls below the exit
    moving average. All signals are applied on the next trading day.
    """
    if min(breakout_window, volume_window, exit_window) < 2:
        raise ValueError("价格窗口、成交量窗口和退出窗口均至少为 2 日")
    if volume_multiple <= 0:
        raise ValueError("放量倍数必须大于 0")

    result = _prepare_price_data(price_data)
    required_length = max(breakout_window, volume_window, exit_window)
    if len(result) <= required_length:
        raise ValueError(f"有效行情不足，至少需要 {required_length + 1} 个交易日")

    result["breakout_high"] = (
        result["close"].rolling(breakout_window).max().shift(1)
    )
    result["volume_ma"] = result["volume"].rolling(volume_window).mean().shift(1)
    result["volume_ratio"] = result["volume"] / result["volume_ma"]
    result["exit_ma"] = result["close"].rolling(exit_window).mean()
    result["entry_signal"] = (
        (result["close"] > result["breakout_high"])
        & (result["volume_ratio"] >= volume_multiple)
    ).fillna(False)
    result["exit_signal"] = (result["close"] < result["exit_ma"]).fillna(False)
    result["signal"] = _hold_between_signals(
        result["entry_signal"], result["exit_signal"]
    )
    return _run_signal_backtest(result, fee_bps)


def _prepare_price_data(price_data: pd.DataFrame) -> pd.DataFrame:
    missing = REQUIRED_COLUMNS.difference(price_data.columns)
    if missing:
        raise ValueError(f"行情数据缺少字段: {', '.join(sorted(missing))}")
    data = price_data.copy()
    data["date"] = pd.to_datetime(data["date"], errors="coerce").dt.normalize()
    if data["date"].isna().any() or data["date"].duplicated().any():
        raise ValueError("行情日期无效或重复")
    for column in ("open", "close"):
        values = pd.to_numeric(data[column], errors="coerce").astype(float)
        if not np.isfinite(values).all() or (values <= 0).any():
            raise ValueError(f"{column} 必须为正且有限，无法模拟成交")
        data[column] = values
    return data.sort_values("date").reset_index(drop=True)


def _hold_between_signals(
    entry_signal: pd.Series, exit_signal: pd.Series
) -> pd.Series:
    signal: list[int] = []
    holding = False
    for entry, exit_ in zip(entry_signal, exit_signal):
        if entry:
            holding = True
        elif exit_:
            holding = False
        signal.append(int(holding))
    return pd.Series(signal, index=entry_signal.index, dtype=int)


def _run_signal_backtest(
    result: pd.DataFrame, fee_bps: float
) -> tuple[pd.DataFrame, BacktestMetrics, pd.DataFrame]:
    """Fill at the next available open, then mark the portfolio at each close."""
    if not np.isfinite(fee_bps) or not 0 <= fee_bps < 10_000:
        raise ValueError("单边费用必须在 0（含）至 10000（不含）基点之间")
    fee = fee_bps / 10_000
    position = result["signal"].shift(1, fill_value=0).astype(int)
    previous = position.shift(1, fill_value=0)
    result["position"] = position
    result["trade"] = position - previous
    result["turnover"] = result["trade"].abs()
    result["fill_price"] = result["open"].where(result["trade"] != 0)

    # Only the outgoing position earns the overnight gap. The new position
    # earns the intraday move. Buy notional plus commission exhausts the cash.
    close = result["close"]
    prev_close = close.shift(1)
    gross = (close / prev_close).where(position == 1, 1.0)
    buying = result["trade"] == 1
    selling = result["trade"] == -1
    gross.loc[buying] = close[buying] / result.loc[buying, "open"] / (1 + fee)
    gross.loc[selling] = result.loc[selling, "open"] / prev_close[selling] * (1 - fee)
    result["asset_return"] = close.pct_change().fillna(0.0)
    result["strategy_return"] = gross - 1
    result["strategy_equity"] = gross.cumprod()
    result["benchmark_equity"] = close / close.iloc[0]
    result["equity_peak"] = result["strategy_equity"].cummax()
    result["drawdown"] = result["strategy_equity"] / result["equity_peak"] - 1

    trades = _build_trade_log(result)
    metrics = _calculate_metrics(result, trades)
    return result, metrics, trades


def _build_trade_log(result: pd.DataFrame) -> pd.DataFrame:
    """Use the same fills and net equity as the chart, including both fees."""
    records: list[dict[str, object]] = []
    equity = result["strategy_equity"]
    entry = None
    for row in result.loc[result["trade"] != 0].itertuples():
        if row.trade == 1:
            entry = row
            start_equity = equity.iloc[row.Index - 1]
        elif entry is not None:
            records.append({
                "买入日期": entry.date,
                "卖出日期": row.date,
                "买入价": entry.fill_price,
                "卖出价": row.fill_price,
                "收益率": row.strategy_equity / start_equity - 1,
                "状态": "已平仓",
            })
            entry = None

    if entry is not None:
        records.append({
            "买入日期": entry.date,
            "卖出日期": pd.NaT,
            "买入价": entry.fill_price,
            "卖出价": np.nan,
            "收益率": equity.iloc[-1] / start_equity - 1,
            "状态": "持仓中",
        })

    columns = ["买入日期", "卖出日期", "买入价", "卖出价", "收益率", "状态"]
    return pd.DataFrame(records, columns=columns)


def _calculate_metrics(
    result: pd.DataFrame, trades: pd.DataFrame
) -> BacktestMetrics:
    total_return = float(result["strategy_equity"].iloc[-1] - 1)
    benchmark_return = float(result["benchmark_equity"].iloc[-1] - 1)
    years = max(len(result) / 252, 1 / 252)
    annual_return = float((1 + total_return) ** (1 / years) - 1)
    max_drawdown = float(result["drawdown"].min())

    daily_std = float(result["strategy_return"].std(ddof=0))
    sharpe = (
        float(np.sqrt(252) * result["strategy_return"].mean() / daily_std)
        if daily_std > 0
        else 0.0
    )
    closed = trades[trades["状态"] == "已平仓"]
    win_rate = float((closed["收益率"] > 0).mean()) if not closed.empty else 0.0

    return BacktestMetrics(
        total_return=total_return,
        benchmark_return=benchmark_return,
        annual_return=annual_return,
        max_drawdown=max_drawdown,
        sharpe=sharpe,
        trade_count=len(trades),
        win_rate=win_rate,
    )
