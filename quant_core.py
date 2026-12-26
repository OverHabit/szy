from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from research_models import MODELS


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


def run_research_strategy(
    price_data: pd.DataFrame, strategy_id: str, *, stop_atr: float = 3.0, fee_bps: float = 3.0,
) -> tuple[pd.DataFrame, BacktestMetrics, pd.DataFrame]:
    """Evaluate one OHLC model at the close and fill only at the next open."""
    if strategy_id not in MODELS:
        raise ValueError("未知研究策略")
    if not np.isfinite(stop_atr) or not 0.5 <= stop_atr <= 10:
        raise ValueError("跟踪退出倍数须在 0.5 至 10 之间")
    data = _prepare_price_data(price_data)
    warmup = {"regression_momentum": 120, "band_recovery": 140, "squeeze_breakout": 85}[strategy_id]
    if len(data) < warmup + 1:
        raise ValueError(f"请扩大日期范围，至少需要 {warmup + 1} 根日线（含 {warmup} 根指标预热）")
    for col in ("high", "low"):
        data[col] = pd.to_numeric(data[col], errors="coerce").astype(float)
    high, low, close = data.high, data.low, data.close
    if (not np.isfinite(data[["high", "low"]]).all().all() or (low <= 0).any()
            or (high < np.maximum(data.open, close)).any()
            or (low > np.minimum(data.open, close)).any()):
        raise ValueError("最高价或最低价异常，无法计算真实波幅")
    prev = close.shift()
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    data["atr"] = tr.rolling(14).mean()
    if strategy_id == "regression_momentum":
        _regression_rules(data)
    elif strategy_id == "band_recovery":
        _recovery_rules(data)
    else:
        _squeeze_rules(data)

    # At the close we know today's opening fill, but nothing about tomorrow.
    holding = False
    age = 0
    trail = np.nan
    earliest_entry = 0
    states = []
    for row in data.itertuples():
        line = np.nan
        event = ""
        if row.Index < warmup - 1:
            event = "指标预热"
        elif holding:
            age += 1
            line = max(trail, row.close - stop_atr * row.atr)
            trail = line
            if row.close <= line:
                event = "收盘触及跟踪退出线"
                if strategy_id == "regression_momentum":
                    earliest_entry = row.Index + 6
            elif row.exit_reason:
                event = row.exit_reason
            elif strategy_id == "band_recovery" and age >= 10:
                event = "持满 10 根日线"
            if event:
                holding = False
        elif row.Index < earliest_entry:
            event = "跟踪退出后冷静期"
        elif row.entry_signal and row.atr > 0:
            event = "入场条件成立"
            age = 0
            holding = True
            # Activate the initial line at the next opening fill.
            trail = row.close - stop_atr * row.atr
        states.append((int(holding), line, event))
    data[["signal", "trail", "event"]] = pd.DataFrame(states, index=data.index)
    data["exit_signal"] = data.signal.diff().eq(-1)
    data.attrs["warmup"] = warmup
    return _run_signal_backtest(data, fee_bps)


def _regression_rules(data: pd.DataFrame) -> None:
    close = data.close
    data["trend"] = close.rolling(120).mean()
    x = np.arange(60) - 29.5
    windows = np.lib.stride_tricks.sliding_window_view(np.log(close.to_numpy()), 60)
    mean = windows.mean(axis=1)
    centered = windows - mean[:, None]
    covariance = centered @ x
    slope = covariance / (x @ x)
    variance = np.square(centered).sum(axis=1)
    r2 = np.divide(slope * covariance, variance, out=np.zeros_like(slope), where=variance > 1e-18)
    data["slope_pct"] = np.r_[np.full(59, np.nan), 100 * slope]
    data["r2"] = np.r_[np.full(59, np.nan), r2.clip(0, 1)]
    data["fit"] = np.r_[np.full(59, np.nan), np.exp(mean + 29.5 * slope)]
    data["entry_signal"] = (data.slope_pct > 0) & (data.r2 >= 0.55) & (close > data.trend)
    data["exit_reason"] = np.select(
        [data.slope_pct <= 0, data.r2 < 0.25, close < data.trend],
        ["回归斜率转为非正", "拟合优度降至 0.25 以下", "跌破 120 日线"], default="",
    )


def _recovery_rules(data: pd.DataFrame) -> None:
    close = data.close
    data["trend"] = close.rolling(120).mean()
    data["rising"] = data.trend > data.trend.shift(20)
    data["middle"] = close.rolling(20).mean()
    std = close.rolling(20).std(ddof=0)
    data["lower"] = data.middle - 2 * std
    data["z"] = (close - data.middle) / std.replace(0, np.nan)
    data["entry_signal"] = (
        data.rising & (close > data.trend) & (close.shift() < data.lower.shift())
        & (close >= data.lower) & (close < data.middle)
    )
    data["exit_reason"] = np.select(
        [close < data.trend, close >= data.middle], ["跌破 120 日线", "回到布林中轨"], default="",
    )


def _squeeze_rules(data: pd.DataFrame) -> None:
    close = data.close
    band = close.rolling(20)
    data["width"] = 4 * band.std(ddof=0) / band.mean()
    threshold = data.width.shift().rolling(60).quantile(0.25)
    compressed = data.width <= threshold
    data["compressed"] = compressed.shift(1).rolling(5).max().eq(1)
    data["ceiling"] = data.high.shift().rolling(20).max()
    data["floor"] = data.low.shift().rolling(10).min()
    data["strength"] = (close - data.low) / (data.high - data.low).replace(0, np.nan)
    data["entry_signal"] = (
        data.compressed & (data.width > data.width.shift())
        & (close > data.ceiling) & (data.strength >= 0.7)
    )
    data["exit_reason"] = np.where(close < data.floor, "跌破前 10 日最低价", "")


def explain_research_signal(strategy_id: str, data: pd.DataFrame) -> str:
    row = data.iloc[-1]
    if strategy_id == "regression_momentum":
        detail = f"日对数斜率 {row.slope_pct:+.3f}%，R² {row.r2:.2f}，120 日线 {row.trend:.3f}"
    elif strategy_id == "band_recovery":
        trend = "上行" if row.rising else "未上行"
        detail = f"120 日线{trend}，下轨 {row.lower:.3f}，中轨 {row.middle:.3f}"
    else:
        squeeze = "有" if row.compressed else "无"
        strength = f"{row.strength:.0%}" if pd.notna(row.strength) else "无振幅"
        detail = f"前 5 日{squeeze}收缩，突破线 {row.ceiling:.3f}，收盘位置 {strength}"
    event = row.event or ("继续持有" if row.signal else "未满足入场条件")
    line = f"，跟踪退出线 {row.trail:.3f}" if pd.notna(row.trail) else ""
    return f"{event}。{detail}{line}。"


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
