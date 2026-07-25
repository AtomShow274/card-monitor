"""
Хранилище: 500 ячеек сетки (10 столбцов x 50 строк), один SQLite-файл.
Включен режим WAL для максимальной скорости и отсутствия блокировок.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).parent / "monitor.db"

GRID_COLS = 10
GRID_ROWS = 50
TOTAL_SLOTS = GRID_COLS * GRID_ROWS  # 500


@contextmanager
def get_connection():
    # timeout=30.0 страхует от зависаний
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with get_connection() as conn:
        # КРИТИЧНО: Включаем WAL-режим (Write-Ahead Logging).
        # Позволяет сайту читать данные мгновенно, даже если парсер прямо сейчас их записывает!
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slots (
                slot_id      INTEGER PRIMARY KEY,
                marketplace  TEXT NOT NULL DEFAULT 'wb',
                article      TEXT,
                data_json    TEXT,
                status       TEXT NOT NULL DEFAULT 'empty',
                error        TEXT,
                updated_at   TEXT
            )
            """
        )
        existing = conn.execute("SELECT COUNT(*) FROM slots").fetchone()[0]
        if existing == 0:
            conn.executemany(
                "INSERT INTO slots (slot_id, marketplace, status) VALUES (?, 'wb', 'empty')",
                [(i,) for i in range(TOTAL_SLOTS)],
            )
        conn.commit()


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["data"] = json.loads(d["data_json"]) if d.get("data_json") else None
    del d["data_json"]
    return d


def get_all_slots() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM slots ORDER BY slot_id").fetchall()
    return [_row_to_dict(r) for r in rows]


def get_slot(slot_id: int) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM slots WHERE slot_id = ?", (slot_id,)).fetchone()
    return _row_to_dict(row) if row else None


def set_slot_article(slot_id: int, marketplace: str, article: Optional[str]) -> None:
    with get_connection() as conn:
        if article:
            conn.execute(
                """UPDATE slots SET marketplace = ?, article = ?, status = 'pending',
                   error = NULL WHERE slot_id = ?""",
                (marketplace, article, slot_id),
            )
        else:
            conn.execute(
                """UPDATE slots SET marketplace = ?, article = NULL, status = 'empty',
                   data_json = NULL, error = NULL, updated_at = NULL WHERE slot_id = ?""",
                (marketplace, slot_id),
            )
        conn.commit()


def save_slot_result(slot_id: int, data: dict) -> None:
    with get_connection() as conn:
        conn.execute(
            """UPDATE slots SET data_json = ?, status = 'ok', error = NULL,
               updated_at = ? WHERE slot_id = ?""",
            (json.dumps(data, ensure_ascii=False), _now(), slot_id),
        )
        conn.commit()


def save_slot_error(slot_id: int, error: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """UPDATE slots SET status = 'error', error = ?, updated_at = ?
               WHERE slot_id = ?""",
            (error, _now(), slot_id),
        )
        conn.commit()


def save_slot_refresh_failed(slot_id: int, error: str) -> None:
    with get_connection() as conn:
        # Всегда ставим status = 'error', чтобы планировщик не долбил битые артикулы вечно
        conn.execute(
            """UPDATE slots SET status = 'error', error = ?, updated_at = ? 
               WHERE slot_id = ?""",
            (error, _now(), slot_id)
        )
        conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()