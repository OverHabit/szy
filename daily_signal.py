"""Create a report for WorkBuddy from the locally managed watchlist.

The script only prints the report. It contains no mail credentials and never
places an order; WorkBuddy is responsible for scheduling and mail delivery.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import pandas as pd

from market_data import fetch_a_share_history, fetch_realtime_daily_bar
from quant_core import (
    explain_research_signal, run_ma_crossover, run_research_strategy, run_volume_breakout,
)
from research_models import MODELS
from watchlist_store import DATABASE_PATH, list_watchlist


APP_URL = "https://9s5ky5xuwk4ohrjj5sdk8t.streamlit.app"
STRATEGY_NAMES = {"ma_crossover": "双均线趋势", "volume_breakout": "放量突破"}
STRATEGY_NAMES.update({key: model["name"] for key, model in MODELS.items()})
SHANGHAI = ZoneInfo("Asia/Shanghai")

ACTION_CHANGES = {"策略买入信号", "策略卖出信号"}
CALENDAR_CACHE = Path(__file__).resolve().parent / ".cache" / "trade_calendar.csv"
SYNC_LOG = Path(__file__).resolve().parent / ".data" / "sync.log"
EXIT_SKIP = 10


@dataclass(frozen=True)
class SignalResult:
    symbol: str
    name: str
    strategy_id: str
    action: str
    close: float | None
    reason: str
    status: str
    data_date: date | None
    source: str | None
    realtime_at: datetime | None = None


def evaluate_entry(entry: dict[str, Any], prices: pd.DataFrame) -> SignalResult:
    """Evaluate today's and yesterday's strategy state without future data."""
    if entry["strategy_id"] == "ma_crossover":
        result, _, _ = run_ma_crossover(
            prices,
            short_window=int(entry["short_window"]),
            long_window=int(entry["long_window"]),
            fee_bps=float(entry["fee_bps"]),
        )
        current_signal = int(result["signal"].iloc[-1])
        reason = (
            f"短期均线 {result['ma_short'].iloc[-1]:.2f} "
            f"{'高于' if current_signal else '不高于'} "
            f"长期均线 {result['ma_long'].iloc[-1]:.2f}。"
        )
    elif entry["strategy_id"] == "volume_breakout":
        result, _, _ = run_volume_breakout(
            prices,
            breakout_window=int(entry["breakout_window"]),
            volume_window=int(entry["volume_window"]),
            volume_multiple=float(entry["volume_multiple"]),
            exit_window=int(entry["exit_window"]),
            fee_bps=float(entry["fee_bps"]),
        )
        current_signal = int(result["signal"].iloc[-1])
        if bool(result["entry_signal"].iloc[-1]):
            reason = (
                f"收盘突破 {int(entry['breakout_window'])} 日高点，"
                f"量比 {result['volume_ratio'].iloc[-1]:.2f}。"
            )
        elif bool(result["exit_signal"].iloc[-1]):
            reason = (
                f"收盘跌破 {int(entry['exit_window'])} 日退出均线 "
                f"{result['exit_ma'].iloc[-1]:.2f}。"
            )
        else:
            reason = "未出现新的突破或退出条件。"
    elif entry["strategy_id"] in MODELS:
        result, _, _ = run_research_strategy(
            prices, entry["strategy_id"], stop_atr=float(entry.get("stop_atr", 3)),
            fee_bps=float(entry["fee_bps"]),
        )
        current_signal = int(result["signal"].iloc[-1])
        reason = explain_research_signal(entry["strategy_id"], result)
    else:
        raise ValueError("不支持的策略")

    previous_signal = int(result["signal"].iloc[-2])
    action = {
        (0, 1): "策略买入信号",
        (1, 0): "策略卖出信号",
        (1, 1): "持有",
        (0, 0): "观望",
    }[(previous_signal, current_signal)]
    return SignalResult(
        symbol=str(entry.get("symbol", "")),
        name=str(entry.get("name", "")),
        strategy_id=str(entry["strategy_id"]),
        action=action,
        close=float(result["close"].iloc[-1]),
        reason=reason,
        status="成功",
        data_date=pd.Timestamp(result["date"].iloc[-1]).date(),
        source=None,
    )


def run_once(
    *,
    database_path=DATABASE_PATH,
    run_date: date | None = None,
    fetcher: Callable[..., pd.DataFrame] = fetch_a_share_history,
    realtime_fetcher: Callable[[str, date, str], pd.DataFrame] = fetch_realtime_daily_bar,
) -> list[SignalResult]:
    """Fetch and evaluate each enabled configuration once.

    Formal daily bars always win. If today's bar is delayed, use a post-close
    real-time quote as a clearly labelled provisional bar.
    """
    today = run_date or datetime.now(SHANGHAI).date()
    start = today - timedelta(days=550)
    # Each strategy on a symbol should see the same quotes in this report.
    # The two caches disappear after run_once and never span trading sessions.
    fetcher = lru_cache(maxsize=32)(fetcher)
    realtime_fetcher = lru_cache(maxsize=32)(realtime_fetcher)
    results: list[SignalResult] = []
    for entry in list_watchlist(database_path, enabled_only=True):
        latest_date: date | None = None
        source: str | None = None
        try:
            prices = fetcher(
                entry["symbol"],
                start,
                today,
                entry["adjust"],
                instrument_type=entry["instrument_type"],
                require_date=today,
            )
            latest_date = pd.Timestamp(prices["date"].iloc[-1]).date()
            source = str(prices.attrs.get("source", "未知数据源"))
            if not bool(prices.attrs.get("stale", False)) and latest_date == today:
                evaluated = evaluate_entry(entry, prices)
                results.append(replace(evaluated, source=source, data_date=latest_date))
                continue

            try:
                realtime = realtime_fetcher(
                    entry["symbol"], today, entry["instrument_type"]
                )
                provisional, provisional_source = _with_realtime_bar(
                    entry, prices, realtime, today, start, fetcher
                )
                evaluated = evaluate_entry(entry, provisional)
                results.append(
                    replace(
                        evaluated,
                        status="预估",
                        data_date=today,
                        source=provisional_source,
                        realtime_at=_realtime_timestamp(realtime),
                        reason=f"{evaluated.reason} 当日正式日线尚未更新，按实时收盘行情预估，待正式日线确认。",
                    )
                )
            except Exception as realtime_error:
                evaluated = evaluate_entry(entry, prices)
                status = "旧日线" if latest_date < today else "缓存数据"
                suffix = (
                    f"正式当日日线和实时行情均未可用，按 {latest_date:%Y-%m-%d} 日线计算。"
                    if latest_date < today
                    else "本次未取得新的正式日线或实时行情，按本地缓存日线计算。"
                )
                results.append(
                    replace(
                        evaluated,
                        status=status,
                        action="待确认",
                        source=source,
                        data_date=latest_date,
                        reason=f"{suffix} 该日结果为{evaluated.action}，仅供核对。{evaluated.reason} 实时行情错误：{type(realtime_error).__name__}。",
                    )
                )
        except Exception as exc:
            results.append(
                SignalResult(
                    symbol=str(entry["symbol"]),
                    name=str(entry["name"]),
                    strategy_id=str(entry["strategy_id"]),
                    action="数据尚未更新",
                    close=None,
                    reason=f"正式日线尚未可用，实时预估也无法确认：{exc}",
                    status="等待数据",
                    data_date=latest_date,
                    source=source,
                )
            )
    return results


def _realtime_timestamp(realtime: pd.DataFrame) -> datetime | None:
    if "quote_timestamp" not in realtime.columns or realtime.empty:
        return None
    timestamp = pd.to_datetime(realtime["quote_timestamp"].iloc[-1], errors="coerce")
    return None if pd.isna(timestamp) else timestamp.to_pydatetime()


def _with_realtime_bar(
    entry: dict[str, Any],
    prices: pd.DataFrame,
    realtime: pd.DataFrame,
    today: date,
    start: date,
    fetcher: Callable[..., pd.DataFrame],
) -> tuple[pd.DataFrame, str]:
    base = prices.loc[pd.to_datetime(prices["date"]).dt.date < today].copy()
    if base.empty:
        raise ValueError("缺少昨日及以前的日线，无法计算实时预估")
    source = str(realtime.attrs.get("source", "实时行情"))
    provisional = realtime.copy()
    if entry["adjust"]:
        previous_quote = pd.to_numeric(
            provisional.get("previous_close", pd.Series(dtype=float)), errors="coerce"
        )
        if not previous_quote.empty and float(previous_quote.iloc[0]) > 0:
            previous_raw_close = float(previous_quote.iloc[0])
        else:
            raw = fetcher(
                entry["symbol"], start, today, "", instrument_type=entry["instrument_type"]
            )
            previous_date = pd.Timestamp(base["date"].iloc[-1]).date()
            raw_previous = raw.loc[pd.to_datetime(raw["date"]).dt.date == previous_date]
            if raw_previous.empty or float(raw_previous["close"].iloc[-1]) <= 0:
                raise ValueError("无法取得与复权日线对应的昨日原始价格")
            previous_raw_close = float(raw_previous["close"].iloc[-1])
        factor = float(base["close"].iloc[-1]) / previous_raw_close
        for column in ["open", "high", "low", "close"]:
            provisional[column] *= factor
        source += "（按昨日复权系数换算）"
    return pd.concat([base, provisional], ignore_index=True), source


def _covers(days: set[date], day: date) -> bool:
    return bool(days) and min(days) <= day <= max(days)


def load_trade_calendar(day: date | None = None) -> set[date] | None:
    """Refresh when out of range or a week old. Never infer a holiday beyond coverage."""
    now = datetime.now(SHANGHAI)
    day = day or now.date()
    cached: set[date] = set()
    try:
        cached = _calendar_from(pd.read_csv(CALENDAR_CACHE)["trade_date"])
        modified = datetime.fromtimestamp(CALENDAR_CACHE.stat().st_mtime, SHANGHAI)
        # Filesystem timestamps can round slightly ahead of the process clock.
        age = datetime.now(SHANGHAI) - modified
        if _covers(cached, day) and -timedelta(minutes=1) <= age < timedelta(days=7):
            return cached
    except (OSError, ValueError, KeyError):
        pass

    try:
        import akshare as ak

        frame = ak.tool_trade_date_hist_sina()
        fresh = _calendar_from(frame["trade_date"])
    except Exception:
        fresh = set()
    if not _covers(fresh, day):
        return cached if _covers(cached, day) else None
    try:
        CALENDAR_CACHE.parent.mkdir(parents=True, exist_ok=True)
        frame.to_csv(CALENDAR_CACHE, index=False)
    except OSError:
        pass
    return fresh


def _calendar_from(values: Iterable[Any]) -> set[date]:
    days: set[date] = set()
    for value in values:
        try:
            days.add(datetime.strptime(str(value)[:10], "%Y-%m-%d").date())
        except ValueError:
            continue
    return days


def _session_status(day: date) -> tuple[bool, bool]:
    """Return (run report, used weekday fallback)."""
    calendar = load_trade_calendar(day)
    if calendar is None:
        return day.weekday() < 5, True
    return day in calendar, False


def is_trading_day(day: date) -> bool:
    return _session_status(day)[0]


def format_report(results: list[SignalResult], *, run_date: date | None = None) -> str:
    now = datetime.now(SHANGHAI)
    today = run_date or now.date()
    lines = ["A股收盘策略信号", f"信号日期：{today:%Y-%m-%d}", f"运行时间：{now:%Y-%m-%d %H:%M}", ""]
    confirmed = [r for r in results if r.status == "成功" and r.data_date == today]
    provisional = [r for r in results if r.status == "预估" and r.data_date == today]
    failed = sum(r.status == "等待数据" for r in results)
    delayed = len(results) - len(confirmed) - len(provisional) - failed

    def changes(group: list[SignalResult]) -> str:
        return "；".join(
            f"{r.name or r.symbol}（{r.symbol}）{r.action}〔{STRATEGY_NAMES[r.strategy_id]}〕"
            for r in group if r.action in ACTION_CHANGES
        )

    if results:
        summary = changes(confirmed)
        if not confirmed:
            summary = "暂无当日正式数据，无法确认。"
        elif not summary:
            summary = "无买入或卖出。" if len(confirmed) == len(results) else "已确认的标的无买入或卖出。"
        lines.append(f"今日信号变化：{summary}")
        lines.append(f"正式日线已确认 {len(confirmed)}/{len(results)} 项。")
        if provisional:
            lines.append(
                f"预估变化（待确认）：{changes(provisional) or '无买入或卖出。'}"
            )
            lines.append(
                f"数据口径：{len(provisional)}/{len(results)} 个标的当日正式日线未更新，"
                "按实时收盘价预估，已在下方逐条标注。"
            )
        if delayed:
            lines.append(f"另有 {delayed} 项仅有旧日线、缓存或日期不符，未计入今日变化。")
        if failed:
            lines.append(f"另有 {failed} 项数据异常，请查看明细。")
        lines.append("")
    else:
        lines.append("当前没有启用的自选配置。请先在本机网页的“自选信号”页面添加。")

    for result in results:
        name = result.name or result.symbol
        if result.status == "等待数据":
            signal = "等待数据"
        elif result.data_date != today or result.status not in {"成功", "预估"}:
            signal = "待确认（未计入今日变化）"
        elif result.status == "预估":
            signal = f"{result.action}（预估，待确认）"
        else:
            signal = result.action
        lines.extend(
            [
                f"{name}（{result.symbol}）· {STRATEGY_NAMES[result.strategy_id]}",
                f"信号：{signal}",
            ]
        )
        if result.data_date:
            lines.append(f"数据日期：{result.data_date:%Y-%m-%d} · 数据源：{result.source}")
        if result.realtime_at:
            lines.append(f"实时价格时刻：{result.realtime_at:%Y-%m-%d %H:%M:%S}")
        if result.status == "预估" and result.data_date == today:
            lines.append("数据口径：15:00 后实时收盘行情预估，待正式日线确认。")
        elif result.status in {"上一交易日", "旧日线"}:
            lines.append("数据口径：正式当日日线尚未更新，仅展示历史结果。")
        elif result.status == "缓存数据":
            lines.append("数据口径：本次未取得新的正式日线，按本地缓存日线计算。")
        if result.close is not None:
            lines.append(f"参考收盘价：{result.close:.3f}")
        lines.extend([f"原因：{result.reason}", ""])
    lines.extend(
        [
            f"查看或调整配置：{APP_URL}",
            "",
            "仅为策略信号，需人工确认；不自动下单，历史回测不代表未来表现。",
        ]
    )
    return "\n".join(lines)


def _sync_watchlist() -> None:
    """跑盘前先和云端对一次清单。

    刻意不打印到 stdout/stderr：run_daily_signal.sh 用 `2>&1 | tee` 落盘，
    任何多余输出都会污染报告正文，进而被原样发进邮件。结果只写 .data/sync.log。
    """
    from watchlist_sync import describe, ensure_synced

    result = ensure_synced()
    try:
        SYNC_LOG.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        with SYNC_LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {describe(result)}\n")
    except OSError:
        pass


def main() -> None:
    today = datetime.now(SHANGHAI).date()
    should_run, fallback = _session_status(today)
    if fallback:
        print("交易日历未覆盖今天，暂按周一至周五判断，请核对节假日安排。")
    if not should_run:
        print(f"A股收盘策略信号\n运行时间：{datetime.now(SHANGHAI):%Y-%m-%d %H:%M}\n")
        print(f"今日（{today:%Y-%m-%d}）为非交易日，未生成信号。")
        raise SystemExit(EXIT_SKIP)

    _sync_watchlist()
    print(format_report(run_once(run_date=today), run_date=today))


if __name__ == "__main__":
    main()
