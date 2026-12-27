from __future__ import annotations

from dataclasses import replace
from datetime import date

import akshare as ak
import numpy as np
import pandas as pd

import daily_signal

from daily_signal import (
    SignalResult,
    evaluate_entry,
    format_report,
    run_once,
)


def sample_prices(rows: int = 80) -> pd.DataFrame:
    close = np.concatenate([np.linspace(10, 9, rows // 2), np.linspace(9, 15, rows // 2)])
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2026-04-17", periods=rows),
            "open": close,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": 100_000,
        }
    )


def sample_realtime_bar() -> pd.DataFrame:
    bar = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-08-06"),
                "open": 15.0,
                "high": 15.2,
                "low": 14.9,
                "close": 15.1,
                "volume": 100_000,
                "previous_close": 15.0,
                "quote_timestamp": pd.Timestamp("2026-08-06 15:01:12"),
            }
        ]
    )
    bar.attrs["source"] = "测试实时行情"
    return bar


def make_result(
    symbol: str, status: str, data_date: date | None, close: float = 10.0
) -> SignalResult:
    return SignalResult(
        symbol=symbol,
        name=symbol,
        strategy_id="ma_crossover",
        action="观望",
        close=close,
        reason="测试",
        status=status,
        data_date=data_date,
        source="测试源",
    )


def test_ma_signal_reports_current_holding_state():
    result = evaluate_entry(
        {
            "symbol": "588000",
            "name": "科创50ETF",
            "strategy_id": "ma_crossover",
            "short_window": 5,
            "long_window": 20,
            "fee_bps": 3.0,
        },
        sample_prices(),
    )

    assert result.action == "持有"
    assert "短期均线" in result.reason


def test_daily_signal_uses_realtime_quote_when_daily_data_is_stale(tmp_path):
    def stale_fetcher(*args, **kwargs):
        prices = sample_prices()
        prices.attrs["source"] = "测试源"
        prices.attrs["stale"] = True
        return prices

    results = run_once(
        database_path=tmp_path / "watchlist.db",
        run_date=date(2026, 8, 6),
        fetcher=stale_fetcher,
        realtime_fetcher=lambda *_: sample_realtime_bar(),
    )
    report = format_report(results, run_date=date(2026, 8, 6))

    assert results[0].status == "预估"
    assert results[0].data_date == date(2026, 8, 6)
    assert results[0].source == "测试实时行情（按昨日复权系数换算）"
    assert results[0].realtime_at == pd.Timestamp("2026-08-06 15:01:12").to_pydatetime()
    assert results[0].action in {"持有", "观望", "策略买入信号", "策略卖出信号"}
    assert "https://9s5ky5xuwk4ohrjj5sdk8t.streamlit.app" in report


def test_daily_signal_passes_etf_type_to_data_gateway(tmp_path):
    received = set()

    def fetcher(*args, **kwargs):
        received.add(kwargs["instrument_type"])
        prices = sample_prices()
        prices.attrs["source"] = "测试源"
        prices.attrs["stale"] = True
        return prices

    run_once(
        database_path=tmp_path / "watchlist.db",
        run_date=date(2026, 8, 6),
        fetcher=fetcher,
        realtime_fetcher=lambda *_: sample_realtime_bar(),
    )
    assert received == {"stock", "etf"}


def test_daily_signal_uses_realtime_quote_when_official_daily_bar_is_missing(tmp_path):
    def daily_fetcher(*args, **kwargs):
        prices = sample_prices().iloc[:-1].copy()
        prices.attrs["source"] = "测试日线"
        prices.attrs["stale"] = False
        return prices

    results = run_once(
        database_path=tmp_path / "watchlist.db",
        run_date=date(2026, 8, 6),
        fetcher=daily_fetcher,
        realtime_fetcher=lambda *_: sample_realtime_bar(),
    )

    assert results[0].status == "预估"
    assert results[0].data_date == date(2026, 8, 6)
    assert results[0].source == "测试实时行情（按昨日复权系数换算）"
    assert "实时收盘行情预估" in format_report(results, run_date=date(2026, 8, 6))
    assert "实时价格时刻：2026-08-06 15:01:12" in format_report(results, run_date=date(2026, 8, 6))


def test_report_leads_with_the_symbols_that_changed_signal():
    results = [
        make_result("600309", "成功", date(2026, 9, 8)),
        make_result("000547", "成功", date(2026, 9, 8)),
    ]
    results[0] = replace(results[0], action="策略买入信号")
    results[1] = replace(results[1], action="策略卖出信号")

    report = format_report(results, run_date=date(2026, 9, 8))

    assert report.index("今日信号变化") < report.index("600309（600309）· 双均线趋势")
    assert "600309（600309）策略买入信号" in report
    assert "000547（000547）策略卖出信号" in report


def test_report_says_so_when_nothing_changed():
    results = [make_result("600309", "成功", date(2026, 9, 8))]

    assert "今日信号变化：无买入或卖出。" in format_report(results, run_date=date(2026, 9, 8))


def test_report_highlights_data_errors():
    results = [make_result("600309", "等待数据", None)]

    assert "另有 1 项数据异常，请查看明细。" in format_report(results, run_date=date(2026, 9, 8))


def test_report_summarises_how_many_symbols_are_provisional():
    today = date(2026, 9, 8)
    results = [
        make_result("600309", "预估", today),
        make_result("600879", "成功", today),
    ]

    assert "1/2 个标的当日正式日线未更新" in format_report(results, run_date=date(2026, 9, 8))


def test_report_separates_confirmed_estimated_and_stale_changes():
    day = date(2026, 9, 8)
    old = date(2026, 9, 3)
    rows = [
        replace(make_result(code, status, quoted), action="策略买入信号")
        for code, status, quoted in [
            ("A", "成功", day), ("B", "预估", day), ("C", "成功", old),
            ("D", "缓存数据", day), ("E", "上一交易日", old), ("F", "预估", old),
        ]
    ]
    rows.append(make_result("G", "等待数据", None))
    report = format_report(rows, run_date=day)
    assert "今日信号变化：A（A）策略买入信号〔双均线趋势〕\n" in report
    assert "预估变化（待确认）：B（B）策略买入信号〔双均线趋势〕\n" in report
    assert "正式日线已确认 1/7" in report
    assert "另有 4 项仅有旧日线" in report
    assert "另有 1 项数据异常" in report
    assert report.count("待确认（未计入今日变化）") == 4


def test_old_data_does_not_trigger_a_new_alert(tmp_path):
    def offline(*args):
        raise OSError("offline")

    results = run_once(
        database_path=tmp_path / "watchlist.db",
        run_date=date(2026, 9, 8),
        fetcher=lambda *args, **kwargs: sample_prices(),
        realtime_fetcher=offline,
    )
    assert results and all(r.status == "旧日线" and r.action == "待确认" for r in results)
    report = format_report(results, run_date=date(2026, 9, 8))
    assert "暂无当日正式数据" in report
    assert "无买入或卖出" not in report


def test_calendar_refreshes_across_year_and_reuses_covered_cache(tmp_path, monkeypatch):
    path = tmp_path / "calendar.csv"
    monkeypatch.setattr(daily_signal, "CALENDAR_CACHE", path)
    path.write_text("trade_date\n2026-12-31\n")
    calls = []

    def refresh():
        calls.append(True)
        return pd.DataFrame({"trade_date": ["2026-12-31", "2027-01-11", "2027-01-13"]})

    monkeypatch.setattr(ak, "tool_trade_date_hist_sina", refresh)
    assert daily_signal.is_trading_day(date(2027, 1, 11))
    assert not daily_signal.is_trading_day(date(2027, 1, 12))
    assert len(calls) == 1
    assert "2027-01-11" in path.read_text()


def test_out_of_range_calendar_cannot_silently_skip_weekdays(tmp_path, monkeypatch):
    path = tmp_path / "calendar.csv"
    monkeypatch.setattr(daily_signal, "CALENDAR_CACHE", path)
    path.write_text("trade_date\n2026-12-31\n")
    for stale in [[], ["bad"], ["2026-12-31"]]:
        monkeypatch.setattr(ak, "tool_trade_date_hist_sina", lambda: pd.DataFrame({"trade_date": stale}))
        assert daily_signal.is_trading_day(date(2027, 1, 11))
        assert not daily_signal.is_trading_day(date(2027, 1, 10))
    assert "2026-12-31" in path.read_text()


def test_expired_covered_calendar_survives_provider_failure(tmp_path, monkeypatch):
    import os

    path = tmp_path / "calendar.csv"
    monkeypatch.setattr(daily_signal, "CALENDAR_CACHE", path)
    path.write_text("trade_date\n2027-01-11\n2027-01-13\n")
    os.utime(path, (1000000000, 1000000000))
    calls = []

    def offline():
        calls.append(True)
        raise OSError("offline")

    monkeypatch.setattr(ak, "tool_trade_date_hist_sina", offline)
    assert not daily_signal.is_trading_day(date(2027, 1, 12))
    assert len(calls) == 1


def test_calendar_fallback_visible_in_report(monkeypatch, capsys):
    monkeypatch.setattr(daily_signal, "_session_status", lambda day: (True, True))
    monkeypatch.setattr(daily_signal, "_sync_watchlist", lambda: None)
    monkeypatch.setattr(daily_signal, "run_once", lambda **kwargs: [])
    daily_signal.main()
    output = capsys.readouterr().out
    assert "暂按周一至周五判断" in output
    assert "当前没有启用" in output
