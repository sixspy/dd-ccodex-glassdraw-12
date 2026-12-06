"""glassdraw-12 复现夹具与共享工具。

主线：样管号 Q-12 本应属于窑位 K2（原窑位/源窑），测厚联检页把它错挂到邻窑 K9，
源窑检定书按 K9 出具，编年留了错源痕迹，窑位占用 K2 少一支 / K9 多一支，
总览看板待检差随之错位。

本模块只负责在**隔离临时库**里原样复现这起错挂事故（红夹具），
三个 gd_f12 测试与 race_gd_f12_hang.py 共用同一份事实口径。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ---- 事实口径（全链路唯一常量） -------------------------------------------------
SAMPLE_NO = "Q-12"
TRUE_SLOT = "K2"          # Q-12 的原窑位（权威源窑）
WRONG_SLOT = "K9"         # 邻窑，被联检页错挂
K2 = TRUE_SLOT
K9 = WRONG_SLOT
K2_WALL_MM = 1.24         # K2 源窑实测壁厚（只能进 K2 检定）
K9_WALL_MM = 1.87         # K9 邻窑壁厚（禁止写进 K2 检定/出窑结论）

K2_RUN_CODE = "FR-GD12-K2"
K9_RUN_CODE = "FR-GD12-K9"
K2_CURVE_MARK_SETPOINT = 520.0   # K2 机次退火曲线的识别段设定温
K9_CURVE_MARK_SETPOINT = 470.0    # K9 机次退火曲线的识别段设定温

WRONG_CERT_NO = "JC-Q12-K9-001"
K2_LOT_CODE = "LOT-GD12-K2"
K9_LOT_CODE = "LOT-GD12-K9"

# 事故发生时的中毒计数：K2 被挪走一支（20，真值 21），K9 多挂一支（16，真值 15）
K2_POISONED_COUNT = 20
K9_POISONED_COUNT = 16
K2_TRUTH_COUNT = 21
K9_TRUTH_COUNT = 15

NOW_INCIDENT = "2026-12-06T09:30:00Z"

# 新领域表的契约 DDL（与 backend/db/schema.py 中的正式定义保持一致）
GD12_EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS sample_tubes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_tube_no TEXT NOT NULL UNIQUE,
    source_slot_code TEXT NOT NULL,
    source_run_id INTEGER,
    origin_wall_mm REAL,
    bind_state TEXT NOT NULL DEFAULT 'origin',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (source_slot_code) REFERENCES kiln_slots(slot_code),
    FOREIGN KEY (source_run_id) REFERENCES furnace_runs(id)
);

CREATE TABLE IF NOT EXISTS verification_certs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cert_no TEXT NOT NULL UNIQUE,
    sample_tube_no TEXT NOT NULL,
    kiln_slot_code TEXT NOT NULL,
    run_id INTEGER,
    measured_mm REAL,
    verdict TEXT NOT NULL DEFAULT 'pass',
    status TEXT NOT NULL DEFAULT 'issued',
    source_aligned INTEGER NOT NULL DEFAULT 0,
    issued_by INTEGER,
    issued_at TEXT NOT NULL,
    voided_at TEXT,
    note TEXT,
    FOREIGN KEY (kiln_slot_code) REFERENCES kiln_slots(slot_code),
    FOREIGN KEY (run_id) REFERENCES furnace_runs(id),
    FOREIGN KEY (issued_by) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS chronicle_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,
    entry_type TEXT NOT NULL,
    sample_tube_no TEXT,
    slot_code TEXT,
    run_id INTEGER,
    actor TEXT,
    ref_no TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chronicle_sample ON chronicle_entries(sample_tube_no, id);
"""


class Gd12World:
    """一个隔离的 glassdraw-12 事故世界（独立临时 SQLite + 补丁 DB_PATH）。"""

    def __init__(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="gd12_world_"))
        self.db_path = self.tmp_dir / "gd12_world.db"
        self._prev_env_db = os.environ.get("GLASSDRAW_DB")
        os.environ["GLASSDRAW_DB"] = str(self.db_path)

        import backend.config as config
        import backend.db.connection as dbconn

        self._config = config
        self._dbconn = dbconn
        self._prev_config_db = config.DB_PATH
        self._prev_conn_db = dbconn.DB_PATH
        config.DB_PATH = str(self.db_path)
        dbconn.DB_PATH = str(self.db_path)

    # -- 搭建复现夹具 -----------------------------------------------------------
    def setup_incident(self) -> "Gd12World":
        from backend.db.connection import init_database

        # 基础 schema + 种子用户/既有数据
        init_database(force_seed=True)
        conn = self._dbconn.get_connection()
        try:
            conn.executescript(GD12_EXTRA_SCHEMA)
            insert_incident(conn)
            conn.commit()
        finally:
            conn.close()
        return self

    def restore_paths(self) -> None:
        """用例结束后把进程内 DB_PATH 还原到会话默认库，避免污染同进程其他测试。"""
        self._config.DB_PATH = self._prev_config_db
        self._dbconn.DB_PATH = self._prev_conn_db
        if self._prev_env_db is None:
            os.environ.pop("GLASSDRAW_DB", None)
        else:
            os.environ["GLASSDRAW_DB"] = self._prev_env_db

    def close(self) -> None:
        # 保留临时库便于事后排查；临时目录由系统清理
        pass

    # -- 访问辅助 ---------------------------------------------------------------
    def client(self):
        from fastapi.testclient import TestClient
        from backend.main import app

        return TestClient(app)

    def login_headers(self, username: str = "op01", password: str = "op01") -> dict[str, str]:
        client = self.client()
        r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._dbconn.get_connection()
        try:
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


def insert_incident(conn) -> dict[str, int]:
    """在给定连接上原样写入 Q-12 跨窑错挂事故夹具（中毒态）。"""
    import json

    # 1) 窑位 K2（源窑，计数被挪少一支）/ K9（邻窑，多挂一支）
    conn.execute(
        "INSERT INTO kiln_slots (id, slot_code, zone, capacity_tubes, occupied_count, cooling_lane,"
        " lock_token, lock_owner, lock_expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (20, TRUE_SLOT, "退火二段·Q12源窑", 120, K2_POISONED_COUNT, 0, None, None, None),
    )
    conn.execute(
        "INSERT INTO kiln_slots (id, slot_code, zone, capacity_tubes, occupied_count, cooling_lane,"
        " lock_token, lock_owner, lock_expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (21, WRONG_SLOT, "邻窑退火段·K9", 120, K9_POISONED_COUNT, 0, None, None, None),
    )

    # 2) 炉温机次：Q-12 的机次随源窑 K2；K9 另有邻窑机次（用于机次归属核对）
    conn.execute(
        "INSERT INTO furnace_runs (id, run_code, furnace_lane, target_celsius, actual_peak_celsius,"
        " draw_speed_mm_min, batch_status, maint_plate_on, opened_at, closed_at, operator_id, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (20, K2_RUN_CODE, "GD12-K2线", 1210.0, 1212.0, 13.2, "active", 0,
         "2026-12-06T06:00:00Z", None, 1, "Q-12 源窑 K2 机次"),
    )
    conn.execute(
        "INSERT INTO furnace_runs (id, run_code, furnace_lane, target_celsius, actual_peak_celsius,"
        " draw_speed_mm_min, batch_status, maint_plate_on, opened_at, closed_at, operator_id, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (21, K9_RUN_CODE, "GD12-K9线", 1205.0, 1208.0, 12.8, "active", 0,
         "2026-12-06T06:30:00Z", None, 1, "邻窑 K9 机次"),
    )

    # 3) 退火曲线：K2 机次含识别段 520℃；K9 机次识别段 470℃
    conn.execute(
        "INSERT INTO anneal_curves (id, run_id, segment_no, hold_minutes, setpoint_celsius,"
        " cool_rate_c_per_min, segment_status, fan_feedback_ok, logged_to_kiln)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (201, 20, 1, 45, 560.0, 0.8, "logged", 1, 1),
    )
    conn.execute(
        "INSERT INTO anneal_curves (id, run_id, segment_no, hold_minutes, setpoint_celsius,"
        " cool_rate_c_per_min, segment_status, fan_feedback_ok, logged_to_kiln)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (202, 20, 2, 30, K2_CURVE_MARK_SETPOINT, 0.5, "running", 1, 0),
    )
    conn.execute(
        "INSERT INTO anneal_curves (id, run_id, segment_no, hold_minutes, setpoint_celsius,"
        " cool_rate_c_per_min, segment_status, fan_feedback_ok, logged_to_kiln)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (211, 21, 1, 40, K9_CURVE_MARK_SETPOINT, 0.6, "running", 1, 0),
    )

    # 4) 样管主档：Q-12 的原窑位权威外键 = K2，机次 = K2 机次，源窑壁厚 1.24
    conn.execute(
        "INSERT INTO sample_tubes (id, sample_tube_no, source_slot_code, source_run_id, origin_wall_mm,"
        " bind_state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (1, SAMPLE_NO, TRUE_SLOT, 20, K2_WALL_MM, "mis_hung", NOW_INCIDENT, NOW_INCIDENT),
    )

    # 5) 错挂的测厚联检记录：页面把 Q-12 挂在 K9，壁厚用的是 K9 的 1.87，样未回
    conn.execute(
        "INSERT INTO wall_gauges (id, sample_tube_no, kiln_slot_code, measured_mm, gauge_reading_ok,"
        " sample_returned, inspected_at, inspector_id, remark)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (101, SAMPLE_NO, WRONG_SLOT, K9_WALL_MM, 1, 0, "2026-12-06T09:10:00Z", 2,
         "联检页错挂邻窑K9（glassdraw-12 复现夹具）"),
    )
    # 既有种子样管的待回状态清掉，避免无关切口干扰出窑盖章链路
    conn.execute("UPDATE wall_gauges SET sample_returned = 1 WHERE sample_tube_no <> ?", (SAMPLE_NO,))

    # 6) 错源检定书：已按 K9 出具，结论 pass，source_aligned=0
    conn.execute(
        "INSERT INTO verification_certs (id, cert_no, sample_tube_no, kiln_slot_code, run_id,"
        " measured_mm, verdict, status, source_aligned, issued_by, issued_at, voided_at, note)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, WRONG_CERT_NO, SAMPLE_NO, WRONG_SLOT, 21, K9_WALL_MM, "pass", "issued", 0, 2,
         "2026-12-06T09:20:00Z", None, "错挂后按 K9 产出的源窑检定书（错误留痕）"),
    )

    # 7) 编年审计留痕：错挂 + 错源检定各一条
    conn.execute(
        "INSERT INTO chronicle_entries (id, seq, entry_type, sample_tube_no, slot_code, run_id,"
        " actor, ref_no, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (1, 1, "SAMPLE_HANG_MISBIND", SAMPLE_NO, WRONG_SLOT, 21, "op01", None,
         json.dumps({"page": "gauges", "true_source": TRUE_SLOT, "attempted": WRONG_SLOT},
                    ensure_ascii=False),
         "2026-12-06T09:05:00Z"),
    )
    conn.execute(
        "INSERT INTO chronicle_entries (id, seq, entry_type, sample_tube_no, slot_code, run_id,"
        " actor, ref_no, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (2, 2, "VERIFY_CERT_ISSUED", SAMPLE_NO, WRONG_SLOT, 21, "qc02", WRONG_CERT_NO,
         json.dumps({"measured_mm": K9_WALL_MM, "source_aligned": 0}, ensure_ascii=False),
         "2026-12-06T09:20:00Z"),
    )

    # 8) 出窑批次：K2 批次（Q-12 应随 K2 放行）与 K9 邻窑批次，应力均已登记
    conn.execute(
        "INSERT INTO ship_lots (id, lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
        " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, wrong_ship_flag,"
        " disposition, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (20, K2_LOT_CODE, 20, 20, K2_TRUTH_COUNT, None, 1, 0, 0, "hold", "in_kiln", 0, None,
         "2026-12-06T09:30:00Z"),
    )
    conn.execute(
        "INSERT INTO ship_lots (id, lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
        " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, wrong_ship_flag,"
        " disposition, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (21, K9_LOT_CODE, 21, 21, K9_TRUTH_COUNT, None, 1, 0, 0, "hold", "in_kiln", 0, None,
         "2026-12-06T09:30:00Z"),
    )
    return {"k2_slot_id": 20, "k9_slot_id": 21, "k2_run_id": 20, "k9_run_id": 21,
            "q12_gauge_id": 101, "wrong_cert_id": 1, "k2_lot_id": 20, "k9_lot_id": 21}


def old_buggy_pending_projection(conn) -> dict[str, int]:
    """复刻修复前总览/联检的错误口径：直接按 wall_gauges.kiln_slot_code 统计待回样。"""
    rows = conn.execute(
        "SELECT kiln_slot_code AS slot, COUNT(*) AS c FROM wall_gauges "
        "WHERE sample_returned = 0 GROUP BY kiln_slot_code"
    ).fetchall()
    return {r["slot"]: int(r["c"]) for r in rows}
