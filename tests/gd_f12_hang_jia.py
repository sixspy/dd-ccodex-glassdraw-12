"""gd_f12_hang_jia.py —— 失败测甲（甲写法：样管号与源窑外键同事务绑定）。

核查对象：测厚联检服务里的样管挂接写路径。
口径：样管 Q-12 的原窑位是 K2；把它挂向邻窑 K9 属于跨窑错挂，
必须在同一数据库事务内被源窑外键/校验拦下并回滚——正式挂接零改，
绝不能把跨窑挂接写成 Q-12 的源窑。
"""
from __future__ import annotations

import threading

import pytest

from backend.gauges import service as gauge_svc
from gd_f12_support import (
    K2,
    K2_WALL_MM,
    K9,
    K9_WALL_MM,
    SAMPLE_NO,
    WRONG_CERT_NO,
)

pytestmark = pytest.mark.gd_f12


def test_reproduce_fixture_q12_origin_is_k2(gd_world):
    """复现夹具本身必须成立：Q-12 源窑 K2，中毒计数 K2=20 / K9=16，错挂行在 K9。"""
    master = gd_world.query_one(
        "SELECT * FROM sample_tubes WHERE sample_tube_no = ?", (SAMPLE_NO,)
    )
    assert master is not None
    assert master["source_slot_code"] == K2
    assert master["origin_wall_mm"] == K2_WALL_MM

    k2 = gd_world.query_one("SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K2,))
    k9 = gd_world.query_one("SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K9,))
    assert k2["occupied_count"] == 20  # 被挪走一支
    assert k9["occupied_count"] == 16  # 多挂一支

    wrong = gd_world.query_one(
        "SELECT * FROM wall_gauges WHERE sample_tube_no = ? AND kiln_slot_code = ?",
        (SAMPLE_NO, K9),
    )
    assert wrong is not None
    assert wrong["measured_mm"] == K9_WALL_MM
    assert wrong["sample_returned"] == 0

    cert = gd_world.query_one(
        "SELECT * FROM verification_certs WHERE cert_no = ?", (WRONG_CERT_NO,)
    )
    assert cert is not None and cert["kiln_slot_code"] == K9 and cert["status"] == "issued"


def test_jia_cross_kiln_hang_to_k9_is_rolled_back(gd_world):
    """测甲核心：测厚联检服务不得把 Q-12→K9 的跨窑挂接写成源窑（事务回滚、零新增）。"""
    before = gd_world.query_one(
        "SELECT COUNT(*) AS c, MAX(id) AS max_id FROM wall_gauges "
        "WHERE sample_tube_no = ? AND kiln_slot_code = ?",
        (SAMPLE_NO, K9),
    )

    result = gauge_svc.record_gauge_reading(
        SAMPLE_NO, K9, K9_WALL_MM, True, inspector_id=2
    )

    assert result.get("ok") is False, f"跨窑错挂必须被拒绝，实际放行：{result}"
    assert result.get("code") == "CROSS_KILN_MIS_HANG"
    assert result.get("true_slot_code") == K2
    assert result.get("attempted_slot_code") == K9

    # 正式挂接零改：K9 下仍是夹具里那一条历史错挂行，没有新增写入
    after = gd_world.query_one(
        "SELECT COUNT(*) AS c, MAX(id) AS max_id FROM wall_gauges "
        "WHERE sample_tube_no = ? AND kiln_slot_code = ?",
        (SAMPLE_NO, K9),
    )
    assert after["c"] == before["c"] == 1
    assert after["max_id"] == before["max_id"] == 101

    # 权威源窑外键纹丝不动
    master = gd_world.query_one(
        "SELECT source_slot_code, bind_state FROM sample_tubes WHERE sample_tube_no = ?",
        (SAMPLE_NO,),
    )
    assert master["source_slot_code"] == K2


def test_jia_http_hang_endpoint_rejects_k9(gd_world):
    """同一写路径的 HTTP 入口 /gauges/hang 对 K9 双请求也必须 400 回滚。"""
    headers = gd_world.login_headers()
    client = gd_world.client()
    r = client.post(
        "/api/v1/gauges/hang",
        headers=headers,
        json={"sample_tube_no": SAMPLE_NO, "kiln_slot_code": K9, "measured_mm": K9_WALL_MM},
    )
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("code") == "CROSS_KILN_MIS_HANG"
    assert detail.get("true_slot_code") == K2


def test_jia_hang_q12_back_to_k2_commits(gd_world):
    """Q-12 挂回原窑 K2 是唯一合法正式挂接，应同事务落库且源窑归一为 K2。"""
    result = gauge_svc.record_gauge_reading(
        SAMPLE_NO, K2, K2_WALL_MM, True, inspector_id=2
    )
    assert result.get("ok") is True, result
    gauge = result["gauge"]
    assert gauge["sample_tube_no"] == SAMPLE_NO
    assert gauge["kiln_slot_code"] == K2
    assert gauge.get("source_slot_code") == K2
    assert float(gauge["measured_mm"]) == K2_WALL_MM

    row = gd_world.query_one(
        "SELECT * FROM wall_gauges WHERE id = ?", (gauge["id"],)
    )
    assert row["kiln_slot_code"] == K2
    assert row["source_slot_code"] == K2
    assert row["bind_status"] == "formal"


def test_jia_single_binding_path_no_shadow_contradiction(gd_world):
    """只走甲写法一条绑定写路径：不得出现 K9 正式挂接与 K2 影子层并存的矛盾态。"""
    # 先制造一次被拒的 K9，再合法挂回 K2
    blocked = gauge_svc.record_gauge_reading(SAMPLE_NO, K9, K9_WALL_MM, True, 2)
    assert blocked["ok"] is False
    ok = gauge_svc.record_gauge_reading(SAMPLE_NO, K2, K2_WALL_MM, True, 2)
    assert ok["ok"] is True

    # 不存在影子挂接表；既有 shadow_holds（错发扣留）与 Q-12 无关
    tables = [r["name"] for r in gd_world.query(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )]
    assert "sample_shadow_hangs" not in tables
    assert gd_world.query_one("SELECT COUNT(*) AS c FROM shadow_holds")["c"] == 0

    # 正式视图里 Q-12 的权威源窑只有 K2 一个值
    masters = gd_world.query(
        "SELECT DISTINCT source_slot_code FROM sample_tubes WHERE sample_tube_no = ?",
        (SAMPLE_NO,),
    )
    assert [r["source_slot_code"] for r in masters] == [K2]


def test_jia_rejected_attempt_is_audited_but_not_bound(gd_world):
    """被回滚的跨窑尝试只进编年留痕（独立审计），不产生任何正式挂接/计数变动。"""
    k2_before = gd_world.query_one(
        "SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K2,)
    )["occupied_count"]
    k9_before = gd_world.query_one(
        "SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K9,)
    )["occupied_count"]

    result = gauge_svc.record_gauge_reading(SAMPLE_NO, K9, K9_WALL_MM, True, 2)
    assert result["ok"] is False

    k2_after = gd_world.query_one(
        "SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K2,)
    )["occupied_count"]
    k9_after = gd_world.query_one(
        "SELECT occupied_count FROM kiln_slots WHERE slot_code = ?", (K9,)
    )["occupied_count"]
    assert (k2_after, k9_after) == (k2_before, k9_before)

    entries = gd_world.query(
        "SELECT entry_type FROM chronicle_entries WHERE sample_tube_no = ? "
        "AND entry_type = 'HANG_CROSS_KILN_REJECTED'",
        (SAMPLE_NO,),
    )
    assert entries, "跨窑被拒应留编年审计痕迹"
