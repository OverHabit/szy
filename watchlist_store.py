"""Local persistence for the configurable signal watchlist.

The database deliberately lives outside version control. It is the source of
truth for the local Streamlit page, so users can change a stock or strategy
from the page without editing a configuration file.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Any

from research_models import MODELS


DATABASE_PATH = Path(__file__).resolve().parent / ".data" / "watchlist.db"
STRATEGY_IDS = {"ma_crossover", "volume_breakout", *MODELS}
INSTRUMENT_TYPES = {"stock", "etf"}

DEFAULT_PARAMETERS = {
    "adjust": "qfq",
    "short_window": 10,
    "long_window": 30,
    "breakout_window": 20,
    "volume_window": 20,
    "volume_multiple": 1.5,
    "exit_window": 10,
    "fee_bps": 3.0,
    "stop_atr": 3.0,
}

# These are intentionally versioned defaults so the local app and the public
# Streamlit deployment begin with the same personal research watchlist.
DEFAULT_WATCHLIST = (
    {"symbol": "000547", "name": "航天发展", "instrument_type": "stock"},
    {"symbol": "001283", "name": "豪鹏科技", "instrument_type": "stock"},
    {"symbol": "002050", "name": "三花智控", "instrument_type": "stock"},
    {"symbol": "002202", "name": "金风科技", "instrument_type": "stock"},
    {"symbol": "002270", "name": "华明装备", "instrument_type": "stock"},
    {"symbol": "588000", "name": "科创50ETF", "instrument_type": "etf"},
    {"symbol": "600029", "name": "南方航空", "instrument_type": "stock"},
    {"symbol": "600276", "name": "恒瑞医药", "instrument_type": "stock"},
    {"symbol": "600309", "name": "万华化学", "instrument_type": "stock"},
    {"symbol": "600879", "name": "航天电子", "instrument_type": "stock"},
    {"symbol": "603993", "name": "洛阳钼业", "instrument_type": "stock"},
)


def _connect(database_path: Path | str | None = None) -> sqlite3.Connection:
    path = DATABASE_PATH if database_path is None else Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def initialise_watchlist(database_path: Path | str | None = None) -> None:
    """Migrate local tables; seed defaults only when creating the watchlist."""
    with _connect(database_path) as connection:
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'watchlist_entries'"
        ).fetchone() is not None
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS watchlist_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                instrument_type TEXT NOT NULL DEFAULT 'stock',
                strategy_id TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                adjust TEXT NOT NULL DEFAULT 'qfq',
                short_window INTEGER NOT NULL DEFAULT 10,
                long_window INTEGER NOT NULL DEFAULT 30,
                breakout_window INTEGER NOT NULL DEFAULT 20,
                volume_window INTEGER NOT NULL DEFAULT 20,
                volume_multiple REAL NOT NULL DEFAULT 1.5,
                exit_window INTEGER NOT NULL DEFAULT 10,
                fee_bps REAL NOT NULL DEFAULT 3.0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(symbol, strategy_id)
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(watchlist_entries)").fetchall()
        }
        if "stop_atr" not in columns:
            connection.execute(
                "ALTER TABLE watchlist_entries ADD COLUMN stop_atr REAL NOT NULL DEFAULT 3.0"
            )
        if "instrument_type" not in columns:
            connection.execute(
                "ALTER TABLE watchlist_entries "
                "ADD COLUMN instrument_type TEXT NOT NULL DEFAULT 'stock'"
            )
        connection.execute(
            "UPDATE watchlist_entries SET instrument_type = 'etf' WHERE symbol = '588000'"
        )
        # An existing table, including an empty one, holds the user's choices.
        # Re-seeding it would undo deletions and changes to default symbols.
        if table_exists:
            return
        for default_entry in DEFAULT_WATCHLIST:
            existing = connection.execute(
                "SELECT 1 FROM watchlist_entries WHERE symbol = ? AND strategy_id = ?",
                (default_entry["symbol"], "ma_crossover"),
            ).fetchone()
            if existing is None:
                now = _now()
                connection.execute(
                    """
                    INSERT INTO watchlist_entries (
                        symbol, name, instrument_type, strategy_id, enabled, adjust, short_window,
                        long_window, breakout_window, volume_window, volume_multiple,
                        exit_window, stop_atr, fee_bps, created_at, updated_at
                    ) VALUES (
                        :symbol, :name, :instrument_type, 'ma_crossover', 1, :adjust,
                        :short_window, :long_window, :breakout_window, :volume_window,
                        :volume_multiple, :exit_window, :stop_atr, :fee_bps, :created_at, :updated_at
                    )
                    """,
                    {**DEFAULT_PARAMETERS, **default_entry, "created_at": now, "updated_at": now},
                )


def list_watchlist(
    database_path: Path | str | None = None, *, enabled_only: bool = False
) -> list[dict[str, Any]]:
    initialise_watchlist(database_path)
    query = "SELECT * FROM watchlist_entries"
    if enabled_only:
        query += " WHERE enabled = 1"
    query += " ORDER BY enabled DESC, symbol, strategy_id"
    with _connect(database_path) as connection:
        rows = connection.execute(query).fetchall()
    return [dict(row) for row in rows]


def save_watchlist_entry(
    entry: dict[str, Any], database_path: Path | str | None = None
) -> int:
    """Insert or update one symbol/strategy configuration after validation."""
    initialise_watchlist(database_path)
    values = _validated_entry(entry)
    now = _now()
    entry_id = entry.get("id")
    with _connect(database_path) as connection:
        if entry_id is None:
            cursor = connection.execute(
                """
                INSERT INTO watchlist_entries (
                    symbol, name, instrument_type, strategy_id, enabled, adjust, short_window,
                    long_window, breakout_window, volume_window, volume_multiple,
                    exit_window, stop_atr, fee_bps, created_at, updated_at
                ) VALUES (
                    :symbol, :name, :instrument_type, :strategy_id, :enabled, :adjust, :short_window,
                    :long_window, :breakout_window, :volume_window, :volume_multiple,
                    :exit_window, :stop_atr, :fee_bps, :created_at, :updated_at
                )
                """,
                {**values, "created_at": now, "updated_at": now},
            )
            return int(cursor.lastrowid)
        connection.execute(
            """
            UPDATE watchlist_entries SET
                symbol = :symbol, name = :name, instrument_type = :instrument_type,
                strategy_id = :strategy_id,
                enabled = :enabled, adjust = :adjust, short_window = :short_window,
                long_window = :long_window, breakout_window = :breakout_window,
                volume_window = :volume_window, volume_multiple = :volume_multiple,
                exit_window = :exit_window, stop_atr = :stop_atr, fee_bps = :fee_bps, updated_at = :updated_at
            WHERE id = :id
            """,
            {**values, "id": int(entry_id), "updated_at": now},
        )
    return int(entry_id)


def delete_watchlist_entry(
    entry_id: int, database_path: Path | str | None = None
) -> None:
    initialise_watchlist(database_path)
    with _connect(database_path) as connection:
        connection.execute("DELETE FROM watchlist_entries WHERE id = ?", (entry_id,))


def export_watchlist(database_path: Path | str | None = None) -> list[dict[str, Any]]:
    """导出全部配置（含已暂停项），用于跨端同步；不含本机自增 id。"""
    columns = (
        "symbol", "name", "instrument_type", "strategy_id", "enabled", "adjust",
        "short_window", "long_window", "breakout_window", "volume_window",
        "volume_multiple", "exit_window", "stop_atr", "fee_bps", "created_at", "updated_at",
    )
    return [{key: entry[key] for key in columns} for entry in list_watchlist(database_path)]


def replace_watchlist(
    entries: list[dict[str, Any]], database_path: Path | str | None = None
) -> int:
    """用远端清单整表替换本机配置，返回实际写入的条数。

    单条不合法只跳过该条，不放弃整批——否则一条脏数据会让本机清单永远同步失败。
    """
    initialise_watchlist(database_path)
    written = 0
    with _connect(database_path) as connection:
        connection.execute("DELETE FROM watchlist_entries")
        for raw in entries:
            try:
                values = _validated_entry(raw)
            except (ValueError, TypeError):
                continue
            now = _now()
            connection.execute(
                """
                INSERT INTO watchlist_entries (
                    symbol, name, instrument_type, strategy_id, enabled, adjust, short_window,
                    long_window, breakout_window, volume_window, volume_multiple,
                    exit_window, stop_atr, fee_bps, created_at, updated_at
                ) VALUES (
                    :symbol, :name, :instrument_type, :strategy_id, :enabled, :adjust, :short_window,
                    :long_window, :breakout_window, :volume_window, :volume_multiple,
                    :exit_window, :stop_atr, :fee_bps, :created_at, :updated_at
                )
                """,
                {
                    **values,
                    "created_at": str(raw.get("created_at") or now),
                    "updated_at": str(raw.get("updated_at") or now),
                },
            )
            written += 1
    return written


def get_setting(
    key: str, default: str | None = None, database_path: Path | str | None = None
) -> str | None:
    initialise_watchlist(database_path)
    with _connect(database_path) as connection:
        row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return default if row is None else str(row["value"])


def set_setting(key: str, value: str, database_path: Path | str | None = None) -> None:
    initialise_watchlist(database_path)
    with _connect(database_path) as connection:
        connection.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def _validated_entry(entry: dict[str, Any]) -> dict[str, Any]:
    symbol = str(entry.get("symbol", "")).strip()
    if len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("股票或 ETF 代码必须为 6 位数字，例如 588000")
    strategy_id = str(entry.get("strategy_id", ""))
    if strategy_id not in STRATEGY_IDS:
        raise ValueError("请选择支持的策略")
    values = {**DEFAULT_PARAMETERS, **entry}
    values["symbol"] = symbol
    values["name"] = str(values.get("name", "")).strip()
    values["instrument_type"] = str(values.get("instrument_type", "stock"))
    if values["instrument_type"] not in INSTRUMENT_TYPES:
        raise ValueError("请选择普通 A 股或 ETF")
    values["strategy_id"] = strategy_id
    values["enabled"] = int(bool(values.get("enabled", True)))
    values["adjust"] = str(values["adjust"])
    values["short_window"] = int(values["short_window"])
    values["long_window"] = int(values["long_window"])
    values["breakout_window"] = int(values["breakout_window"])
    values["volume_window"] = int(values["volume_window"])
    values["volume_multiple"] = float(values["volume_multiple"])
    values["exit_window"] = int(values["exit_window"])
    values["fee_bps"] = float(values["fee_bps"])
    if values["short_window"] < 2 or values["short_window"] >= values["long_window"]:
        raise ValueError("双均线的短期均线至少为 2 日且必须小于长期均线")
    if min(values["breakout_window"], values["volume_window"], values["exit_window"]) < 2:
        raise ValueError("放量突破的三个窗口均至少为 2 日")
    if values["volume_multiple"] <= 0:
        raise ValueError("放量倍数必须大于 0")
    values["stop_atr"] = float(values["stop_atr"])
    if not 0.5 <= values["stop_atr"] <= 10:
        raise ValueError("跟踪退出倍数须在 0.5 至 10 之间")
    if values["fee_bps"] < 0:
        raise ValueError("单边费用不能为负数")
    return {key: values[key] for key in (
        "symbol", "name", "instrument_type", "strategy_id", "enabled", "adjust", "short_window",
        "long_window", "breakout_window", "volume_window", "volume_multiple",
        "exit_window", "stop_atr", "fee_bps",
    )}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
