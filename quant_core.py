from __future__ import annotations

from dataclasses import dataclass, field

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

    result["breakout_high"] = result["close"].rolling(breakout_window).max().shift(1)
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
    price_data: pd.DataFrame,
    strategy_id: str,
    *,
    stop_atr: float = 3.0,
    fee_bps: float = 3.0,
) -> tuple[pd.DataFrame, BacktestMetrics, pd.DataFrame]:
    """Evaluate one OHLC model at the close and fill only at the next open."""
    if strategy_id not in MODELS:
        raise ValueError("未知研究策略")
    if not np.isfinite(stop_atr) or not 0.5 <= stop_atr <= 10:
        raise ValueError("跟踪退出倍数须在 0.5 至 10 之间")
    data = _prepare_price_data(price_data)
    warmup = {"regression_momentum": 120, "band_recovery": 140, "squeeze_breakout": 85}[
        strategy_id
    ]
    if len(data) < warmup + 1:
        raise ValueError(
            f"请扩大日期范围，至少需要 {warmup + 1} 根日线（含 {warmup} 根指标预热）"
        )
    for col in ("high", "low"):
        data[col] = pd.to_numeric(data[col], errors="coerce").astype(float)
    high, low, close = data.high, data.low, data.close
    if (
        not np.isfinite(data[["high", "low"]]).all().all()
        or (low <= 0).any()
        or (high < np.maximum(data.open, close)).any()
        or (low > np.minimum(data.open, close)).any()
    ):
        raise ValueError("最高价或最低价异常，无法计算真实波幅")
    prev = close.shift()
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(
        axis=1
    )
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
    r2 = np.divide(
        slope * covariance, variance, out=np.zeros_like(slope), where=variance > 1e-18
    )
    data["slope_pct"] = np.r_[np.full(59, np.nan), 100 * slope]
    data["r2"] = np.r_[np.full(59, np.nan), r2.clip(0, 1)]
    data["fit"] = np.r_[np.full(59, np.nan), np.exp(mean + 29.5 * slope)]
    data["entry_signal"] = (
        (data.slope_pct > 0) & (data.r2 >= 0.55) & (close > data.trend)
    )
    data["exit_reason"] = np.select(
        [data.slope_pct <= 0, data.r2 < 0.25, close < data.trend],
        ["回归斜率转为非正", "拟合优度降至 0.25 以下", "跌破 120 日线"],
        default="",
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
        data.rising
        & (close > data.trend)
        & (close.shift() < data.lower.shift())
        & (close >= data.lower)
        & (close < data.middle)
    )
    data["exit_reason"] = np.select(
        [close < data.trend, close >= data.middle],
        ["跌破 120 日线", "回到布林中轨"],
        default="",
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
        data.compressed
        & (data.width > data.width.shift())
        & (close > data.ceiling)
        & (data.strength >= 0.7)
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


def _hold_between_signals(entry_signal: pd.Series, exit_signal: pd.Series) -> pd.Series:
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
            records.append(
                {
                    "买入日期": entry.date,
                    "卖出日期": row.date,
                    "买入价": entry.fill_price,
                    "卖出价": row.fill_price,
                    "收益率": row.strategy_equity / start_equity - 1,
                    "状态": "已平仓",
                }
            )
            entry = None

    if entry is not None:
        records.append(
            {
                "买入日期": entry.date,
                "卖出日期": pd.NaT,
                "买入价": entry.fill_price,
                "卖出价": np.nan,
                "收益率": equity.iloc[-1] / start_equity - 1,
                "状态": "持仓中",
            }
        )

    columns = ["买入日期", "卖出日期", "买入价", "卖出价", "收益率", "状态"]
    return pd.DataFrame(records, columns=columns)


def _calculate_metrics(result: pd.DataFrame, trades: pd.DataFrame) -> BacktestMetrics:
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


@dataclass(frozen=True)
class SelectionResult:
    nav: pd.DataFrame
    metrics: pd.DataFrame
    rankings: pd.DataFrame
    trades: pd.DataFrame
    annual: pd.DataFrame
    gaps: pd.DataFrame
    events: pd.DataFrame = field(default_factory=pd.DataFrame)


SELECTION_NAMES = ("横截面动量", "动量＋质量", "有财报的动量", "同池等权")
PASSIVE_NAME = "同池买入持有"
FUND_FIELDS = ["assets", "profit", "cashflow", "liabilities"]


def _selection_events(p, benchmark):
    """Validate explicit exchange events. Missing quotes are never evidence of delisting."""
    if "event" not in p:
        if "cash_per_share" in p and p.cash_per_share.notna().any():
            raise ValueError("清偿金额需要配套的事件标记")
        return {}
    kind = p.event.fillna("").astype(str).str.strip()
    if not kind.isin(["", "suspend", "delist", "settle"]).all():
        raise ValueError("event 只支持 suspend、delist、settle 或留空")
    special = kind.ne("")
    amount = pd.to_numeric(
        p.get("cash_per_share", pd.Series(np.nan, index=p.index)), errors="raise"
    )
    if (
        (amount.notna() != kind.eq("settle")).any()
        or (amount.dropna() < 0).any()
        or np.isinf(amount).any()
    ):
        raise ValueError("仅 settle 需要非负、有限且与复权价格同口径的清偿金额")
    if not special.any():
        return {}
    if (
        p.loc[special, "symbol"].eq(benchmark).any()
        or p.loc[special, ["open", "close"]].notna().any().any()
    ):
        raise ValueError("特殊事件只能用于股票，事件日开收盘必须留空")
    if not {"event_source", "known_on"} <= set(p):
        raise ValueError("事件必须提供 event_source 和 known_on")
    announced = pd.to_datetime(
        p.loc[special, "known_on"], format="%Y-%m-%d", errors="raise"
    )
    if (
        announced.isna().any()
        or (announced > p.loc[special, "date"]).any()
        or p.loc[special, "event_source"]
        .fillna("")
        .astype(str)
        .str.strip()
        .eq("")
        .any()
    ):
        raise ValueError("事件来源不能为空，已知日期不能晚于事件日")
    # A terminal record ends the listing. There is no zero-value default.
    terminal = kind.isin(["delist", "settle"])
    for row in p[terminal].itertuples():
        if ((p.symbol == row.symbol) & (p.date > row.date)).any():
            raise ValueError(f"{row.symbol} 终止事件之后仍存在记录")
    if p.loc[~special, ["open", "close"]].isna().any().any():
        raise ValueError("普通行情的开盘和收盘价不能为空")
    result = {}
    for row, k, v in zip(p[special].itertuples(), kind[special], amount[special]):
        result.setdefault(row.date, {})[row.symbol] = (k, v, str(row.event_source))
    return result


def _selection_inputs(prices, reports, benchmark):
    p, f = prices.reset_index(drop=True), reports.copy()
    for table, dates, numbers, other in (
        (p, ["date"], ["open", "close"], ["sector"]),
        (f, ["period_end", "filed_at"], FUND_FIELDS, []),
    ):
        required = ["symbol", *dates, *numbers, *other]
        if set(required) - set(table):
            raise ValueError(f"数据缺列 {sorted(set(required) - set(table))}")
        for col in dates:
            table[col] = pd.to_datetime(table[col], format="%Y-%m-%d", errors="raise")
        if table[["symbol", *dates, *other]].isna().any().any():
            raise ValueError("代码、行业和日期不能为空")
        table["symbol"] = table.symbol.astype(str).str.strip()
        if not table.symbol.str.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*").all():
            raise ValueError("代码仅支持字母、数字与 . _ -")
        for col in numbers:
            table[col] = pd.to_numeric(table[col], errors="raise")
            if np.isinf(table[col]).any():
                raise ValueError("输入含无穷值")
        if table.duplicated(["symbol", *dates]).any():
            raise ValueError("代码与日期组合重复")
    events = _selection_events(p, benchmark)
    if (p[["open", "close"]] <= 0).any().any() or (
        not events and p[["open", "close"]].isna().any().any()
    ):
        raise ValueError("复权开收盘价必须为正数")
    if (f.period_end > f.filed_at).any():
        raise ValueError("披露日不能早于报告期")
    if benchmark not in set(p.symbol) or p.symbol.nunique() < 3:
        raise ValueError("缺少基准或候选股少于两只")
    if "eligible" not in p:
        p["eligible"] = 1
    if not p.eligible.isin([0, 1]).all():
        raise ValueError("入池标记 eligible 只能为 0 或 1")
    matrix = p.pivot(
        index="date", columns="symbol", values=["open", "close", "sector", "eligible"]
    ).sort_index()
    if matrix.close[benchmark].isna().any():
        raise ValueError("基准需覆盖股票池的每个交易日")
    return (
        matrix.open.astype(float),
        matrix.close.astype(float),
        matrix.sector.where(matrix.eligible.eq(1)),
        f.sort_values(["period_end", "filed_at"]),
        events,
    )


def _pick(scores, sectors, count, sector_max):
    # Stable ticker order resolves score ties independently of the CSV row order.
    ordered = scores.dropna().sort_index().sort_values(ascending=False, kind="stable")
    eligible = ordered.groupby(sectors, sort=False).cumcount() < sector_max
    return ordered[eligible].head(count).index


def quality_factors(data, recent=True):
    """Score comparable rows of one stock pool, using end-of-period assets."""
    x = data.copy()
    ok = (
        x[FUND_FIELDS].notna().all(axis=1)
        & x.assets.gt(0)
        & x.liabilities.ge(0)
        & recent
    )
    x["roa"] = x.profit / x.assets.where(ok)
    x["cash_roa"] = x.cashflow / x.assets.where(ok)
    x["debt"] = x.liabilities / x.assets.where(ok)
    x["quality"] = (
        x.roa.rank(pct=True) + x.cash_roa.rank(pct=True) + (-x.debt).rank(pct=True)
    ) / 3
    x["qualified"] = ok & x.profit.gt(0) & x.cashflow.gt(0)
    return x, ok


def _monthly_selection(
    day, momentum, sectors, reports, count, sector_max, quality_weight
):
    # A date without a time may represent an after-hours filing, so exclude the day itself.
    latest = reports[reports.filed_at < day].drop_duplicates("symbol", keep="last")
    x = latest.set_index("symbol").reindex(momentum.index).copy()
    x["sector"] = sectors
    x["momentum"] = momentum
    x, ok = quality_factors(x, (day - x.period_end).dt.days <= 550)
    x["momentum_rank"] = momentum.rank(ascending=False, method="min")
    x["combined"] = (
        (1 - quality_weight) * momentum.where(ok).rank(pct=True)
        + quality_weight * x.quality
    ).where(x.qualified)
    x["quality_status"] = np.select(
        [~ok, ~x.qualified],
        ["年报缺失、过期或无效", "利润或经营现金流非正"],
        default="通过",
    )
    scores = [momentum, x.combined, momentum.where(ok)]
    for name, score in zip(SELECTION_NAMES, scores):
        x[name] = np.where(
            x.index.isin(_pick(score, sectors, count, sector_max)), 1 / count, 0.0
        )
    x[SELECTION_NAMES[3]] = 1 / len(x)
    return x.assign(signal=day).rename_axis("symbol").reset_index()


def _simulate_selection(op, cl, targets, fee, name, *, events=None, event_log=None):
    """Trade at next open. Unfilled slots stay in cash, holdings drift between resets."""
    prices, marks = op.to_numpy(), cl.ffill(limit=1).to_numpy(copy=True)
    absent = cl.isna().to_numpy()
    units = np.zeros(op.shape[1])
    cash = 1.0
    nav = np.ones(len(op))
    stale = []
    trades = []
    events = events or {}
    event_log = event_log if event_log is not None else []
    settled = set()
    pending = None
    last = cl.ffill().to_numpy() if events else None
    for i in range(1, len(op)):
        day = op.index[i]
        prior = op.index[i - 1]
        if prior in targets:
            if pending is not None:
                event_log.append(
                    (day, name, "", "新信号替换待执行调仓", pending, 0.0, 0.0, "")
                )
            pending = prior
        suspended = set()
        for symbol, (kind, value, source) in events.get(day, {}).items():
            j = op.columns.get_loc(symbol)
            if kind == "suspend":
                suspended.add(j)
                marks[i, j] = last[i, j]
                if units[j] > 0:
                    event_log.append(
                        (day, name, symbol, "停牌沿用前收盘", pending, 0.0, 0.0, source)
                    )
                continue
            settled.add(j)
            if units[j] > 0:
                if kind == "delist":
                    raise ValueError(
                        f"{day.date()} {name} 持有 {symbol} 退市且清偿金额未确认，停止估值"
                    )
                amount = units[j] * value
                event_log.append(
                    (day, name, symbol, "现金清偿", pending, -units[j], amount, source)
                )
                cash += amount
                units[j] = 0.0
        if pending is not None:
            signal = pending
            weights = (
                targets[signal].reindex(op.columns, fill_value=0.0).to_numpy(copy=True)
            )
            for j in settled:
                if weights[j] > 0:
                    event_log.append(
                        (
                            day,
                            name,
                            op.columns[j],
                            "终止交易不买入",
                            signal,
                            0.0,
                            0.0,
                            "",
                        )
                    )
                    weights[j] = 0.0
            active = (weights > 0) | (units > 0)
            blocked = [j for j in sorted(suspended) if active[j]]
            missing = [
                op.columns[j]
                for j in np.flatnonzero(active & ~np.isfinite(prices[i]))
                if j not in suspended
            ]
            if missing:
                raise ValueError(
                    f"{day.date()} {name} {'、'.join(missing)} 待交易股票缺开盘价，停止模拟"
                )
            for j in blocked:
                symbol = op.columns[j]
                event_log.append(
                    (
                        day,
                        name,
                        symbol,
                        "停牌整组延后",
                        signal,
                        0.0,
                        0.0,
                        events[day][symbol][2],
                    )
                )
        if pending is not None and not blocked:
            if signal != prior:
                event_log.append((day, name, "", "延后调仓执行", signal, 0.0, 0.0, ""))
            pending = None
            quotes = np.where(active, prices[i], 1.0)
            old = units * quotes
            gross = cash + old.sum()
            # Pay fees from NAV before allocating the desired post-cost percentages.
            net = gross
            for _ in range(10):
                net = gross - fee * np.abs(weights * net - old).sum()
            delta = weights * net - old
            cash = net * (1 - weights.sum())
            units = weights * net / quotes
            for j in np.flatnonzero(np.abs(delta) > gross * 1e-12):
                trades.append(
                    (
                        name,
                        signal,
                        op.index[i],
                        op.columns[j],
                        quotes[j],
                        delta[j],
                        abs(delta[j]) * fee,
                        weights[j],
                    )
                )
        held = units > 0
        for j in np.flatnonzero(held & absent[i]):
            if j not in suspended:
                stale.append((name, op.index[i], op.columns[j]))
        if not np.isfinite(marks[i, held]).all():
            failed = op.columns[held & ~np.isfinite(marks[i])]
            raise ValueError(
                f"{day.date()} {name} {'、'.join(failed)} 持仓缺收盘价，停止模拟"
            )
        nav[i] = cash + units[held] @ marks[i, held]
    return nav, trades, stale


def run_selection(
    prices: pd.DataFrame,
    reports: pd.DataFrame,
    benchmark="SPY",
    start="2016-07-01",
    end=None,
    count=10,
    sector_max=3,
    quality_weight=0.4,
    fee_bps=10.0,
    *,
    compare_hold=False,
) -> SelectionResult:
    """Compare long-only portfolios from the first executable month-end in the interval."""
    if not (
        isinstance(count, int)
        and count >= 1
        and isinstance(sector_max, int)
        and sector_max >= 1
        and 0 <= quality_weight <= 1
        and 0 <= fee_bps <= 100
    ):
        raise ValueError("持股数、行业上限、质量权重或费率无效")
    opens, closes, sectors, filings, events = _selection_inputs(
        prices, reports, benchmark
    )
    stop = pd.Timestamp(end) if end is not None else closes.index[-1]
    closes = closes.loc[:stop]
    if closes.empty or pd.Timestamp(start) >= closes.index[-1]:
        raise ValueError("回测区间无可用交易日")
    stocks = closes.drop(columns=benchmark)
    dates = stocks.index
    # The trailing month may be incomplete. A following bar confirms the boundary.
    ends = np.flatnonzero(dates[:-1].to_period("M") != dates[1:].to_period("M"))
    returns = stocks.pct_change(fill_method=None)
    rankings, targets = [], {k: {} for k in SELECTION_NAMES}
    for j in range(13, len(ends)):
        lo, hi, i = ends[j - 13], ends[j - 1], ends[j]
        day = dates[i]
        if day < pd.Timestamp(start):
            continue
        window = returns.iloc[lo + 1 : hi + 1]
        vol = window.std() * np.sqrt(252)
        ratio = (stocks.iloc[hi] / stocks.iloc[lo] - 1) / vol.where(vol > 1e-10)
        eligible = (
            stocks.iloc[i].notna()
            & sectors.loc[day].notna()
            & (window.count() >= max(200, 0.98 * len(window)))
        )
        momentum = ratio[eligible].dropna()
        if momentum.empty:
            raise ValueError(f"{day.date()} 无满足动量历史要求的候选股")
        x = _monthly_selection(
            day, momentum, sectors.loc[day], filings, count, sector_max, quality_weight
        )
        rankings.append(x.assign(execution=dates[i + 1]))
        by_symbol = x.set_index("symbol")
        for name, schedule in targets.items():
            schedule[day] = by_symbol[name]
    if not rankings:
        raise ValueError("无可执行月末，需要至少 14 个历史月末和下月首个交易日")
    ranks = pd.concat(rankings, ignore_index=True)
    if ranks.quality.notna().sum() == 0:
        raise ValueError("区间内没有可用年报，请检查股票代码、财报字段和披露日期")
    idx = dates[dates >= ranks.signal.min()]
    op, cl = opens.loc[idx, stocks.columns], stocks.loc[idx]
    nav = pd.DataFrame(index=idx)
    records, stale, event_log = [], [], []
    if compare_hold:
        # Same first eligible universe, next-open price and entry cost as monthly equal weight.
        first = idx[0]
        targets[PASSIVE_NAME] = {first: targets[SELECTION_NAMES[3]][first]}
    for name, weights in targets.items():
        nav[name], fills, gaps = _simulate_selection(
            op, cl, weights, fee_bps / 10000, name, events=events, event_log=event_log
        )
        records.extend(fills)
        stale.extend(gaps)
    nav["基准"] = closes.loc[idx, benchmark] / closes.at[idx[0], benchmark]
    trades = pd.DataFrame(
        records,
        columns=[
            "portfolio",
            "signal",
            "date",
            "symbol",
            "price",
            "amount",
            "fee",
            "target",
        ],
    )
    years = (idx[-1] - idx[0]).days / 365.2425
    daily = nav.pct_change().iloc[1:]
    annual = nav.groupby(nav.index.year).tail(1).pct_change()
    annual.iloc[0] = nav.groupby(nav.index.year).tail(1).iloc[0] - 1
    annual.index = annual.index.year
    metrics = pd.DataFrame(
        {
            "累计收益": nav.iloc[-1] - 1,
            "年化收益": nav.iloc[-1] ** (1 / years) - 1,
            "最大回撤": (nav / nav.cummax() - 1).min(),
            "年化波动": daily.std() * np.sqrt(252),
            "累计超额": nav.iloc[-1] - nav.iloc[-1]["基准"],
            "成交笔数": trades.groupby("portfolio")
            .size()
            .reindex(nav.columns, fill_value=0),
        }
    )
    gaps = pd.DataFrame(stale, columns=["portfolio", "date", "symbol"])
    log = pd.DataFrame(
        event_log,
        columns=[
            "date",
            "portfolio",
            "symbol",
            "action",
            "signal",
            "qty",
            "cash",
            "source",
        ],
    )
    return SelectionResult(nav, metrics, ranks, trades, annual, gaps, log)
