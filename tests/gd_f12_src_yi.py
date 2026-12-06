"""gd_f12_src_yi.py —— 失败测乙（源窑口径 / 联检页邻窑误显）。

核查对象：测厚联检页读取的源窑、窑位占用支数、总览看板待检差、
出窑合格的壁厚依据、退火曲线上 Q-12 所属机次——五页必须指向同一座窑 K2。
假绿分属三层（联检服务错挂 / 联检页邻窑 / 看板待检差），
本文件把三层红症与修复后的五页一致性全部钉死，禁止单点救齐。
"""
from __future__ import annotations

import pytest

from gd_f12_support import (
    K2,
    K2_CURVE_MARK_SETPOINT,
    K2_LOT_CODE,
    K2_RUN_CODE,
    K2_TRUTH_COUNT,
    K9,
    K9_CURVE_MARK_SETPOINT,
    K9_LOT_CODE,
    K9_TRUTH_COUNT,
    K9_WALL_MM,
    SAMPLE_NO,
    WRONG_CERT_NO,
    old_buggy_pending_projection,
)

pytestmark = pytest.mark.gd_f12


def _remediate(world, headers):
    client = world.client()
    r = client.post(
        f"/api/v1/samples/{SAMPLE_NO}/remediate",
        headers=headers,
        json={"actor": "qc02"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _slot_map(world, headers):
    r = world.client().get("/api/v1/shipping/slots", headers=headers)
    assert r.status_code == 200, r.text
    return {s["slot_code"]: s for s in r.json()["items"]}


def test_yi_old_projection_shows_k2_short_k9_extra(gd_world):
    """红症复现：旧口径直接按挂接窑统计待检，K2 少一支、K9 多一支同时存在。"""
    conn = gd_world._dbconn.get_connection()
    try:
        proj = old_buggy_pending_projection(conn)
    finally:
        conn.close()
    assert proj.get(K9) == 1, proj          # Q-12 被算在 K9 待检
    assert K2 not in proj, proj             # K2 待检里少了 Q-12

    slots = {r["slot_code"]: r["occupied_count"] for r in gd_world.query(
        "SELECT slot_code, occupied_count FROM kiln_slots WHERE slot_code IN (?,?)", (K2, K9)
    )}
    assert slots == {K2: 20, K9: 16}        # 占用支数同样一少一多


def test_yi_gauges_page_must_show_k2_as_q12_source(gd_world):
    """测乙核心：测厚联检页数据里 Q-12 的权威源窑只能是 K2，K9 行必须带错挂标记。"""
    headers = gd_world.login_headers()
    client = gd_world.client()

    r = client.get("/api/v1/gauges/wall", headers=headers)
    assert r.status_code == 200, r.text
    q12_rows = [row for row in r.json()["items"] if row["sample_tube_no"] == SAMPLE_NO]
    assert q12_rows, "联检页必须列出 Q-12"
    for row in q12_rows:
        assert row.get("source_slot_code") == K2, row
        assert row.get("authoritative_slot_code") == K2, row
    wrong_row = next(row for row in q12_rows if row["kiln_slot_code"] == K9)
    assert wrong_row.get("source_mismatch") is True
    assert wrong_row.get("quarantined") is False or wrong_row.get("bind_status") in (
        "formal", "mis_hang", "quarantined"
    )

    r = client.get(f"/api/v1/samples/{SAMPLE_NO}", headers=headers)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["sample_tube_no"] == SAMPLE_NO
    assert detail["source_slot_code"] == K2


def test_yi_chronicle_keeps_wrong_source_trace(gd_world):
    """编年审计服务里必须能读到错挂与错源检定的留痕（事后可追，不得抹掉）。"""
    headers = gd_world.login_headers()
    r = gd_world.client().get(
        f"/api/v1/chronicle/entries?sample_tube_no={SAMPLE_NO}", headers=headers
    )
    assert r.status_code == 200, r.text
    types = {e["entry_type"]: e for e in r.json()["items"]}
    assert "SAMPLE_HANG_MISBIND" in types
    assert types["SAMPLE_HANG_MISBIND"]["slot_code"] == K9
    assert "VERIFY_CERT_ISSUED" in types
    assert types["VERIFY_CERT_ISSUED"]["ref_no"] == WRONG_CERT_NO
    assert types["VERIFY_CERT_ISSUED"]["slot_code"] == K9


def test_yi_remediation_fixes_three_layers_atomically(gd_world):
    """一次原子修复必须同时：计数 K2+1/K9-1、作废 K9 检定、升正 K2 检定与正式挂接。"""
    headers = gd_world.login_headers()
    body = _remediate(gd_world, headers)

    # 计数两边同时对齐，且在同一笔修复结果里给出
    assert body["ok"] is True
    assert body["counts"] == {K2: K2_TRUTH_COUNT, K9: K9_TRUTH_COUNT}
    assert WRONG_CERT_NO in body["voided_certs"]
    assert body["corrected_cert_no"].startswith(f"JC-{SAMPLE_NO}-{K2}-")

    slots = _slot_map(gd_world, headers)
    assert slots[K2]["occupied_count"] == K2_TRUTH_COUNT
    assert slots[K9]["occupied_count"] == K9_TRUTH_COUNT

    # 看板统计：槽位待检字段存在且口径随权威源窑
    stats = gd_world.client().get("/api/v1/shipping/stats", headers=headers)
    assert stats.status_code == 200
    stat_slots = {s["slot_code"]: s for s in stats.json()["slots"]}
    assert stat_slots[K2]["occupied_count"] == K2_TRUTH_COUNT
    assert stat_slots[K9]["occupied_count"] == K9_TRUTH_COUNT
    assert "pending_inspect" in stat_slots[K2]
    assert "pending_inspect" in stat_slots[K9]

    # 样管详情：检定书指向 K2、K9 错证已作废
    detail = gd_world.client().get(
        f"/api/v1/samples/{SAMPLE_NO}", headers=headers
    ).json()
    issued = [c for c in detail["certs"] if c["status"] == "issued"]
    aligned = [c for c in issued if c["source_aligned"] == 1]
    assert len(aligned) == 1
    k2_cert = aligned[0]
    assert k2_cert["kiln_slot_code"] == K2
    assert float(k2_cert["measured_mm"]) == 1.24
    assert k2_cert["cert_no"] == body["corrected_cert_no"]
    assert all(c["kiln_slot_code"] != K9 for c in issued)
    voided = [c for c in detail["certs"] if c["cert_no"] == WRONG_CERT_NO][0]
    assert voided["status"] == "voided"

    # 联检页：K9 历史错挂行被隔离，正式行全部归 K2
    wall = gd_world.client().get("/api/v1/gauges/wall", headers=headers).json()["items"]
    q12 = [r for r in wall if r["sample_tube_no"] == SAMPLE_NO]
    k9_rows = [r for r in q12 if r["kiln_slot_code"] == K9]
    assert all(r.get("quarantined") for r in k9_rows)
    formal = [r for r in q12 if r.get("bind_status") == "formal"]
    assert formal and all(r["kiln_slot_code"] == K2 and r["source_slot_code"] == K2 for r in formal)

    # 编年追加修复留痕
    chron = gd_world.client().get(
        f"/api/v1/chronicle/entries?sample_tube_no={SAMPLE_NO}", headers=headers
    ).json()["items"]
    entry_types = {e["entry_type"] for e in chron}
    assert {"VERIFY_CERT_VOIDED", "VERIFY_CERT_CORRECTED", "INCIDENT_REMEDIATED"} <= entry_types

    # 幂等：再修一次不得重复挪动计数/重复出证
    again = _remediate(gd_world, headers)
    assert again["counts"] == {K2: K2_TRUTH_COUNT, K9: K9_TRUTH_COUNT}
    assert again["voided_certs"] == []
    assert again["corrected_cert_no"] is None


def test_yi_stamp_gate_refuses_k9_wall_for_k2_lot(gd_world):
    """第四页：出窑合格不得拿 K9 的 1.87 当 K2 的壁厚结论。"""
    headers = gd_world.login_headers()
    client = gd_world.client()

    # 修复前：K2 批次只有按 K9 出具的错证，盖 K2 合格章必须被拦
    r = client.post(
        f"/api/v1/shipping/lots/20/stamp",
        headers=headers,
        json={"stress_mpa": 70.0},
    )
    assert r.status_code == 400, r.text

    # 原子修复后：K2 检定对齐，K2 批次方可盖章，且壁厚依据必须是 K2 的 1.24
    _remediate(gd_world, headers)
    r = client.post(
        f"/api/v1/shipping/lots/20/stamp",
        headers=headers,
        json={"stress_mpa": 70.0},
    )
    assert r.status_code == 200, r.text
    basis = r.json().get("wall_basis") or {}
    assert basis.get("slot_code") == K2
    assert basis.get("sample_tube_no") == SAMPLE_NO
    assert float(basis.get("measured_mm")) == 1.24
    assert float(basis.get("measured_mm")) != K9_WALL_MM
    assert basis.get("cert_no", "").startswith(f"JC-{SAMPLE_NO}-{K2}-")

    lot = gd_world.query_one("SELECT stamp_applied, ship_status FROM ship_lots WHERE id = 20")
    assert lot["stamp_applied"] == 1 and lot["ship_status"] == "stamped"

    # K9 批次不能借 Q-12 的 K2 检定放行：K9 没有对齐自身源窑的有效检定
    r9 = client.post(
        f"/api/v1/shipping/lots/21/stamp",
        headers=headers,
        json={"stress_mpa": 68.0},
    )
    assert r9.status_code == 400, r9.text


def test_yi_anneal_curve_run_follows_source_kiln(gd_world):
    """第五页：Q-12 的机次归属跟着源窑 K2，退火曲线是 K2 机次那条（520℃ 段）。"""
    headers = gd_world.login_headers()
    client = gd_world.client()

    detail = client.get(f"/api/v1/samples/{SAMPLE_NO}", headers=headers).json()
    assert detail["source_run_id"] == 20
    assert detail["source_run_code"] == K2_RUN_CODE

    k2_curves = client.get("/api/v1/anneal/runs/20/curves", headers=headers).json()["items"]
    setpoints = {float(c["setpoint_celsius"]) for c in k2_curves}
    assert K2_CURVE_MARK_SETPOINT in setpoints

    k9_curves = client.get("/api/v1/anneal/runs/21/curves", headers=headers).json()["items"]
    k9_setpoints = {float(c["setpoint_celsius"]) for c in k9_curves}
    assert K9_CURVE_MARK_SETPOINT in k9_setpoints
    assert K2_CURVE_MARK_SETPOINT not in k9_setpoints

    # 修复升正的 K2 检定书机次必须挂 K2 机次，而不是错挂时的 K9 机次
    _remediate(gd_world, headers)
    detail = client.get(f"/api/v1/samples/{SAMPLE_NO}", headers=headers).json()
    k2_cert = next(
        c for c in detail["certs"]
        if c["status"] == "issued" and c["source_aligned"] == 1 and c["kiln_slot_code"] == K2
    )
    assert k2_cert["run_id"] == 20
