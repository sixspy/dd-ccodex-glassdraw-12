from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, get_connection


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def append_entry(
    conn: sqlite3.Connection,
    entry_type: str,
    *,
    sample_tube_no: str | None = None,
    slot_code: str | None = None,
    run_id: int | None = None,
    actor: str = "",
    ref_no: str | None = None,
    detail: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> int:
    """在调用方已开启的事务连接上追加一条编年（seq 单调递增）。"""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM chronicle_entries").fetchone()
    seq = int(row["s"]) if isinstance(row, sqlite3.Row) else int(row[0])
    cur = conn.execute(
        "INSERT INTO chronicle_entries"
        " (seq, entry_type, sample_tube_no, slot_code, run_id, actor, ref_no, detail_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (
            seq,
            entry_type,
            sample_tube_no,
            slot_code,
            run_id,
            actor,
            ref_no,
            json.dumps(detail, ensure_ascii=False) if detail is not None else None,
            created_at or _utc_now(),
        ),
    )
    return int(cur.lastrowid)


def log_entry(entry_type: str, **kwargs: Any) -> int:
    """独立事务写一条编年（用于事务回滚后仍需留存的拒绝尝试等审计事件）。"""
    conn = get_connection()
    try:
        entry_id = append_entry(conn, entry_type, **kwargs)
        conn.commit()
        return entry_id
    finally:
        conn.close()


def list_entries(
    sample_tube_no: str | None = None,
    entry_type: str | None = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = "SELECT * FROM chronicle_entries WHERE 1=1"
        params: list[Any] = []
        if sample_tube_no:
            sql += " AND sample_tube_no = ?"
            params.append(sample_tube_no)
        if entry_type:
            sql += " AND entry_type = ?"
            params.append(entry_type)
        sql += " ORDER BY seq ASC, id ASC LIMIT ?"
        params.append(limit)
        return fetch_all(conn, sql, tuple(params))
    finally:
        conn.close()
