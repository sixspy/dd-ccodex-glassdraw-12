from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.samples import service as samples_svc
from backend.stubs.registry import run_cut_checks


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_gauges(kiln_slot: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        if kiln_slot:
            return fetch_all(
                conn,
                "SELECT * FROM wall_gauges WHERE kiln_slot_code = ? ORDER BY id DESC",
                (kiln_slot,),
            )
        return fetch_all(conn, "SELECT * FROM wall_gauges ORDER BY id DESC LIMIT 200")
    finally:
        conn.close()


def record_gauge_reading(
    sample_tube_no: str,
    kiln_slot_code: str,
    measured_mm: float | None,
    gauge_ok: bool,
    inspector_id: int,
) -> dict[str, Any]:
    # 既有切口：测厚仪空读禁用估算壁厚顶替
    if not gauge_ok and measured_mm is not None:
        return {"ok": False, "reason": "测厚仪空读禁用估算壁厚顶替"}
    ctx = {
        "gauge_reading_ok": 1 if gauge_ok else 0,
        "kiln_mismatch": 0,
    }
    cuts = run_cut_checks("gauge_read", ctx)
    if any(c.get("block") for c in cuts):
        return {"ok": False, "cuts": cuts}

    # glassdraw-12：唯一绑定写路径。样管号与源窑外键同事务，跨窑错挂即回滚。
    result = samples_svc.bind_hang(
        sample_tube_no,
        kiln_slot_code,
        measured_mm=measured_mm,
        gauge_reading_ok=gauge_ok,
        inspector_id=inspector_id,
        actor=f"user:{inspector_id}",
        note="测厚联检登记",
    )
    if not result.get("ok"):
        mismatch_cuts = run_cut_checks(
            "gauge_read",
            {"gauge_reading_ok": 1 if gauge_ok else 0, "kiln_mismatch": 1},
        )
        return {
            "ok": False,
            "code": result.get("code"),
            "reason": result.get("reason") or "样管号跨窑错挂致错源检定",
            "true_slot_code": result.get("true_slot_code"),
            "attempted_slot_code": result.get("attempted_slot_code"),
            "cuts": mismatch_cuts,
        }
    return {"ok": True, "gauge": result["gauge"]}


def hang_sample(
    sample_tube_no: str,
    kiln_slot_code: str,
    *,
    measured_mm: float | None = None,
    gauge_reading_ok: bool = True,
    inspector_id: int | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """测厚联检页「样管窑位」保存入口，复用同一条绑定写路径。"""
    return samples_svc.bind_hang(
        sample_tube_no,
        kiln_slot_code,
        measured_mm=measured_mm,
        gauge_reading_ok=gauge_reading_ok,
        inspector_id=inspector_id,
        actor=actor,
        note="联检页样管窑位挂接",
    )


def mark_sample_returned(gauge_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        conn.execute("UPDATE wall_gauges SET sample_returned = 1 WHERE id = ?", (gauge_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def joint_inspection_summary() -> dict[str, Any]:
    conn = get_connection()
    try:
        pending = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0")
        bad = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE gauge_reading_ok = 0")
        avg = fetch_one(
            conn,
            "SELECT AVG(measured_mm) AS a FROM wall_gauges WHERE measured_mm IS NOT NULL",
        )
        slot_pending = fetch_all(
            conn,
            """
            SELECT s.slot_code, s.occupied_count,
                   (SELECT COUNT(*) FROM wall_gauges g
                     WHERE g.sample_returned = 0
                       AND COALESCE(g.bind_status, 'formal') = 'formal'
                       AND COALESCE(
                             (SELECT t.source_slot_code FROM sample_tubes t
                               WHERE t.sample_tube_no = g.sample_tube_no),
                             g.source_slot_code, g.kiln_slot_code) = s.slot_code
                   ) AS pending_inspect
            FROM kiln_slots s ORDER BY s.slot_code
            """,
        )
        mismatch = fetch_one(
            conn,
            """
            SELECT COUNT(*) AS c FROM wall_gauges g
            JOIN sample_tubes t ON t.sample_tube_no = g.sample_tube_no
            WHERE COALESCE(g.bind_status, 'formal') = 'formal'
              AND g.kiln_slot_code <> t.source_slot_code
            """,
        )
        return {
            "pending_samples": pending["c"] if pending else 0,
            "bad_reads": bad["c"] if bad else 0,
            "avg_wall_mm": round(avg["a"], 3) if avg and avg["a"] else None,
            "slot_pending": slot_pending,
            "cross_kiln_mismatches": mismatch["c"] if mismatch else 0,
        }
    finally:
        conn.close()


def gauge_table_enriched(kiln_slot: str | None = None) -> list[dict[str, Any]]:
    rows = list_gauges(kiln_slot)
    conn = get_connection()
    try:
        masters = {
            row["sample_tube_no"]: row
            for row in fetch_all(conn, "SELECT * FROM sample_tubes")
        }
    finally:
        conn.close()
    for row in rows:
        master = masters.get(row["sample_tube_no"])
        authoritative = (
            master["source_slot_code"]
            if master is not None
            else (row.get("source_slot_code") or row["kiln_slot_code"])
        )
        row["source_slot_code"] = authoritative
        row["authoritative_slot_code"] = authoritative
        row["quarantined"] = row.get("bind_status") == "quarantined"
        row["source_mismatch"] = bool(
            master is not None
            and row.get("kiln_slot_code") != master["source_slot_code"]
            and row.get("bind_status", "formal") != "quarantined"
        )
        row["status_label"] = _status_label(row)
    return rows


def _status_label(row: dict[str, Any]) -> str:
    if not row.get("gauge_reading_ok"):
        return "空读待复测"
    if row.get("quarantined"):
        return "错挂隔离"
    if row.get("source_mismatch"):
        return "跨窑错挂待修复"
    if not row.get("sample_returned"):
        return "样未回"
    if row.get("measured_mm") is None:
        return "缺壁厚"
    mm = float(row["measured_mm"])
    if mm < 0.8 or mm > 2.2:
        return "超差"
    return "联检合格"
