"""gd_f12_hang_race.py —— 争用失败测。

同一支样管 Q-12 在同一时刻被两个保存请求分别挂向 K2（原窑）与 K9（邻窑）。
核查：两笔不得都改成挂接成功；数据库里不得出现第二笔 Q-12→K9 正式挂接；
最终权威源窑只能是 K2。并发用屏障对齐后在多线程里走真实服务写路径
（各自独立 SQLite 连接 + 事务），race_gd_f12_hang.py 则在 HTTP 层用双请求复现。
"""
from __future__ import annotations

import threading

import pytest

from backend.gauges import service as gauge_svc
from gd_f12_support import K2, K2_WALL_MM, K9, K9_WALL_MM, SAMPLE_NO

pytestmark = pytest.mark.gd_f12


def _concurrent_hangs(gd_world, slots):
    barrier = threading.Barrier(len(slots))
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def worker(idx: int, slot: str) -> None:
        try:
            barrier.wait(timeout=10)
            mm = K2_WALL_MM if slot == K2 else K9_WALL_MM
            results[f"{idx}:{slot}"] = gauge_svc.record_gauge_reading(
                SAMPLE_NO, slot, mm, True, inspector_id=2
            )
        except BaseException as exc:  # noqa: BLE001 - 收集到主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(i, slot), name=f"hang-{i}-{slot}")
        for i, slot in enumerate(slots)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, f"并发写出现异常：{errors!r}"
    assert all(not t.is_alive() for t in threads), "并发线程超时未结束"
    return results


def test_race_k2_save_and_k9_save_not_both_success(gd_world):
    """K2 保存与 K9 保存同时提交：只有 K2（原窑）一笔成功，K9 必须回滚失败。"""
    results = _concurrent_hangs(gd_world, [K2, K9])

    k2_res = results[f"0:{K2}"]
    k9_res = results[f"1:{K9}"]
    assert k2_res.get("ok") is True, f"K2 原窑挂接应成功：{k2_res}"
    assert k9_res.get("ok") is False, f"K9 跨窑挂接不得成功：{k9_res}"
    assert k9_res.get("code") == "CROSS_KILN_MIS_HANG"

    successes = [r for r in results.values() if r.get("ok")]
    assert len(successes) == 1, f"两笔都改成挂接成功了：{results}"

    # 终态：权威源窑 K2；K9 没有新增正式挂接（夹具历史行 id=101 之外零新增）
    master = gd_world.query_one(
        "SELECT source_slot_code FROM sample_tubes WHERE sample_tube_no = ?", (SAMPLE_NO,)
    )
    assert master["source_slot_code"] == K2
    new_k9 = gd_world.query_one(
        "SELECT COUNT(*) AS c FROM wall_gauges "
        "WHERE sample_tube_no = ? AND kiln_slot_code = ? AND id > 101",
        (SAMPLE_NO, K9),
    )
    assert new_k9["c"] == 0
    k2_formal = gd_world.query_one(
        "SELECT COUNT(*) AS c FROM wall_gauges "
        "WHERE sample_tube_no = ? AND kiln_slot_code = ? AND bind_status = 'formal'",
        (SAMPLE_NO, K2),
    )
    assert k2_formal["c"] >= 1


def test_race_six_concurrent_hangs_alternating_kilns(gd_world):
    """放大争用：3 笔 K2 + 3 笔 K9 同时提交，K9 全部回滚、K2 全部落正式挂接。"""
    results = _concurrent_hangs(gd_world, [K2, K9, K2, K9, K2, K9])

    for key, res in results.items():
        slot = key.split(":", 1)[1]
        if slot == K2:
            assert res.get("ok") is True, (key, res)
        else:
            assert res.get("ok") is False and res.get("code") == "CROSS_KILN_MIS_HANG", (key, res)

    assert gd_world.query_one(
        "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_tube_no = ? AND kiln_slot_code = ? AND id > 101",
        (SAMPLE_NO, K9),
    )["c"] == 0
    assert gd_world.query_one(
        "SELECT COUNT(*) AS c FROM wall_gauges "
        "WHERE sample_tube_no = ? AND source_slot_code = ? AND bind_status = 'formal'",
        (SAMPLE_NO, K2),
    )["c"] == 3

    # 计数不被并发挂接路径改动（计数对齐只发生在原子修复里）
    counts = {
        r["slot_code"]: r["occupied_count"]
        for r in gd_world.query(
            "SELECT slot_code, occupied_count FROM kiln_slots WHERE slot_code IN (?,?)", (K2, K9)
        )
    }
    assert counts == {K2: 20, K9: 16}
