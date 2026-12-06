#!/usr/bin/env python3
"""race_gd_f12_hang.py —— glassdraw-12 并发双请求复现与五页验收脚本。

用并发双请求把同一支样管 Q-12 同时挂向 K2（原窑位）与 K9（邻窑），
验证：
  1. 两笔不会都挂接成功（K2 成功 / K9 跨窑回滚）；
  2. 原子修复后，测厚联检、窑位占用、总览看板、出窑合格、退火曲线五页
     的源窑/支数/壁厚依据/机次全部指向 K2；K9 的 1.87 不得进入 K2 结论。

运行：
  .venv/bin/python race_gd_f12_hang.py                     # 自举临时库 + 进程内 uvicorn
  GLASSDRAW_BASE_URL=http://127.0.0.1:13411 python race_gd_f12_hang.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tests"))

import gd_f12_support as sup  # noqa: E402

BASE_URL = os.environ.get("GLASSDRAW_BASE_URL", "").rstrip("/")
PORT = int(os.environ.get("GLASSDRAW_RACE_PORT", "13423"))

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def http(method: str, path: str, token: str | None = None, body: dict | None = None,
         base: str = BASE_URL, timeout: int = 30) -> tuple[int, dict]:
    url = base + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp else ""
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}
    except Exception as exc:  # 连接失败等
        return 0, {"error": repr(exc)}


def wait_health(base: str, tries: int = 120) -> bool:
    for _ in range(tries):
        status, _ = http("GET", "/api/health", base=base, timeout=5)
        if status == 200:
            return True
        time.sleep(0.1)
    return False


def bootstrap_server():
    """用 gd_f12 复现夹具建临时库，并在守护线程里起 uvicorn。"""
    world = sup.Gd12World().setup_incident()
    import uvicorn
    from backend.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="gd12-uvicorn", daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{PORT}"
    if not wait_health(base):
        raise RuntimeError("进程内 uvicorn 未就绪")
    print(f"[boot] 复现夹具库：{world.db_path}")
    print(f"[boot] 进程内服务：{base}")
    return base, world


def login(base: str, username: str = "op01", password: str = "op01") -> str:
    status, body = http("POST", "/api/v1/auth/login",
                        body={"username": username, "password": password}, base=base)
    assert status == 200, f"登录失败({username})：{status} {body}"
    return body["token"]


def run(base: str) -> int:
    q = sup.SAMPLE_NO
    k2, k9 = sup.TRUE_SLOT, sup.WRONG_SLOT
    token = login(base)
    auth = {"Authorization": f"Bearer {token}"}  # 仅用于说明；http() 自行带 token

    # ---- 争用：屏障对齐的并发双请求，同一支 Q-12 挂向 K2 / K9 ---------------
    barrier = threading.Barrier(2)

    def hang(slot: str, mm: float) -> tuple[int, dict]:
        barrier.wait(timeout=15)
        return http("POST", "/api/v1/gauges/hang", token,
                    {"sample_tube_no": q, "kiln_slot_code": slot, "measured_mm": mm}, base)

    print("\n== 争用阶段：Q-12 并发挂向 K2 与 K9 ==")
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_k2 = pool.submit(hang, k2, sup.K2_WALL_MM)
        f_k9 = pool.submit(hang, k9, sup.K9_WALL_MM)
        s_k2, b_k2 = f_k2.result(timeout=60)
        s_k9, b_k9 = f_k9.result(timeout=60)
    print(f"  K2 保存 -> HTTP {s_k2}: {json.dumps(b_k2, ensure_ascii=False)[:220]}")
    print(f"  K9 保存 -> HTTP {s_k9}: {json.dumps(b_k9, ensure_ascii=False)[:220]}")

    check("race: K2 原窑保存成功(200)", s_k2 == 200, f"status={s_k2}")
    k9_detail = b_k9.get("detail") if isinstance(b_k9, dict) else None
    check("race: K9 跨窑保存被回滚(400 CROSS_KILN_MIS_HANG)",
          s_k9 == 400 and isinstance(k9_detail, dict) and k9_detail.get("code") == "CROSS_KILN_MIS_HANG",
          f"status={s_k9} detail={k9_detail}")
    check("race: 两笔未同时挂接成功", not (s_k2 == 200 and s_k9 == 200))

    # ---- 原子修复：隔离错挂行 + 作废 K9 错证 + 计数对齐 + 升正 K2 检定 ------
    print("\n== 修复阶段：原子纠正错挂 ==")
    s, body = http("POST", f"/api/v1/samples/{q}/remediate", token, {"actor": "race-script"}, base)
    check("remediate: 原子修复返回 200", s == 200, f"status={s} {str(body)[:200]}")
    counts = body.get("counts") or {}
    check("remediate: K2=21 且 K9=15 同时对齐",
          counts.get(k2) == sup.K2_TRUTH_COUNT and counts.get(k9) == sup.K9_TRUTH_COUNT,
          f"counts={counts}")
    check("remediate: K9 错证已作废", sup.WRONG_CERT_NO in (body.get("voided_certs") or []),
          str(body.get("voided_certs")))
    cert_no = body.get("corrected_cert_no") or ""
    check("remediate: K2 升正检定书已出具", cert_no.startswith(f"JC-{q}-{k2}-"), cert_no)

    # ---- 五页顺序验收 -------------------------------------------------------
    print("\n== 五页一致性验收 ==")

    # 第 1 页：测厚联检上的样管窑位
    s, wall = http("GET", "/api/v1/gauges/wall", token, base=base)
    q12_rows = [r for r in wall.get("items", []) if r.get("sample_tube_no") == q]
    page1_source_ok = bool(q12_rows) and all(r.get("source_slot_code") == k2 for r in q12_rows)
    k9_rows = [r for r in q12_rows if r.get("kiln_slot_code") == k9]
    page1_quarantine_ok = all(r.get("quarantined") for r in k9_rows) and bool(k9_rows)
    check("第1页 测厚联检: Q-12 源窑显示 K2", s == 200 and page1_source_ok,
          f"rows={[(r.get('kiln_slot_code'), r.get('source_slot_code'), r.get('bind_status')) for r in q12_rows]}")
    check("第1页 测厚联检: K9 历史错挂行已隔离不计源窑", page1_quarantine_ok)

    # 第 2 页：窑位占用里 K2 和 K9 的支数
    s, slots_body = http("GET", "/api/v1/shipping/slots", token, base=base)
    slot_map = {x["slot_code"]: x for x in slots_body.get("items", [])}
    check("第2页 窑位占用: K2=21 支", s == 200 and slot_map.get(k2, {}).get("occupied_count") == 21,
          str(slot_map.get(k2)))
    check("第2页 窑位占用: K9=15 支", slot_map.get(k9, {}).get("occupied_count") == 15,
          str(slot_map.get(k9)))

    # 窑位锁服务：K2 占用牌同一窑位双路争抢只有持牌人成功，K2/K9 互不影响
    s_lock, lock_ok = http("POST", "/api/v1/mutex/slot/acquire", token,
                           {"slot_code": k2, "ttl_seconds": 120}, base)
    check("第2页 窑位锁: op01 领取 K2 占用牌成功", s_lock == 200 and bool(lock_ok.get("token")),
          f"status={s_lock}")
    qc = login(base, "qc02", "qc02")
    s_deny, deny_body = http("POST", "/api/v1/mutex/slot/acquire", qc,
                             {"slot_code": k2, "ttl_seconds": 120}, base)
    check("第2页 窑位锁: qc02 争抢 K2 被 409 拒绝", s_deny == 409,
          f"status={s_deny} detail={deny_body.get('detail') if isinstance(deny_body, dict) else deny_body}")
    s_k9lock, _ = http("POST", "/api/v1/mutex/slot/acquire", token,
                       {"slot_code": k9, "ttl_seconds": 120}, base)
    check("第2页 窑位锁: K9 占用牌可独立领取（邻窑不互锁）", s_k9lock == 200, f"status={s_k9lock}")
    s_rel, _ = http("POST", "/api/v1/mutex/slot/release", qc, {"slot_code": k2}, base)
    check("第2页 窑位锁: 非持牌人释放 K2 被 403", s_rel == 403, f"status={s_rel}")
    s_rel2, _ = http("POST", "/api/v1/mutex/slot/release", token, {"slot_code": k2}, base)
    check("第2页 窑位锁: 持牌人释放 K2 成功", s_rel2 == 200, f"status={s_rel2}")

    # 第 3 页：总览看板的待检数/窑位口径
    s, stats = http("GET", "/api/v1/shipping/stats", token, base=base)
    stat_map = {x["slot_code"]: x for x in stats.get("slots", [])}
    dashboard_ok = (
        s == 200
        and stat_map.get(k2, {}).get("occupied_count") == 21
        and stat_map.get(k9, {}).get("occupied_count") == 15
        and "pending_inspect" in stat_map.get(k2, {})
        and "pending_inspect" in stat_map.get(k9, {})
    )
    check("第3页 总览看板: K2/K9 支数与待检字段一致", dashboard_ok,
          f"K2={stat_map.get(k2)} K9={stat_map.get(k9)}")

    # 第 4 页：出窑合格是否拿错窑壁厚（修复已完成，K2 批次应凭 K2 检定盖章）
    s_stamp, stamp = http("POST", "/api/v1/shipping/lots/20/stamp", token,
                          {"stress_mpa": 70.0}, base)
    basis = stamp.get("wall_basis") or {}
    check("第4页 出窑合格: K2 批次盖章成功", s_stamp == 200, f"status={s_stamp} {str(stamp)[:200]}")
    check("第4页 出窑合格: 壁厚依据是 K2 的 1.24 而非 K9 的 1.87",
          basis.get("slot_code") == k2 and float(basis.get("measured_mm") or 0) == sup.K2_WALL_MM,
          str(basis))
    s_k9lot, k9stamp = http("POST", "/api/v1/shipping/lots/21/stamp", token,
                            {"stress_mpa": 68.0}, base)
    check("第4页 出窑合格: K9 批次不得借 K2 结论放行", s_k9lot == 400,
          f"status={s_k9lot}")

    # 第 5 页：退火曲线上这支管子的机次
    s, detail = http("GET", f"/api/v1/samples/{q}", token, base=base)
    run_code_ok = detail.get("source_run_code") == sup.K2_RUN_CODE
    s, curves = http("GET", f"/api/v1/anneal/runs/{detail.get('source_run_id')}/curves", token, base=base)
    setpoints = {float(c["setpoint_celsius"]) for c in curves.get("items", [])}
    check("第5页 退火曲线: Q-12 机次归属 K2 机次", s == 200 and run_code_ok,
          f"run={detail.get('source_run_id')}/{detail.get('source_run_code')}")
    check("第5页 退火曲线: 曲线含 K2 识别段 520℃（非 K9 的 470℃）",
          sup.K2_CURVE_MARK_SETPOINT in setpoints and sup.K9_CURVE_MARK_SETPOINT not in setpoints,
          f"setpoints={sorted(setpoints)}")

    # 编年留痕可追
    s, chron = http("GET", f"/api/v1/chronicle/entries?sample_tube_no={q}", token, base=base)
    types = {e["entry_type"] for e in chron.get("items", [])}
    check("编年审计: 错挂/作废/升正/修复留痕齐全",
          {"SAMPLE_HANG_MISBIND", "VERIFY_CERT_ISSUED", "VERIFY_CERT_VOIDED",
           "VERIFY_CERT_CORRECTED", "INCIDENT_REMEDIATED"} <= types,
          f"types={sorted(types)}")

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n" + "=" * 64)
    print(f"race_gd_f12_hang 验收：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    if failed:
        print("失败项：")
        for name in failed:
            print("  -", name)
        return 1
    print("全部通过：Q-12 已唯一挂回 K2，五页源窑一致，错窑壁厚未放行。")
    return 0


def main() -> int:
    world = None
    if BASE_URL:
        base = BASE_URL
        print(f"[boot] 使用外部服务：{base}")
        if not wait_health(base):
            print(f"[error] 无法连接 {base}（可先启动 uvicorn 或 docker compose）")
            return 2
    else:
        base, world = bootstrap_server()
    try:
        return run(base)
    finally:
        if world is not None:
            world.close()


if __name__ == "__main__":
    raise SystemExit(main())
