# 玻璃拉管退火台（32-glassdraw）

**所属领域**：应用开发 · **子方向**：全栈

退火台业务覆盖炉温开次向导、退火曲线段控、测厚联检、出窑合格章与窑位占用。前端为左侧导航 + 多步表单向导（淡钢蓝主题），后端按 `furnace` / `anneal` / `gauges` / `shipping` 子包划分 API。

## 一键起环境

```bash
docker compose up -d --build
```

浏览器访问：<http://localhost:13411>

默认登录：**op01 / op01**

## 本地开发

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
set GLASSDRAW_DB=data\glassdraw.db
python -m uvicorn backend.main:app --reload --port 13411
```

## 测试

```bash
pytest
```

## glassdraw-12：样管号跨窑错挂致错源检定

主线：样管 **Q-12** 原窑位为 **K2**，测厚联检页错挂到邻窑 **K9**，
源窑检定书按 K9（壁厚 1.87）出具，导致 K2 待检/支数少一支、K9 多一支，
出窑合格会拿错窑壁厚放行。

- 复现夹具：`tests/gd_f12_support.py`（隔离临时库，原样写入 K2/K9、Q-12 主档、
  K9 错挂行、`JC-Q12-K9-001` 错证、编年留痕与 K2/K9 批次；中毒计数 K2=20/K9=16）。
- 红测（先见红再改码）：

```bash
pytest tests/gd_f12_hang_jia.py tests/gd_f12_src_yi.py tests/gd_f12_hang_race.py
```

  三个文件分别钉死：测厚联检服务的事务绑定（甲写法）、联检页/看板的源窑显示、
  K2/K9 并发双保存不得两笔成功。
- 修复口径（只走一条绑定写路径，甲写法）：
  - `POST /api/v1/gauges/hang` 与 `POST /api/v1/gauges/wall` 都经
    `backend/samples/service.py::bind_hang`：样管号与源窑外键在同一
    `BEGIN IMMEDIATE` 事务内绑定；跨窑（Q-12→K9）即回滚，正式挂接零改，
    仅写 `HANG_CROSS_KILN_REJECTED` 编年痕迹。
  - `POST /api/v1/samples/Q-12/remediate` 在单事务内隔离 K9 错挂行、
    作废 K9 错证、K2+1/K9−1 同笔对齐（20/16 → 21/15）、按 K2 壁厚 1.24
    原子升正 `JC-Q-12-K2-*` 检定并补编年。
  - 出窑盖章 `apply_pass_stamp` 增加源窑壁厚对齐闸：K2 批次只认 K2 对齐检定，
    返回 `wall_basis={slot_code:K2, measured_mm:1.24, ...}`；K9 批次不得借 K2 结论。
  - 机次归属随源窑：Q-12 → `FR-GD12-K2`（退火曲线含 520℃ 识别段，非 K9 的 470℃）。
  - 读模型（`/gauges/wall`、`/shipping/slots`、`/shipping/stats`、`/samples/Q-12`、
    `/chronicle/entries`）统一以 `sample_tubes.source_slot_code` 为权威源窑。
- 并发双请求 + 五页顺序验收脚本：

```bash
python race_gd_f12_hang.py                      # 自举临时库 + 进程内 uvicorn
GLASSDRAW_BASE_URL=http://127.0.0.1:13411 python race_gd_f12_hang.py
```

  脚本按「测厚联检样管窑位 → 窑位占用 K2/K9 支数 → 总览看板待检 →
  出窑合格壁厚依据 → 退火曲线机次」五页逐项核对，全部通过退出码 0。

## API 前缀

- `/api/v1/furnace/...` 炉温机次
- `/api/v1/anneal/...` 退火曲线
- `/api/v1/gauges/...` 测厚联检
- `/api/v1/shipping/...` 出窑与窑位

切口说明见 `CUTS.md`。