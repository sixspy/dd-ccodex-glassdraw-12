"""样管源窑绑定与跨窑错挂修复（glassdraw-12 主链路）。

正确性口径：全系统只有**一条**样管→源窑的正式绑定写路径 ``bind_hang``——
样管号与源窑外键在同一个数据库事务内绑定（甲写法）：

* 样管主档不存在：本次挂接即「原窑建档」，提交窑位成为权威源窑；
* 主档源窑与提交窑位不一致：判定跨窑错挂，事务回滚，正式挂接零改
  （不写 wall_gauges 正式行、不动计数、不改主档），仅在独立事务留编年拒绝痕迹；
* 同源：同一事务写入正式测厚联检行（source_slot_code 归一为权威源窑）与编年留痕。

已发生的错挂事故（复现夹具中的 K9 错挂 + K9 错证 + 计数差）由
``remediate_mis_hang`` 在**另一笔原子事务**内纠正：隔离错挂行、作废错证、
K2/K9 计数同笔对齐、按源窑壁厚升正检定。它不提供第二条绑定口径，
只对既成事故做合规纠正。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.chronicle.service import append_entry, log_entry
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection

CROSS_KILN_CODE = "CROSS_KILN_MIS_HANG"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _write_conn() -> sqlite3.Connection:
    """显式事务连接：isolation_level=None，由调用方 BEGIN IMMEDIATE 串行化写。"""
    conn = get_connection()
    conn.isolation_level = None
    return conn


# ---------------------------------------------------------------------------
# 读模型
# ---------------------------------------------------------------------------

def get_sample_detail(sample_tube_no: str) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        master = fetch_one(
            conn,
            """
            SELECT t.*, s.zone AS source_zone, s.capacity_tubes AS source_capacity,
                   s.occupied_count AS source_occupied,
                   r.run_code AS source_run_code, r.furnace_lane AS source_lane,
                   r.batch_status AS source_run_status
            FROM sample_tubes t
            LEFT JOIN kiln_slots s ON s.slot_code = t.source_slot_code
            LEFT JOIN furnace_runs r ON r.id = t.source_run_id
            WHERE t.sample_tube_no = ?
            """,
            (sample_tube_no,),
        )
        if not master:
            return None
        gauges = fetch_all(
            conn,
            "SELECT * FROM wall_gauges WHERE sample_tube_no = ? ORDER BY id",
            (sample_tube_no,),
        )
        certs = fetch_all(
            conn,
            "SELECT * FROM verification_certs WHERE sample_tube_no = ? ORDER BY id",
            (sample_tube_no,),
        )
        chronicle = fetch_all(
            conn,
            "SELECT * FROM chronicle_entries WHERE sample_tube_no = ? ORDER BY seq, id",
            (sample_tube_no,),
        )
        detail = dict(master)
        detail["gauges"] = gauges
        detail["certs"] = certs
        detail["chronicle"] = chronicle
        detail["consistent"] = _is_consistent(master["source_slot_code"], gauges, certs)
        return detail
    finally:
        conn.close()


def list_samples() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = fetch_all(
            conn,
            """
            SELECT t.sample_tube_no, t.source_slot_code, t.source_run_id,
                   t.origin_wall_mm, t.bind_state, t.updated_at,
                   s.zone AS source_zone, s.occupied_count AS source_occupied,
                   r.run_code AS source_run_code
            FROM sample_tubes t
            LEFT JOIN kiln_slots s ON s.slot_code = t.source_slot_code
            LEFT JOIN furnace_runs r ON r.id = t.source_run_id
            ORDER BY t.id
            """,
        )
        return rows
    finally:
        conn.close()


def consistency_report() -> dict[str, Any]:
    """核对测厚联检 / 窑位占用 / 检定书三处源窑是否一致。"""
    samples = list_samples()
    issues: list[dict[str, Any]] = []
    for s in samples:
        detail = get_sample_detail(s["sample_tube_no"])
        assert detail is not None
        if not detail["consistent"]:
            issues.append({
                "sample_tube_no": s["sample_tube_no"],
                "source_slot_code": s["source_slot_code"],
                "mismatch_gauges": [
                    {"id": g["id"], "kiln_slot_code": g["kiln_slot_code"],
                     "bind_status": g.get("bind_status")}
                    for g in detail["gauges"]
                    if g.get("bind_status") == "formal" and g["kiln_slot_code"] != s["source_slot_code"]
                ],
                "issued_wrong_certs": [
                    {"cert_no": c["cert_no"], "kiln_slot_code": c["kiln_slot_code"]}
                    for c in detail["certs"]
                    if c["status"] == "issued" and c["kiln_slot_code"] != s["source_slot_code"]
                ],
            })
    conn = get_connection()
    try:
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
    finally:
        conn.close()
    return {"consistent": not issues, "issues": issues, "slots": slots}


def _is_consistent(source_slot: str, gauges: list[dict[str, Any]], certs: list[dict[str, Any]]) -> bool:
    for g in gauges:
        if g.get("bind_status") == "formal" and g.get("kiln_slot_code") != source_slot:
            return False
    for c in certs:
        if c.get("status") == "issued" and c.get("kiln_slot_code") != source_slot:
            return False
    return True


# ---------------------------------------------------------------------------
# 唯一正式绑定写路径（甲写法）
# ---------------------------------------------------------------------------

def bind_hang(
    sample_tube_no: str,
    slot_code: str,
    *,
    measured_mm: float | None = None,
    gauge_reading_ok: bool = True,
    inspector_id: int | None = None,
    actor: str = "operator",
    note: str = "联检页样管窑位挂接",
) -> dict[str, Any]:
    """把样管挂到某个窑位并登记联检记录；跨窑错挂一律事务回滚。"""
    if not sample_tube_no or not str(sample_tube_no).strip():
        return {"ok": False, "reason": "样管号不能为空"}
    if not slot_code or not str(slot_code).strip():
        return {"ok": False, "reason": "窑位编码不能为空"}
    sample_tube_no = sample_tube_no.strip()
    slot_code = slot_code.strip()
    now = _utc_now()
    conn = _write_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        master = fetch_one(
            conn, "SELECT * FROM sample_tubes WHERE sample_tube_no = ?", (sample_tube_no,)
        )
        if master is None:
            slot = fetch_one(conn, "SELECT slot_code FROM kiln_slots WHERE slot_code = ?", (slot_code,))
            if not slot:
                conn.rollback()
                return {"ok": False, "reason": f"窑位不存在：{slot_code}"}
            conn.execute(
                "INSERT INTO sample_tubes"
                " (sample_tube_no, source_slot_code, source_run_id, origin_wall_mm,"
                "  bind_state, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    sample_tube_no,
                    slot_code,
                    None,
                    measured_mm if gauge_reading_ok else None,
                    "origin",
                    now,
                    now,
                ),
            )
            source_slot = slot_code
            append_entry(
                conn, "SAMPLE_ORIGIN_REGISTER",
                sample_tube_no=sample_tube_no, slot_code=source_slot, actor=actor,
                detail={"via": "bind_hang", "measured_mm": measured_mm}, created_at=now,
            )
        else:
            source_slot = master["source_slot_code"]
            if source_slot != slot_code:
                # 跨窑错挂：回滚整笔正式写。拒绝事件走独立事务留编年，不污染正式状态。
                conn.rollback()
                log_entry(
                    "HANG_CROSS_KILN_REJECTED",
                    sample_tube_no=sample_tube_no,
                    slot_code=slot_code,
                    actor=actor,
                    detail={"true_source_slot": source_slot, "attempted_slot": slot_code},
                )
                return {
                    "ok": False,
                    "code": CROSS_KILN_CODE,
                    "reason": (
                        f"样管 {sample_tube_no} 原窑位为 {source_slot}，"
                        f"禁止跨窑挂接 {slot_code}（事务已回滚，正式挂接零改）"
                    ),
                    "true_slot_code": source_slot,
                    "attempted_slot_code": slot_code,
                }

        cur = conn.execute(
            "INSERT INTO wall_gauges"
            " (sample_tube_no, kiln_slot_code, source_slot_code, bind_status, reconciled,"
            "  measured_mm, gauge_reading_ok, sample_returned, inspected_at, inspector_id, remark)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                sample_tube_no,
                source_slot,  # 挂接窑位归一为权威源窑，杜绝 K9 落库
                source_slot,
                "formal",
                0,
                measured_mm,
                1 if gauge_reading_ok else 0,
                0,
                now,
                inspector_id,
                note,
            ),
        )
        gauge_id = int(cur.lastrowid)
        append_entry(
            conn, "SAMPLE_HANG_FORMAL",
            sample_tube_no=sample_tube_no, slot_code=source_slot, actor=actor,
            ref_no=str(gauge_id),
            detail={"gauge_id": gauge_id, "measured_mm": measured_mm},
            created_at=now,
        )
        conn.commit()
        gauge = fetch_one(conn, "SELECT * FROM wall_gauges WHERE id = ?", (gauge_id,))
        return {
            "ok": True,
            "gauge": gauge,
            "binding": {"sample_tube_no": sample_tube_no, "source_slot_code": source_slot},
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 既成错挂事故的原子修复（隔离 + 作废 + 计数对齐 + 源窑升正）
# ---------------------------------------------------------------------------

def remediate_mis_hang(
    sample_tube_no: str = "Q-12",
    *,
    actor: str = "qc02",
    issued_by: int | None = 2,
    correct_mm: float | None = None,
) -> dict[str, Any]:
    conn = _write_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = _utc_now()
        master = fetch_one(
            conn, "SELECT * FROM sample_tubes WHERE sample_tube_no = ?", (sample_tube_no,)
        )
        if master is None:
            conn.rollback()
            return {"ok": False, "reason": f"样管主档不存在：{sample_tube_no}"}
        true_slot = master["source_slot_code"]
        true_run_id = master.get("source_run_id")

        wrong_gauges = fetch_all(
            conn,
            "SELECT * FROM wall_gauges "
            "WHERE sample_tube_no = ? AND kiln_slot_code <> ? "
            "AND COALESCE(bind_status, 'formal') <> 'quarantined'",
            (sample_tube_no, true_slot),
        )
        wrong_certs = fetch_all(
            conn,
            "SELECT * FROM verification_certs "
            "WHERE sample_tube_no = ? AND kiln_slot_code <> ? AND status = 'issued'",
            (sample_tube_no, true_slot),
        )

        quarantined_ids: list[int] = []
        for g in wrong_gauges:
            wrong_slot = g["kiln_slot_code"]
            if not int(g.get("reconciled") or 0):
                _adjust_occupied(conn, wrong_slot, -1)
                _adjust_occupied(conn, true_slot, +1)
            conn.execute(
                "UPDATE wall_gauges SET bind_status = 'quarantined', reconciled = 1, "
                "remark = COALESCE(remark, '') || ? WHERE id = ?",
                (f" | 错挂隔离：原挂 {wrong_slot}，权威源窑 {true_slot}", g["id"]),
            )
            quarantined_ids.append(int(g["id"]))
            append_entry(
                conn, "HANG_QUARANTINED",
                sample_tube_no=sample_tube_no, slot_code=wrong_slot, actor=actor,
                ref_no=str(g["id"]),
                detail={"gauge_id": g["id"], "wrong_slot": wrong_slot, "true_slot": true_slot},
                created_at=now,
            )

        voided_certs: list[str] = []
        for c in wrong_certs:
            conn.execute(
                "UPDATE verification_certs SET status = 'voided', voided_at = ?, "
                "note = COALESCE(note, '') || ? WHERE id = ?",
                (now, f" | 跨窑错挂作废：样管源窑应为 {true_slot}", c["id"]),
            )
            voided_certs.append(c["cert_no"])
            append_entry(
                conn, "VERIFY_CERT_VOIDED",
                sample_tube_no=sample_tube_no, slot_code=c["kiln_slot_code"],
                run_id=c.get("run_id"), actor=actor, ref_no=c["cert_no"],
                detail={"reason": "跨窑错挂，错源检定不得作为结论"}, created_at=now,
            )

        corrected_cert_no: str | None = None
        aligned_cert = fetch_one(
            conn,
            "SELECT * FROM verification_certs "
            "WHERE sample_tube_no = ? AND kiln_slot_code = ? AND status = 'issued' AND source_aligned = 1",
            (sample_tube_no, true_slot),
        )
        if aligned_cert is None:
            mm = correct_mm if correct_mm is not None else master.get("origin_wall_mm")
            cert_no = f"JC-{sample_tube_no}-{true_slot}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
            verdict = "pass" if mm is not None and 0.8 <= float(mm) <= 2.2 else "fail"
            cur = conn.execute(
                "INSERT INTO verification_certs"
                " (cert_no, sample_tube_no, kiln_slot_code, run_id, measured_mm, verdict,"
                "  status, source_aligned, issued_by, issued_at, note)"
                " VALUES (?,?,?,?,?,?, 'issued', 1, ?, ?, ?)",
                (
                    cert_no, sample_tube_no, true_slot, true_run_id, mm, verdict,
                    issued_by, now,
                    "错挂修复后按原窑位升正的源窑检定（K9 壁厚不得入本证）",
                ),
            )
            corrected_cert_id = int(cur.lastrowid)
            existing_formal = fetch_one(
                conn,
                "SELECT id FROM wall_gauges "
                "WHERE sample_tube_no = ? AND source_slot_code = ? AND bind_status = 'formal' LIMIT 1",
                (sample_tube_no, true_slot),
            )
            if existing_formal is None:
                conn.execute(
                    "INSERT INTO wall_gauges"
                    " (sample_tube_no, kiln_slot_code, source_slot_code, bind_status, reconciled,"
                    "  measured_mm, gauge_reading_ok, sample_returned, inspected_at, inspector_id,"
                    "  remark, cert_no)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        sample_tube_no, true_slot, true_slot, "formal", 1,
                        mm, 1, 1, now, 2,
                        "错挂修复升正：按源窑 K2 壁厚出具", cert_no,
                    ),
                )
            else:
                # 复用并发/先前已落的 K2 正式挂接行：升正检定时把 K2 联检闭环
                # （壁厚以源窑权威读数为准，样管结果已回，可进入出窑放行闸）。
                conn.execute(
                    "UPDATE wall_gauges SET cert_no = ?, measured_mm = COALESCE(measured_mm, ?),"
                    " sample_returned = 1 WHERE id = ?",
                    (cert_no, mm, existing_formal["id"]),
                )
            conn.execute(
                "UPDATE wall_gauges SET cert_no = ? "
                "WHERE sample_tube_no = ? AND source_slot_code = ? AND bind_status = 'formal' "
                "AND (cert_no IS NULL OR cert_no = '')",
                (cert_no, sample_tube_no, true_slot),
            )
            append_entry(
                conn, "VERIFY_CERT_CORRECTED",
                sample_tube_no=sample_tube_no, slot_code=true_slot, run_id=true_run_id,
                actor=actor, ref_no=cert_no,
                detail={"cert_id": corrected_cert_id, "measured_mm": mm, "verdict": verdict},
                created_at=now,
            )
            corrected_cert_no = cert_no

        conn.execute(
            "UPDATE sample_tubes SET bind_state = 'restored', updated_at = ? WHERE id = ?",
            (now, master["id"]),
        )
        append_entry(
            conn, "INCIDENT_REMEDIATED",
            sample_tube_no=sample_tube_no, slot_code=true_slot, run_id=true_run_id,
            actor=actor,
            detail={
                "quarantined_gauge_ids": quarantined_ids,
                "voided_certs": voided_certs,
                "corrected_cert_no": corrected_cert_no,
            },
            created_at=now,
        )
        conn.commit()

        # 计数回传覆盖源窑与该样管历史上挂过的全部窑位（含已隔离错挂窑），
        # 保证重复修复时 K2/K9 两边计数仍同时可见。
        history_slots = fetch_all(
            conn,
            "SELECT DISTINCT kiln_slot_code AS c FROM wall_gauges WHERE sample_tube_no = ?",
            (sample_tube_no,),
        )
        count_codes = [true_slot] + [r["c"] for r in history_slots]
        counts = _slot_counts(conn, count_codes)
        detail = get_sample_detail(sample_tube_no)
        return {
            "ok": True,
            "sample": detail,
            "voided_certs": voided_certs,
            "quarantined_gauge_ids": quarantined_ids,
            "corrected_cert_no": corrected_cert_no,
            "counts": counts,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _adjust_occupied(conn: sqlite3.Connection, slot_code: str, delta: int) -> None:
    row = fetch_one(
        conn, "SELECT id, occupied_count, capacity_tubes FROM kiln_slots WHERE slot_code = ?",
        (slot_code,),
    )
    if row is None:
        raise ValueError(f"窑位不存在，无法对齐计数：{slot_code}")
    new_count = int(row["occupied_count"]) + delta
    if new_count < 0 or new_count > int(row["capacity_tubes"]):
        raise ValueError(f"窑位 {slot_code} 计数调整越界：{row['occupied_count']} + ({delta}) = {new_count}")
    conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, row["id"]))


def _slot_counts(conn: sqlite3.Connection, slot_codes: list[str]) -> dict[str, int]:
    codes = list(dict.fromkeys(slot_codes))
    if not codes:
        return {}
    placeholders = ",".join("?" for _ in codes)
    rows = fetch_all(
        conn,
        f"SELECT slot_code, occupied_count FROM kiln_slots WHERE slot_code IN ({placeholders})",
        tuple(codes),
    )
    return {r["slot_code"]: int(r["occupied_count"]) for r in rows}
