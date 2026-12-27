from __future__ import annotations

from datetime import date, time as clock_time
from pathlib import Path
import time
from typing import Callable, Iterable

import akshare as ak
import pandas as pd
import requests
from akshare.utils import demjson


CACHE_DIR = Path(__file__).resolve().parent / ".cache" / "market_data"

COLUMN_MAP = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "amount",
    "换手率": "turnover_rate",
}

HistoryProvider = Callable[[str, date, date, str], pd.DataFrame]
MinuteProvider = Callable[[str, date], pd.DataFrame]
RealtimeProvider = Callable[[str, date], pd.DataFrame]


def fetch_a_share_universe() -> pd.DataFrame:
    raw = pd.DataFrame()
    last_error: Exception | None = None
    sources = [ak.stock_info_a_code_name, ak.stock_zh_a_spot_em]
    for source in sources:
        for attempt in range(2):
            try:
                raw = source()
                if not raw.empty:
                    break
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(0.5)
        if not raw.empty:
            break

    if raw.empty:
        raise ConnectionError(
            "股票名称列表暂时无法连接，请稍后重试或直接输入 6 位股票代码"
        ) from last_error

    code_column = "code" if "code" in raw.columns else "代码"
    name_column = "name" if "name" in raw.columns else "名称"
    if code_column not in raw.columns or name_column not in raw.columns:
        raise ValueError("AKShare 返回的 A 股代码表字段异常")

    universe = raw[[code_column, name_column]].copy()
    universe.columns = ["code", "name"]
    universe["code"] = universe["code"].astype(str).str.zfill(6)
    universe["name"] = universe["name"].astype(str).str.strip()
    return universe.drop_duplicates(subset=["code"]).reset_index(drop=True)


def resolve_a_share(
    query: str, universe: pd.DataFrame | None = None
) -> tuple[str, str]:
    query = query.strip()
    if not query:
        raise ValueError("请输入股票代码或名称")

    if query.isdigit():
        if len(query) != 6:
            raise ValueError("股票代码应为 6 位数字，例如 600519")
        if universe is None:
            return query, query

        stocks = universe.copy()
        stocks["code"] = stocks["code"].astype(str).str.zfill(6)
        stocks["name"] = stocks["name"].astype(str).str.strip()
        matches = stocks[stocks["code"] == query]
        if matches.empty:
            raise ValueError(f"未找到股票代码 {query}")
        row = matches.iloc[0]
        return str(row["code"]), str(row["name"])

    stocks = fetch_a_share_universe() if universe is None else universe.copy()
    stocks["code"] = stocks["code"].astype(str).str.zfill(6)
    stocks["name"] = stocks["name"].astype(str).str.strip()

    exact = stocks[stocks["name"].str.casefold() == query.casefold()]
    if len(exact) == 1:
        row = exact.iloc[0]
        return str(row["code"]), str(row["name"])
    if len(exact) > 1:
        choices = "、".join(
            f"{row['name']}（{row['code']}）" for _, row in exact.head(5).iterrows()
        )
        raise ValueError(f"存在多个同名股票，请改用代码：{choices}")

    fuzzy = stocks[
        stocks["name"].str.contains(query, case=False, regex=False, na=False)
    ]
    if fuzzy.empty:
        raise ValueError(f"未找到名称为“{query}”的 A 股")

    suggestions = "、".join(
        f"{row['name']}（{row['code']}）" for _, row in fuzzy.head(5).iterrows()
    )
    raise ValueError(f"请输入完整股票名称。你可能想找：{suggestions}")


def fetch_a_share_history(
    symbol: str,
    start_date: date,
    end_date: date,
    adjust: str = "qfq",
    *,
    instrument_type: str = "stock",
    require_date: date | None = None,
    cache_dir: Path | None = None,
    providers: Iterable[tuple[str, HistoryProvider]] | None = None,
) -> pd.DataFrame:
    """Fetch daily history for a stock or exchange-traded fund.

    ``stock`` uses the existing A-share provider chain. ``etf`` uses the
    separate ETF endpoints exposed by AKShare; ETF codes cannot be queried
    reliably through the A-share endpoints.

    When ``require_date`` is given, a provider whose newest bar is older than
    that date does not stop the search: the remaining providers are tried too
    and the freshest result wins. Right after the close some providers publish
    the same-day bar minutes earlier than others, so the first provider to
    answer is not always the one that already has today's bar.
    """
    symbol = symbol.strip()
    if len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("股票代码应为 6 位数字，例如 600519")
    if start_date >= end_date:
        raise ValueError("开始日期必须早于结束日期")
    if instrument_type not in {"stock", "etf"}:
        raise ValueError("标的类型必须为 stock 或 etf")

    target_cache_dir = CACHE_DIR if cache_dir is None else Path(cache_dir)
    cached = _read_history_cache(target_cache_dir, symbol, adjust, instrument_type)
    active_providers = (
        list(providers)
        if providers is not None
        else _default_history_providers(instrument_type)
    )
    failures: list[str] = []
    freshest: pd.DataFrame | None = None

    for source_name, provider in active_providers:
        for attempt in range(2):
            try:
                raw = provider(symbol, start_date, end_date, adjust)
                data = _normalise_history(raw)
                if data.empty:
                    raise ValueError("未返回有效行情")

                merged = _merge_history(cached, data)
                _write_history_cache(
                    target_cache_dir, symbol, adjust, instrument_type, merged
                )
                result = _filter_history(data, start_date, end_date)
                if result.empty:
                    raise ValueError("指定日期范围内没有交易数据")
                result.attrs["source"] = source_name
                result.attrs["stale"] = False
                if require_date is None:
                    return result
                latest = pd.Timestamp(result["date"].max()).date()
                if latest >= require_date:
                    return result
                if freshest is None or latest > pd.Timestamp(
                    freshest["date"].max()
                ).date():
                    freshest = result
                break
            except Exception as exc:
                if attempt == 1:
                    failures.append(f"{source_name}: {type(exc).__name__}")
                else:
                    time.sleep(0.5)

    if freshest is not None:
        return freshest

    cached_result = _filter_history(cached, start_date, end_date)
    if not cached_result.empty:
        latest = cached_result["date"].max().strftime("%Y-%m-%d")
        cached_result.attrs["source"] = f"本地缓存（更新至 {latest}）"
        cached_result.attrs["stale"] = True
        return cached_result

    details = "；".join(failures) if failures else "没有可用数据源"
    raise ConnectionError(
        f"所有免费行情源均暂时不可用（{details}）。请稍后重试"
    )


def fetch_provisional_daily_bar(
    symbol: str,
    session_date: date,
    instrument_type: str,
    *,
    providers: Iterable[tuple[str, MinuteProvider]] | None = None,
) -> pd.DataFrame:
    """Build one provisional daily bar from same-day one-minute data.

    The bar is only returned when the provider includes the 15:00 close. It
    is deliberately not cached because the official daily bar remains the
    source of record once it becomes available.
    """
    symbol = symbol.strip()
    if len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("股票或 ETF 代码必须为 6 位数字")
    if instrument_type not in {"stock", "etf"}:
        raise ValueError("标的类型必须为 stock 或 etf")

    active_providers = (
        list(providers)
        if providers is not None
        else _default_minute_providers(instrument_type)
    )
    failures: list[str] = []
    for source_name, provider in active_providers:
        try:
            minutes = _normalise_minute_history(provider(symbol, session_date))
            bar = _aggregate_minutes_to_daily(minutes, session_date)
            bar.attrs["source"] = source_name
            return bar
        except Exception as exc:
            failures.append(f"{source_name}: {type(exc).__name__}")
    details = "；".join(failures) if failures else "没有可用分钟数据源"
    raise ConnectionError(f"无法取得包含 15:00 收盘的分钟行情（{details}）")


def fetch_realtime_daily_bar(
    symbol: str,
    session_date: date,
    instrument_type: str,
    *,
    providers: Iterable[tuple[str, RealtimeProvider]] | None = None,
) -> pd.DataFrame:
    """Return a same-day provisional bar built from a post-close live quote.

    It is not written to the daily cache.  Official daily data remains the
    source of record, while this quote keeps a closing signal timely when
    distributors have not yet updated their historical daily endpoint.
    """
    symbol = symbol.strip()
    if len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("股票或 ETF 代码必须为 6 位数字")
    if instrument_type not in {"stock", "etf"}:
        raise ValueError("标的类型必须为 stock 或 etf")

    active_providers = (
        list(providers)
        if providers is not None
        else _default_realtime_providers(instrument_type)
    )
    failures: list[str] = []
    for source_name, provider in active_providers:
        try:
            bar = _normalise_history(provider(symbol, session_date))
            bar = bar.loc[pd.to_datetime(bar["date"]).dt.date == session_date].copy()
            if bar.empty:
                raise ValueError("实时行情不包含当天收盘数据")
            bar.attrs["source"] = source_name
            return bar.reset_index(drop=True)
        except Exception as exc:
            failures.append(f"{source_name}: {type(exc).__name__}")
    details = "；".join(failures) if failures else "没有可用实时行情源"
    raise ConnectionError(f"无法取得当日实时收盘行情（{details}）")


def _default_history_providers(
    instrument_type: str = "stock",
) -> list[tuple[str, HistoryProvider]]:
    if instrument_type == "etf":
        return [
            ("腾讯证券 ETF", _fetch_etf_history_tencent),
            ("东方财富 ETF", _fetch_etf_history_eastmoney),
            ("新浪财经 ETF（不复权）", _fetch_etf_history_sina),
        ]
    return [
        ("东方财富", _fetch_history_eastmoney),
        ("腾讯证券", _fetch_history_tencent),
        ("新浪财经", _fetch_history_sina),
    ]


def _default_minute_providers(
    instrument_type: str,
) -> list[tuple[str, MinuteProvider]]:
    if instrument_type == "etf":
        return [("东方财富 ETF 分钟线", _fetch_etf_minute_eastmoney)]
    return [("东方财富 A 股分钟线", _fetch_stock_minute_eastmoney)]


def _default_realtime_providers(
    instrument_type: str,
) -> list[tuple[str, RealtimeProvider]]:
    if instrument_type == "etf":
        return [("腾讯证券 ETF 实时行情", _fetch_etf_realtime_tencent)]
    return [("腾讯证券 A 股实时行情", _fetch_stock_realtime_tencent)]


def _fetch_history_eastmoney(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    return ak.stock_zh_a_hist(
        symbol=symbol,
        period="daily",
        start_date=start_date.strftime("%Y%m%d"),
        end_date=end_date.strftime("%Y%m%d"),
        adjust=adjust,
    )


def _fetch_history_tencent(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    return ak.stock_zh_a_hist_tx(
        symbol=_market_symbol(symbol),
        start_date=start_date.strftime("%Y%m%d"),
        end_date=end_date.strftime("%Y%m%d"),
        adjust=adjust,
        timeout=15,
    )


def _fetch_history_sina(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    return ak.stock_zh_a_daily(
        symbol=_market_symbol(symbol),
        start_date=start_date.strftime("%Y%m%d"),
        end_date=end_date.strftime("%Y%m%d"),
        adjust=adjust,
    )


def _fetch_etf_history_eastmoney(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    return ak.fund_etf_hist_em(
        symbol=symbol,
        period="daily",
        start_date=start_date.strftime("%Y%m%d"),
        end_date=end_date.strftime("%Y%m%d"),
        adjust=adjust,
    )


def _fetch_etf_history_sina(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    del start_date, end_date, adjust
    return ak.fund_etf_hist_sina(symbol=_etf_market_symbol(symbol))


def _fetch_etf_history_tencent(
    symbol: str, start_date: date, end_date: date, adjust: str
) -> pd.DataFrame:
    """Fetch ETF K-lines from Tencent without AKShare's fixed-column assumption.

    Tencent occasionally omits turnover and amount for ETFs.  AKShare's stock
    wrapper then indexes missing columns and raises ``IndexError``, even though
    the essential date/OHLCV rows are present.  The strategy engine only needs
    those six fields, so parse them directly and leave optional fields aside.
    """
    return _tencent_bars(_etf_market_symbol(symbol), start_date, end_date, adjust)


def _tencent_bars(market_symbol, start_date, end_date, adjust, *, strict=False):
    records: list[list[object]] = []
    for year in range(start_date.year, end_date.year + 1):
        response = requests.get(
            "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
            params={
                "_var": f"kline_day{adjust}{year}",
                "param": f"{market_symbol},day,{year}-01-01,{year + 1}-12-31,640,{adjust}",
                "r": "0.8205512681390605",
            },
            timeout=15,
        )
        response.raise_for_status()
        raw = response.text
        payload_start = raw.find("={")
        if payload_start < 0:
            raise ValueError("腾讯证券未返回可解析的 K 线数据")
        if strict:
            import json

            decoded = json.loads(raw[payload_start + 1 :].rstrip(";\r\n "))
        else:
            decoded = demjson.decode(raw[payload_start + 1 :])
        data = decoded["data"][market_symbol]
        if strict:
            rows = data.get(adjust + "day")
            if not rows and data.get("day"):
                raise ValueError("未提供后复权价格")
        else:
            rows = data.get("qfqday") or data.get("hfqday") or data.get("day")
        if not rows:
            continue
        records.extend(rows)

    if not records:
        return pd.DataFrame(columns=["date", "open", "close", "high", "low", "volume"])
    frame = pd.DataFrame(records)
    if frame.shape[1] < 6:
        raise ValueError("腾讯证券 K 线缺少 OHLCV 字段")
    frame = frame.iloc[:, :6].copy()
    frame.columns = ["date", "open", "close", "high", "low", "volume"]
    return frame


def _fetch_stock_realtime_tencent(symbol: str, session_date: date) -> pd.DataFrame:
    return _fetch_tencent_realtime_quote(
        _market_symbol(symbol), session_date, volume_multiplier=100.0
    )


def _fetch_etf_realtime_tencent(symbol: str, session_date: date) -> pd.DataFrame:
    return _fetch_tencent_realtime_quote(
        _etf_market_symbol(symbol), session_date, volume_multiplier=1.0
    )


def _fetch_tencent_realtime_quote(
    market_symbol: str, session_date: date, *, volume_multiplier: float
) -> pd.DataFrame:
    """Normalise Tencent's low-latency quote fields into one daily bar."""
    response = requests.get(
        f"https://qt.gtimg.cn/q={market_symbol}", timeout=15
    )
    response.raise_for_status()
    parts = response.text.split('"')
    if len(parts) < 2:
        raise ValueError("腾讯证券未返回可解析的实时行情")
    fields = parts[1].split("~")
    if len(fields) <= 34:
        raise ValueError("腾讯证券实时行情字段不完整")
    timestamp = pd.to_datetime(fields[30], format="%Y%m%d%H%M%S", errors="coerce")
    if pd.isna(timestamp) or timestamp.date() != session_date:
        raise ValueError("腾讯证券实时行情不是当前交易日")
    if timestamp.time() < clock_time(15, 0):
        raise ValueError("腾讯证券实时行情尚未达到收盘时点")
    values = {
        "date": pd.Timestamp(session_date),
        "quote_timestamp": timestamp,
        "open": float(fields[5]),
        "high": float(fields[33]),
        "low": float(fields[34]),
        "close": float(fields[3]),
        "volume": float(fields[6]) * volume_multiplier,
        "previous_close": float(fields[4]),
    }
    if min(values["open"], values["high"], values["low"], values["close"], values["volume"]) <= 0:
        raise ValueError("腾讯证券实时行情存在无效 OHLCV 值")
    return pd.DataFrame([values])


def _fetch_stock_minute_eastmoney(symbol: str, session_date: date) -> pd.DataFrame:
    start = f"{session_date:%Y-%m-%d} 09:30:00"
    end = f"{session_date:%Y-%m-%d} 15:05:00"
    return ak.stock_zh_a_hist_min_em(
        symbol=symbol,
        start_date=start,
        end_date=end,
        period="1",
        adjust="",
    )


def _fetch_etf_minute_eastmoney(symbol: str, session_date: date) -> pd.DataFrame:
    start = f"{session_date:%Y-%m-%d} 09:30:00"
    end = f"{session_date:%Y-%m-%d} 15:05:00"
    return ak.fund_etf_hist_min_em(
        symbol=symbol,
        start_date=start,
        end_date=end,
        period="1",
        adjust="",
    )


def _market_symbol(symbol: str) -> str:
    if symbol.startswith(("4", "8", "9")):
        return f"bj{symbol}"
    if symbol.startswith("6"):
        return f"sh{symbol}"
    return f"sz{symbol}"


def _etf_market_symbol(symbol: str) -> str:
    """Return the correct exchange prefix for mainland exchange-traded funds."""
    if symbol.startswith(("5", "6")):
        return f"sh{symbol}"
    return f"sz{symbol}"


def _normalise_history(raw: pd.DataFrame) -> pd.DataFrame:
    if raw.empty:
        return pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume"]
        )

    data = raw.rename(columns=COLUMN_MAP).copy()
    needed = ["date", "open", "high", "low", "close", "volume"]
    missing = set(needed).difference(data.columns)
    if missing:
        raise ValueError(f"AKShare 返回字段异常: {', '.join(sorted(missing))}")

    data["date"] = pd.to_datetime(data["date"])
    for column in ["open", "high", "low", "close", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    return (
        data.dropna(subset=needed)
        .drop_duplicates(subset=["date"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )


def _normalise_minute_history(raw: pd.DataFrame) -> pd.DataFrame:
    if raw.empty:
        raise ValueError("未返回分钟行情")
    data = raw.rename(columns={**COLUMN_MAP, "时间": "timestamp"}).copy()
    needed = ["timestamp", "open", "high", "low", "close", "volume"]
    missing = set(needed).difference(data.columns)
    if missing:
        raise ValueError(f"分钟行情缺少字段: {', '.join(sorted(missing))}")
    data["timestamp"] = pd.to_datetime(data["timestamp"])
    for column in ["open", "high", "low", "close", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    return data.dropna(subset=needed).sort_values("timestamp").reset_index(drop=True)


def _aggregate_minutes_to_daily(minutes: pd.DataFrame, session_date: date) -> pd.DataFrame:
    session = minutes.loc[minutes["timestamp"].dt.date == session_date].copy()
    if session.empty:
        raise ValueError("分钟行情不包含当天数据")
    session = session.sort_values("timestamp").reset_index(drop=True)
    if session["timestamp"].iloc[-1].time() < clock_time(15, 0):
        raise ValueError("分钟行情尚未包含 15:00 收盘数据")
    opening = session.loc[session["open"] > 0, "open"]
    open_price = float(opening.iloc[0]) if not opening.empty else float(session["close"].iloc[0])
    return pd.DataFrame(
        [
            {
                "date": pd.Timestamp(session_date),
                "open": open_price,
                "high": float(session["high"].max()),
                "low": float(session["low"].min()),
                "close": float(session["close"].iloc[-1]),
                "volume": float(session["volume"].sum()),
            }
        ]
    )


def _cache_path(
    cache_dir: Path, symbol: str, adjust: str, instrument_type: str = "stock"
) -> Path:
    adjust_name = adjust or "raw"
    return cache_dir / f"{instrument_type}_{symbol}_{adjust_name}.csv"


def _read_history_cache(
    cache_dir: Path, symbol: str, adjust: str, instrument_type: str = "stock"
) -> pd.DataFrame:
    path = _cache_path(cache_dir, symbol, adjust, instrument_type)
    if not path.exists():
        return pd.DataFrame()
    try:
        return _normalise_history(pd.read_csv(path))
    except Exception:
        return pd.DataFrame()


def _write_history_cache(
    cache_dir: Path,
    symbol: str,
    adjust: str,
    instrument_type: str,
    data: pd.DataFrame,
) -> None:
    if data.empty:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = _cache_path(cache_dir, symbol, adjust, instrument_type)
        temporary = path.with_suffix(".tmp")
        data.to_csv(temporary, index=False, encoding="utf-8")
        temporary.replace(path)
    except OSError:
        return


def _merge_history(cached: pd.DataFrame, fresh: pd.DataFrame) -> pd.DataFrame:
    if cached.empty:
        return fresh.copy()
    return (
        pd.concat([cached, fresh], ignore_index=True)
        .drop_duplicates(subset=["date"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )


def _filter_history(
    data: pd.DataFrame, start_date: date, end_date: date
) -> pd.DataFrame:
    if data.empty or "date" not in data.columns:
        return pd.DataFrame()
    start = pd.Timestamp(start_date)
    end = pd.Timestamp(end_date)
    return data.loc[data["date"].between(start, end)].reset_index(drop=True)


def read_selection_files(price_file, report_file):
    """Read the two local CSVs without dropping zeroes from security codes."""
    text_fields = {"symbol": str, "sector": str, "accession_number": str}
    return tuple(
        pd.read_csv(
            f,
            dtype=text_fields,
            encoding="utf-8-sig",
            keep_default_na=False,
            na_values=[""],
        )
        for f in (price_file, report_file)
    )


def fetch_replay_prices(symbol: str, start: date, end: date, *, benchmark=False):
    """Fresh post-adjusted quotes from a single provider, with no on-disk cache."""
    market = (_etf_market_symbol if benchmark else _market_symbol)(symbol)
    fallback = _fetch_etf_history_eastmoney if benchmark else _fetch_history_eastmoney
    failures = []
    for source, load in (
        ("腾讯证券", lambda: _tencent_bars(market, start, end, "hfq", strict=True)),
        ("东方财富", lambda: fallback(symbol, start, end, "hfq")),
    ):
        try:
            x = _filter_history(_normalise_history(load()), start, end)
            x = x[x.volume > 0].copy()
            if x.empty or (end - x.date.max().date()).days > 14:
                raise ValueError("缺少区间末行情")
            if benchmark and (
                (x.date.min().date() - start).days > 14
                or x.date.diff().dt.days.max() > 15
            ):
                raise ValueError("基准行情有长时间断档")
            if (x[["open", "close"]] <= 0).any().any():
                raise ValueError("存在无效价格")
            x = x[["date", "open", "close"]].assign(
                symbol=symbol,
                sector="ETF" if benchmark else "未分行业",
                price_source=source,
            )
            return x
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
            OSError,
        ) as exc:
            failures.append(f"{source} {type(exc).__name__}")
    raise ValueError(
        f"{symbol} 后复权行情不可用（{'、'.join(failures)}），请核对代码和日期后重试。"
    )
