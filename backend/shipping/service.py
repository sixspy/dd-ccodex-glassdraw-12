from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.chronicle.service import append_entry as append_chronicle
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_lots(status: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = """
        SELECT l.*, s.slot_code, r.run_code
        FROM ship_lots l
        LEFT JOIN kiln_slots s ON s.id = l.slot_id
        LEFT JOIN furnace_runs r ON r.id = l.run_id
        """
        if status:
            return fetch_all(conn, sql + " WHERE l.ship_status = ? ORDER BY l.id DESC", (status,))
        return fetch_all(conn, sql + " ORDER BY l.id DESC LIMIT 200")
    finally:
        conn.close()


def list_slots() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            """
            SELECT s.*,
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
    finally:
        conn.close()


def occupy_slot(slot_id: int, delta: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
        if not row:
            return {"ok": False, "reason": "窑位不存在"}
        new_count = int(row["occupied_count"]) + delta
        if new_count < 0 or new_count > int(row["capacity_tubes"]):
            return {"ok": False, "reason": "占用超出容量"}
        conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, slot_id))
        conn.commit()
        return {"ok": True, "occupied_count": new_count}
    finally:
        conn.close()


def create_ship_lot(payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        code = payload.get("lot_code") or _next_lot_code(conn)
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                code,
                payload.get("run_id"),
                payload.get("slot_id"),
                int(payload["in_tube_count"]),
                payload.get("out_tube_count"),
                0,
                0,
                int(payload.get("trial_batch", 0)),
                payload.get("retail_tag", "hold"),
                "in_kiln",
                _utc_now(),
            ),
        )
        conn.commit()
        return {"ok": True, "lot": fetch_one(conn, "SELECT * FROM ship_lots WHERE lot_code = ?", (code,))}
    finally:
        conn.close()


def align_out_count(lot_id: int, out_count: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    ctx = {"count_mismatch": 1 if int(lot["in_tube_count"]) != out_count else 0}
    cuts = run_cut_checks("ship_lot", {**ctx, "wrong_ship_flag": lot.get("wrong_ship_flag", 0)})
    if any(c.get("block") for c in cuts if c.get("cut") == "入窑支数与出窑支数须同笔对齐"):
        return {"ok": False, "reason": "入窑支数与出窑支数须同笔对齐", "cuts": cuts}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET out_tube_count = ?, updated_at = ? WHERE id = ?",
            (out_count, _utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True, "lot": _get_lot(lot_id)}
    finally:
        conn.close()


_FORMAL_PENDING_SQL = """
SELECT COUNT(*) AS c FROM wall_gauges g
WHERE g.sample_returned = 0
  AND COALESCE(g.bind_status, 'formal') = 'formal'
  AND g.kiln_slot_code = COALESCE(
        (SELECT t.source_slot_code FROM sample_tubes t
          WHERE t.sample_tube_no = g.sample_tube_no),
        g.source_slot_code, g.kiln_slot_code)
"""


def _source_kiln_wall_gate(conn: sqlite3.Connection, lot: dict[str, Any]) -> dict[str, Any]:
    """glassdraw-12 出窑放行闸：批次窑位的壁厚结论必须来自与源窑对齐的有效检定。

    K9 的壁厚（如 Q-12 错挂时的 1.87）绝不能写进 K2 批次的放行结论。
    """
    slot = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (lot.get("slot_id"),))
    if not slot:
        return {"ok": False, "reason": "批次未关联窑位，无法核对源窑壁厚"}
    slot_code = slot["slot_code"]
    wrong = fetch_one(
        conn,
        """
        SELECT c.* FROM verification_certs c
        JOIN sample_tubes t ON t.sample_tube_no = c.sample_tube_no
        WHERE t.source_slot_code = ? AND c.kiln_slot_code <> ? AND c.status = 'issued'
        ORDER BY c.id DESC LIMIT 1
        """,
        (slot_code, slot_code),
    )
    if wrong:
        return {
            "ok": False,
            "code": "SOURCE_KILN_MISMATCH",
            "reason": (
                f"源窑不一致：样管 {wrong['sample_tube_no']} 仍有按邻窑 "
                f"{wrong['kiln_slot_code']} 出具的未作废检定 {wrong['cert_no']}，"
                f"禁止拿错窑壁厚为 {slot_code} 批次放行"
            ),
        }
    aligned = fetch_one(
        conn,
        """
        SELECT c.* FROM verification_certs c
        WHERE c.kiln_slot_code = ? AND c.status = 'issued' AND c.source_aligned = 1
          AND c.measured_mm IS NOT NULL
        ORDER BY c.id DESC LIMIT 1
        """,
        (slot_code,),
    )
    if not aligned:
        return {
            "ok": False,
            "code": "SOURCE_KILN_CERT_MISSING",
            "reason": f"窑位 {slot_code} 缺少与源窑对齐的有效壁厚检定，禁止盖出窑合格章",
        }
    return {
        "ok": True,
        "basis": {
            "cert_no": aligned["cert_no"],
            "sample_tube_no": aligned["sample_tube_no"],
            "slot_code": aligned["kiln_slot_code"],
            "measured_mm": aligned["measured_mm"],
            "run_id": aligned.get("run_id"),
        },
    }


def apply_pass_stamp(lot_id: int, stress_mpa: float, stamper_id: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    conn = get_connection()
    try:
        gauge_pending = fetch_one(conn, _FORMAL_PENDING_SQL)
        # 本请求即「盖合格章」动作；应力栏禁预填切口由应力登记路径（record_stress_check）守卫，
        # 这里 stamp_applied 按本次盖章动作的口径传入，避免未盖状态把盖章请求自身拦死。
        ctx = {
            "sample_returned": 0 if gauge_pending and gauge_pending["c"] else 1,
            "stress_checked": lot.get("stress_checked", 0),
            "stamp_applied": 1,
        }
        cuts = run_cut_checks("ship_stamp", ctx)
        blocking = [c for c in cuts if c.get("block")]
        if blocking:
            return {"ok": False, "cuts": blocking}
        if not lot.get("stress_checked"):
            return {"ok": False, "reason": "出窑缺应力快测联检"}

        gate = _source_kiln_wall_gate(conn, lot)
        if not gate.get("ok"):
            return {"ok": False, "reason": gate["reason"], "code": gate.get("code")}
        basis = gate["basis"]

        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?,?,?,?,?)",
            (lot_id, stress_mpa, 0, _utc_now(), stamper_id),
        )
        conn.execute(
            "UPDATE ship_lots SET stamp_applied = 1, ship_status = 'stamped', updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        append_chronicle(
            conn,
            "SHIP_STAMP_SOURCE_ALIGNED",
            sample_tube_no=basis.get("sample_tube_no"),
            slot_code=basis.get("slot_code"),
            run_id=lot.get("run_id"),
            actor=f"user:{stamper_id}",
            ref_no=basis.get("cert_no"),
            detail={"stress_mpa": stress_mpa, "wall_mm": basis.get("measured_mm")},
        )
        conn.commit()
        return {"ok": True, "wall_basis": basis}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_stress_check(lot_id: int, stress_mpa: float) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    if not lot.get("stamp_applied") and stress_mpa > 0:
        cuts = run_cut_checks("ship_stamp", {"stamp_applied": 0})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "合格章未盖前应力栏禁预填"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET stress_checked = 1, updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        existing = fetch_one(conn, "SELECT id FROM stress_stamps WHERE lot_id = ?", (lot_id,))
        if existing:
            conn.execute(
                "UPDATE stress_stamps SET stress_mpa = ?, prefill_blocked = ? WHERE lot_id = ?",
                (stress_mpa, 0 if lot.get("stamp_applied") else 1, lot_id),
            )
        else:
            conn.execute(
                "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at)"
                " VALUES (?,?,?,?)",
                (lot_id, stress_mpa, 0 if lot.get("stamp_applied") else 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def wrong_ship_disposition(lot_id: int, mode: str) -> dict[str, Any]:
    if mode not in ("return_truck", "shadow_hold"):
        return {"ok": False, "reason": "须整车退回或影子扣留择一"}
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET wrong_ship_flag = 1, disposition = ?, ship_status = ?, updated_at = ?"
            " WHERE id = ?",
            (mode, "returned" if mode == "return_truck" else "shadow", _utc_now(), lot_id),
        )
        if mode == "shadow_hold":
            conn.execute(
                "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, created_at)"
                " VALUES (?,?,?,?,?)",
                (lot_id, "错发管影子扣留", lot.get("out_tube_count") or lot["in_tube_count"], 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def set_retail_tag(lot_id: int, tag: str) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    trial = int(lot.get("trial_batch", 0))
    if trial and tag == "retail":
        cuts = run_cut_checks("ship_lot", {"trial_retail_mismatch": 1})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "试拉批次被库页标成量产可售"}
    conn = get_connection()
    try:
        conn.execute("UPDATE ship_lots SET retail_tag = ?, updated_at = ? WHERE id = ?", (tag, _utc_now(), lot_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def shipping_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        stamped = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE stamp_applied = 1")
        in_kiln = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'in_kiln'")
        slots = fetch_all(
            conn,
            """
            SELECT s.slot_code, s.zone, s.occupied_count, s.capacity_tubes,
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
        return {
            "stamped_lots": stamped["c"] if stamped else 0,
            "in_kiln_lots": in_kiln["c"] if in_kiln else 0,
            "slots": slots,
        }
    finally:
        conn.close()


def _get_lot(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
    finally:
        conn.close()


def _next_lot_code(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) AS c FROM ship_lots")
    n = int(cur.fetchone()["c"]) + 1
    return f"LOT-{datetime.now().strftime('%Y%m%d')}-{n:04d}"