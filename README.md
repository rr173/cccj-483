# FlockLab：植绒色阶补做、跨机交接、领退料追批与报废样布裁拼展板

一个仅使用 Python 标准库、SQLite 和 HTTP 的可运行原型。它把**工单台、加工设备甲、加工设备乙**实现为三个可以独立启动/停止的进程，每个进程使用自己的 SQLite 数据库；不连接任何实体设备。工单台另含一套**裁拼服务**：把收回的报废样布（及未发运旧展板）的完好矩形裁片分配、旋转、拼成本批展板，并处理复测溯源、确认幂等、并发争用与发运冻结。

## 1. 一键运行完整例子

```bash
cd /workspace
python3 run_example.py          # 色阶补做/跨机交接（62 项断言）
python3 run_powder_example.py   # 领退料/混料槽/停用追批（81 项断言）
python3 run_cutting_example.py  # 报废样布裁拼展板/复测溯源/并发确认（61 项断言）
# 或
./scripts/run_demo.sh
./scripts/run_powder_demo.sh
./scripts/run_cutting_demo.sh
```

脚本会：

1. 在 `runtime/demo/` 下创建三个独立数据库；
2. 以三个独立 OS 子进程启动工单台、设备甲、设备乙（端口自动选择）；
3. 建图案、派批、领取、停掉工单台、离线压层、记录废片；
4. 重启工单台并尝试重排已领批；
5. 封样、交接、迟到回执、目标接收与哈希核对；
6. QC 局部厚度订正、可行性判断、乙机续压；
7. 交付、迟到 QC 最新偏差、在制布改目标；
8. 断言全部不变量，最后停止三个进程。

裁拼例子 `run_cutting_example.py` 只启动**一个工单台进程**（裁拼业务全部在工单台完成），在 `runtime/cutting-demo/` 下复现：

1. 登记三块带设备封样清单的报废样布与允许留用格位（含厚度为零的裸布），已交付样布被拒；
2. 第一批 3 块展板、4 个铺满槽位在两块样布间分配互不重叠的矩形裁片（含 R90 旋转与留空格填充）；
3. 确认整批：同号重试返回原结果、同号改内容拒绝、源件留缺口；
4. 从未发运旧展板再裁一块并旋转拼出新展板，出处链跨两次裁切；
5. 拼不齐批次给出逐槽原因；厚度漂移导致确认失败后重新排成功；
6. 两个并行确认争用同一片 1×1 布，恰有一方取走；
7. 迟到复测按最初样布编号+原始格位传到经过再裁/旋转的展板；发运冻结当时偏差，查询同时给出最新偏差；更正复测以最后接受为准；
8. 重启工单台后账、链与幂等重试全部保留；共 61 项断言。

最近一次验证结果：

```text
python3 -m unittest discover -s tests
Ran 23 tests ... OK

python3 run_example.py
Ran 5 tests ... OK
ALL CHECKS PASSED: 62 assertions
Report: /workspace/runtime/demo/demo-report.txt

python3 run_powder_example.py
ALL POWDER CHECKS PASSED: 81 assertions
Report: /workspace/runtime/powder-demo/powder-demo-report.txt

python3 run_cutting_example.py
ALL CUTTING CHECKS PASSED: 61 assertions
Report: /workspace/runtime/cutting-demo/cutting-demo-report.txt
```

单元测试也可单独运行：

```bash
python3 -m unittest discover -s tests -v
```

## 2. 三个独立进程

| 角色 | 入口 | 示例端口 | 数据库 |
|---|---|---:|---|
| 工单台 `workorder` | `python -m flocklab.server --role workorder` | 18080 | `runtime/manual/workorder.db` |
| 设备甲 `device-a` | `python -m flocklab.server --role device --device-config configs/device_a.json` | 18081 | `runtime/manual/device_a.db` |
| 设备乙 `device-b` | `python -m flocklab.server --role device --device-config configs/device_b.json` | 18082 | `runtime/manual/device_b.db` |

手动启停整组服务：

```bash
./scripts/start_services.sh
./scripts/stop_services.sh
```

也可以在三个终端分别启动：

```bash
cd /workspace

python3 -m flocklab.server --role workorder \
  --db runtime/manual/workorder.db --host 127.0.0.1 --port 18080

python3 -m flocklab.server --role device \
  --db runtime/manual/device_a.db --host 127.0.0.1 --port 18081 \
  --device-config configs/device_a.json \
  --workorder-url http://127.0.0.1:18080

python3 -m flocklab.server --role device \
  --db runtime/manual/device_b.db --host 127.0.0.1 --port 18082 \
  --device-config configs/device_b.json \
  --workorder-url http://127.0.0.1:18080
```

每个进程都有 `GET /health`。停止进程即可停止该设备/工单台；其 SQLite 数据仍保留在各自数据库中。

## 3. 网格、厚度与统一坐标

### 图案

图案由整数网格 `width × height` 和指定格的厚度区间组成：

```json
{
  "pattern_id": "P-LSCALE",
  "width": 5,
  "height": 5,
  "cells": [
    {"x": 0, "y": 1, "min": 1, "max": 2},
    {"x": 3, "y": 1, "min": 3, "max": 3}
  ]
}
```

未在 `cells` 中出现的格子自动视为留空格：

```text
lower = 0, upper = 0
```

因此任何正厚度压层落到留空格，都会使原图案不可能合规；例子中的 `CL-W01` 即在 `(0,0)/(1,0)` 误压后登记废片。

### 设备能力

- 甲机 `DEV-A`：模板 `T-H2` 是横向双格 `[(0,0),(1,0)]`，整数厚度 `1`，可用朝向 `[0]`。
- 乙机 `DEV-B`：模板 `T-H3` 是横向三格 `[(0,0),(1,0),(2,0)]`，整数厚度 `1`，可用朝向 `[90]`。

### 坐标换算

每次压层先展开模板格，再按以下顺序换算到样布统一坐标：

1. 可选模板镜面翻转（仅可行性分析中的未来能力，当前设备实际压层不开放）；
2. 顺时针旋转 `0/90/180/270`；
3. 加放置原点 `(origin_x, origin_y)`；
4. 若 `face="back"`，按布宽做面镜像：`ux = cloth_width - 1 - px`，`uy = py`。

例如乙机的横向三格模板在 `orientation=90`、原点 `(4,2)` 下，统一坐标为：

```text
(0,0) -> (4,2)
(1,0) -> (4,3)
(2,0) -> (4,4)
```

甲机对 `CL-002` 的反面压层使用 `orientation=0, face=back, origin=(3,1)`，两个模板格最终换算为 `(1,1)` 和 `(0,1)`，与正面压层进入同一套累计厚度。

实际累计值为：

```text
统一坐标实际厚度 = 本机 press_layers
                 + 接管清单 inbound_layers（原机已封样的实压）
                 + QC 订正 qc_corrections.delta
```

原始 `press_events/press_layers` 不被 QC 或重排修改；QC 只追加订正账。

## 4. 可执行跨机步骤

`run_example.py` 已把下列步骤全部实现为 HTTP 调用和断言。手工操作时可按同一顺序调用 API。

1. **建图案和样布**
   - `POST /api/patterns`
   - `POST /api/cloths`
2. **工单台派批并指定甲机**
   - `POST /api/batches`
3. **甲机领取已领批快照**
   - `POST http://127.0.0.1:18081/api/batches/claim`，body：`{"batch_id":"B-DEMO-A"}`
   - 甲机从工单台读取批次、图案和样布目标，写入自己的 `claimed_batches/cloth_tasks`。
4. **停止工单台，甲机继续离线执行**
   - 停掉 workorder 进程；
   - 甲机 `/api/presses` 仍可压已领批；
   - `POST /api/waste` 登记废片；
   - 所有压痕和废片都在甲机 SQLite 中。
5. **重启工单台并同步离线废片**
   - 重新启动 workorder；
   - `GET /api/waste?cloth_id=CL-W01`；
   - `POST /api/waste-reports`。
6. **拒绝重排已领批**
   - `POST /api/batches/B-DEMO-A/reschedule` 返回 `409 CLAIMED_BATCH_IMMUTABLE`；
   - 压痕、废片、交接计数不变。
7. **原机封样**
   - `POST /api/cloths/CL-001/seal`；
   - 生成包含全部原实压格层和 SHA-256 哈希的 manifest；
   - 甲机再压同一布返回 `409 CLOTH_SEALED`。
8. **工单台建立交接单**
   - `POST /api/handoffs`，把甲机 manifest 交给 `DEV-B`。
9. **迟到接管回执不解锁**
   - `POST /api/handoffs/H-C1/receipts` 登记 `late=true` 的回执；
   - 乙机在未接收/未核对时压层返回 `404 CLOTH_TASK_NOT_FOUND` 或接收后返回 `409 HANDOFF_NOT_VERIFIED`。
10. **目标机接收并核对原实压**
    - `POST http://127.0.0.1:18082/api/handoffs/receive`，提交同一份 manifest；
    - `POST /api/handoffs/verify`；
    - 乙机重算 manifest 哈希，一致后状态才是 `verified`，压层接口才放行。
11. **QC 局部订正并重新评估**
    - `POST /api/qc-corrections`；
    - `GET /api/cloths/CL-002/feasibility?remaining_layers=2&allow_mirror=true`。
12. **新机续压、交付、迟到 QC 与在制改目标**
    - 乙机 `POST /api/presses`；
    - `POST /api/cloths/CL-001/deliver` 自动同步工单台；
    - 交付后 `POST /api/qc-corrections`；
    - `GET /api/cloths/CL-001/deviation` 同时返回原交付偏差和最新偏差；
    - 对仍在制的 `CL-002` 调 `POST /api/cloths/CL-002/retarget`，再调乙机 `POST /api/cloths/CL-002/apply-target`，然后续压交付；
    - 对已交付 `CL-001` 或废片 `CL-W01` 调 retarget，分别返回 `409 DELIVERED_VERSION_LOCKED` / `409 WASTE_CLOTH_LOCKED`。

## 5. 永远无法达标时的位置和原因

可行性分析接口：

```http
POST /api/feasibility/analyze
```

或设备端：

```http
GET /api/cloths/{cloth_id}/feasibility?remaining_layers=2&allow_mirror=true
```

分析同时考虑：

- 样布宽高；
- 模板在每个可用朝向（以及假设未来允许的镜面翻转）下的占位；
- 摆放原点是否越界、是否会压到 `upper=0` 的留空格；
- 当前累计厚度和 QC 订正；
- 剩余压层数及每层整数厚度；
- 模板多格联合约束，并用小型有界搜索寻找最多 `remaining_layers` 次安全压层序列。

例子中的 `CL-IMPOSSIBLE` 是一块 `3×2` 小布，目标格为 `(0,1)` 和 `(2,1)`。乙机模板为长度 3 的横向三格，仅允许 R90；旋转后占位为 `1×3`，高度 3 > 样布高度 2。即使允许未来镜面翻转，镜像也不改变长短边；剩余 2 层没有任何合法摆放。输出明确报告：

```text
不可达标 (0,1)：没有任何合法朝向/镜面/翻面/摆放能覆盖该格；
设备 DEV-B 模板在朝向 90 下占位 1x3，样布仅 3x2……

不可达标 (2,1)：同上。
```

`CL-002` 则展示另一种不可续压：它的原 L 目标需要甲机的横向 R0 才能安全补 `(2,1)/(3,1)`；交接给只有 R90 竖向三格模板的乙机后，覆盖这些内部横向格必然同时压到相邻留空格。局部 QC 把 `(1,1)` 订正为 1 后，可行性结果仍为 `continuable=false`；同批 `CL-001` 因甲机已完成横向部分、乙机只需在 `(4,2)` 连续压两次竖向三格，结果为 `continuable=true`。这就是“局部厚度修正后只有部分样布可续压”。

## 6. 关键不变量

- 三个进程各有 SQLite 文件：`workorder.db`、`device_a.db`、`device_b.db`。
- `press_events/press_layers/waste_pieces/seals/handoffs/inbound_layers/qc_corrections` 均为追加式历史；代码不提供删除或覆盖这些记录的接口。
- 已领取批次不能被 reschedule 覆盖；重排只允许作用于未领取批次。
- 原机封样后，本机压层被 `CLOTH_SEALED` 拒绝。
- 目标机必须有 `status=verified` 的 `inbound_handoffs` 才允许压同一布；普通接管回执不是解锁凭证。
- QC 订正只增加 correction 账目，不创建 press event；例子中断言订正前后压痕事件数不变。
- 交付快照冻结在工单台 `cloths.delivered_snapshot_json` 和 `deliveries` 表；交付后的 QC 只进入 `/api/cloths/{id}/deviation` 的 `latest`。
- 已交付布不能 retarget；废片也不能 retarget。只有未交付、未判废的在制布可以切换到新目标版本，且其原有实压历史保留。

### 粉账不变量

- 所有粉量都是正整数毫克；拨出立即扣工单台可拨库存，设备只可使用**已确认收到**的粉。
- 每台设备只有一个混料槽；槽内均匀混合，任何用途/退料都按比例继承全部原粉来源，分割前后总毫克严格守恒。
- 启用用粉记录后，实压必须实报实扣并同时留下原粉批号成分与统一格位；被拒绝的实压不扣粉、不留压痕。
- 退料在设备侧立即扣除，但工单台确认收货前不计库存；混粉退料另立批号、与原粉分开登记且保留来源。
- 停用后工单台禁止新拨含该批的粉；已确认通知的设备禁止含该批的用粉，未确认设备的离线实压可补报并照样追溯。
- 拨料、接收、加料、实压、退料、上报均为追加式记录，请求号重放不重复记账、同号改内容拒绝；并发写经 `BEGIN IMMEDIATE` 等价于单一先后顺序。

## 7. 领退料与停用追批（粉账）

两台植绒机都从工单台领绒粉，所有重量按**正整数毫克**记账。粉账与生产批次相互独立，按**原粉批号**建账；同一批可分次拨给两台设备。

### 7.1 物料状态机

```text
工单台 powder_lots.available_weight
   │  POST /api/powder/dispatch（拨出即扣可拨库存）
   ▼
powder_order_lines: in_transit（在途，设备不可用）
   │  设备 POST /api/powder/orders/receive（确认收到）
   ▼
设备 powder_inventory（未入槽库存，只可用已确认收到的粉）
   │  POST /api/powder/tank/load（加入唯一混料槽）
   ▼
mixing_tank（均匀混合；每份余粉继承槽内全部原粉来源，直到清空）
   ├─ 实压 /api/presses（启用追踪后实报实扣，留批号+统一格位）
   ├─ POST /api/powder/tank/return（槽内混粉部分退回，本机立即扣）
   └─ POST /api/powder/returns（未入槽粉部分退回，本机立即扣）
        ▼
powder_returns: in_transit → 工单台 /returns/{id}/receive 确认后才计入库存
        ├─ 原粉退回：加回原批号
        └─ 混粉退回：另立 RM-* 混粉批号，与原粉分开登记、保留来源，可再次拨用
```

混料槽成分用 `{原粉批号: 毫克}` 表达；均匀混合后按比例分割（最大余数法保证整数毫克不增不减），所以每次实压、每份退料都能还原到原粉批号。

### 7.2 用粉记录与实压

- `POST /api/powder/tracking {"enabled": true}` 后，每次 `POST /api/presses` 必须带正整数 `usage_weight`；缺报被 `USAGE_WEIGHT_REQUIRED` 拒绝。
- 实压在**同一个立即事务**里写压痕、写 `powder_usage`（原粉批号成分 + 实际压到的统一格位）、扣混料槽。
- 粉不够（`INSUFFICIENT_POWDER`）或槽内含已通知停用批（`BATCH_DEACTIVATED_BLOCKED`）时，在写任何记录前拒绝：**不留压痕、不扣粉，粉仍在槽里**。
- 关闭追踪后产生的旧压层没有用粉记录，封样清单以 `powder_unknown_press_ids` 显式标注“来源未知”，原交接/交付记录保留。

### 7.3 停用通知与离线追批

```text
工单台 POST /api/powder/deactivations 停用原粉批号
   ├─ 工单台立即禁止新拨含该批的原粉/混粉（DISPATCH_BLOCKED_BATCH）
   └─ 设备 POST /api/powder/sync-notices 拉取并确认（ack）
         ├─ 确认前：设备可离线用已领粉，真实实压照实入账
         └─ 确认后：本机拦住一切含该批的用粉
```

设备确认通知时会把本机已有的通知前实压编号回传工单台。`GET /api/powder/trace?batch_id=...` 输出：

- 已确认受影响的**样布、实压、统一格位**（含恢复通信后补报的离线实压）；
- 工单台已知的**涉批库存**与**在途物料**（未接收拨料行、未收货退料）；
- 每台设备的待核状态：**未确认通知**，或**通知生效前实压还未报齐**时标 `pending_verification=true` 并给出原因；
- 已换机/已交付样布仍按原压层追溯（交付快照不变）；未记录用粉的旧压层列为 `unknown_source_presses`。

### 7.4 幂等、重启与并发

- 每个写操作可用显式 `request_id`，不传则回退到业务编号（如 `order_id`、`return_id`、`press_id`）。请求号与内容哈希一起记入各库 `powder_request_log`：同号同内容重放首次响应、不重复记账；**同号改内容返回 409 REQUEST_CONFLICT**。
- 三个进程各自重启后，用原业务编号即可续办；在途单、槽内余粉、通知确认、未上报用粉都在各自 SQLite 中保留。
- 所有写事务以 `BEGIN IMMEDIATE` 开始，实压与加料/退料/停用通知并发时，SQLite 写锁把它们串行成某个完整的先后顺序；演示第 9 步用 5 个并发线程验证扣粉总量与成功实压数严格一致。

### 7.5 本地 HTTP 用法（手工）

```bash
# 工单台：登记原粉、拨料、停用、追批
curl -s localhost:18080/api/powder/lots -d '{"lot_id":"RB-1","weight":1000}'
curl -s localhost:18080/api/powder/dispatch -d '{
  "order_id":"PO-A1","device_id":"DEV-A",
  "lines":[{"lot_id":"RB-1","weight":400}]}'
curl -s localhost:18081/api/powder/orders/receive -d '{"order_id":"PO-A1"}'
curl -s localhost:18081/api/powder/tracking -d '{"enabled":true}'
curl -s localhost:18081/api/powder/tank/load -d '{"lot_id":"RB-1","weight":300}'
curl -s localhost:18081/api/presses -d '{
  "press_id":"P-1","cloth_id":"CL-001","orientation":0,
  "origin_x":0,"origin_y":1,"idempotency_key":"P-1","usage_weight":80}'
curl -s localhost:18080/api/powder/deactivations -d '{"batch_id":"RB-1"}'
curl -s 'localhost:18080/api/powder/trace?batch_id=RB-1'
```

## 8. 裁拼服务：报废样布拼展板（工单台）

教室要用报废样布的完好部分拼一批展板。裁拼服务是工单台内的一套独立账与 HTTP API（`flocklab/cutting.py` 纯领域逻辑 + `flocklab/routes_cutting.py` 路由与事务），**不依赖设备进程**；展板和余料都在工单台处理。它与既有压层/粉账表互不干扰，只在工单台库新增 `cut_*` 表（启动时 `CREATE TABLE IF NOT EXISTS` 自动建表）。

### 8.1 原料登记：封样清单 + 统一坐标 + 允许留用格位

老师把已经收回工单台的报废样布登记为裁拼原料：

```http
POST /api/cut/cloths/register
{
  "cloth_id": "CL-SCRAP-A",                 # 最初的样布编号；复测仍按它登记
  "device_id": "DEV-A",
  "note": "甲机封样的报废色阶样布",
  "manifest": { ... 设备封样清单 flocklab-manifest/1 ... },
  "reuse_cells": [{"x": 1, "y": 0}, ...]   # 老师允许留用的格位（统一坐标）
}
```

- 原料厚度记录直接取自清单的 `manifest.actual_cells`（`[{x,y,thickness}]`，统一坐标、封样实测累计厚度；缺省格厚度为 0），网格尺寸取 `manifest.width/height` 或 `manifest.pattern.width/height`。
- `reuse_cells` 是允许留用的格位白名单；**其中可以包含厚度为 0 的布格**（裸布用来填图案留空格）。不在白名单内的格即使几何上可裁也不会成为候选。
- 同一 `cloth_id` 在旧生产表 `cloths` 中已是 `status='delivered'` 时返回 `409 CUT_CLOTH_DELIVERED`——**已交付的样布不可登记**。
- 登记内容不可覆盖：同号同内容重复提交返回原记录（`idempotent:true`）；同号不同清单/留用范围返回 `409 CUT_CLOTH_EXISTS`，新实测厚度必须走复测。

查询：`GET /api/cut/cloths`、`GET /api/cut/cloths/{cloth_id}`（每格当前厚度、`reuse_allowed/taken/available` 标记、计数与复测历史）、`GET /api/cut/leftovers`（所有样布与在手旧展板的余料格和缺口格）。

### 8.2 展板规格：铺满板面的矩形槽位 + 每格厚度区间

一批提交为 `POST /api/cut/plans`：

```json
{
  "plan_id": "CPLAN-CLASS-01",
  "batch_id": "CB-CLASS-01",
  "boards": [
    {
      "board_id": "B-JIA", "width": 4, "height": 1,
      "cells": [{"x": 1, "y": 0, "min": 3, "max": 3}],
      "slots": [{"slot_id": "S-JIA", "x": 0, "y": 0, "w": 4, "h": 1}]
    }
  ],
  "sources": {"cloth_ids": ["CL-SCRAP-A", "CL-SCRAP-Z"], "board_ids": []}
}
```

- `cells` 与既有图案同形：每格给出 `[min,max]` 厚度区间；**未出现的格沿用留空格规则 `(0,0)`**，即只有厚度恰为 0 的源格能装到这些位置。
- `slots` 是拼片槽位矩形。服务端严格校验：槽位在板内、彼此**互不重叠**、且并集**恰好铺满** `width×height` 板面（否则 `400 SLOT_OVERLAP` / `SLOTS_NOT_TILING`，并给出缺失/重叠格）。
- `sources` 是“可选原料”白名单：`cloth_ids` 选已登记样布，`board_ids` 选**未发运的旧展板**；某个键给空数组表示该类一律不用，键缺省表示该类全部在手来源都可参与。完全省略 `sources` 则使用全部登记样布 + 全部 `status='assembled'` 的旧展板。显式点名已发运展板返回 `409 BOARD_SHIPPED_EXCLUDED`。

### 8.3 矩形裁片、直角旋转与厚度逐格匹配

每个槽位必须由**一整块**源矩形填充。对每个来源对象（样布网格或旧展板网格）和 `0/90/180/270` 四个直角朝向枚举裁切原点：

- 旋转后的矩形包围盒必须与槽位尺寸一致（R0/R180 要求源矩形 `w×h = 槽 w×h`；R90/R270 要求源 `w×h = 槽 h×w`）；
- 矩形内每个源格必须当前仍在手：样布上须在留用白名单且未被取走（`cut_taken_cells` 缺口台账），旧展板上须有现有格且未被后续再裁取走；
- 按顺时针旋转把每个源格映射到展板格，逐格校验 `图案下界 ≤ 该源格当前厚度 ≤ 图案上界`。

方案中每个分配给出老师要求的全部要素：

```json
{
  "board_id": "B-JIA", "slot_id": "S-JIA",
  "source_kind": "cloth", "source_id": "CL-SCRAP-A",
  "cut_rect": {"x": 1, "y": 0, "w": 1, "h": 4},
  "orientation": 90,
  "thickness_matrix": [[2, 3, 2, 1]],
  "mounted": [
    {"board_x": 0, "board_y": 0, "source_x": 1, "source_y": 3, "thickness": 2,
     "origin_cloth_id": "CL-SCRAP-A", "origin_x": 1, "origin_y": 3}
  ]
}
```

`mounted` 是格级映射与装上去后的厚度；`thickness_matrix` 是按槽位行列排好的装后厚度矩阵；所有格厚度一致时另有标量 `thickness`。旋转约定与 `flocklab.coords.rotate_cell` 相同：例如源 `1×4` 竖条厚度自上而下 `[1,2,3,2]`，R90 装入 `4×1` 槽后自左而右为 `[2,3,2,1]`。

### 8.4 整批求解：多板分配与同格互斥

`flocklab/cutting.py` 的求解器是精确回溯 CSP（MRV 动态选择候选最少的槽位）：

- 同一批内所有槽位联合分配；两个选中矩形不得共享任何一个源格——**同一块布的同一格在整批里最多取一次**（同一块布的不同格可以切给不同槽位/不同展板）。
- 只要存在一套互不重叠且逐格达标的方案，`POST /api/cut/plans` 返回 `status:"feasible"` 与完整 `assignments`（确定性的第一套可行解，并附 `source_usage` 每块来源用了几片/几格）。
- 拼不齐时返回 `status:"unfulfillable"`、空 `assignments` 和 `diagnostics`：逐槽列出每个来源的尺寸不可放、无全在手矩形、或厚度区间不匹配的具体格位（要求区间 vs 实测厚度）；若每个槽位单独都有候选但整批因争用同格无解，另给 `SOURCE_CELL_CONFLICT` 批次原因。HTTP 仍为 200，由 `feasible` 字段表达结果（与 `/api/feasibility/analyze` 风格一致）。
- `GET /api/cut/plans/{plan_id}` 额外返回 `fresh_check`：按当前在手状态预检该方案确认时是否仍有效。

### 8.5 确认整批：原子落实、失败可重排、幂等与并发

老师确认时调用 `POST /api/cut/plans/{plan_id}/confirm`，body 带业务编号 `confirm_id`：

1. 事务以 `BEGIN IMMEDIATE` 开始，先查 `cut_confirm_log`：同 `confirm_id` 且内容哈希相同 → **原样返回首次成功响应**（`idempotent:true`，不重复裁切/建板）；同号不同内容 → `409 REQUEST_CONFLICT`。
2. 对存储方案的每个分配按**当前**状态重新校验：源格是否已被别的确认取走（`CELL_ALREADY_TAKEN`）、来源是否已发运、留用白名单、以及沿原始出处解析的**最新厚度**是否仍满足目标区间（`THICKNESS_DRIFT`）。
3. 任一槽位失效 → `409 CONFIRMATION_STALE`，`details.failed` 给出全部问题格；事务回滚，**本批不做任何裁切、不建任何展板**，老师可重新 `POST /api/cut/plans` 排新方案。
4. 全部有效时在同一事务内：写 `cut_events`（每槽一条裁切记录）、写 `cut_taken_cells`（源件缺口台账，主键 `(source_kind,source_id,x,y)` 兜底）、按规格创建 `cut_boards` 与每格 `cut_board_cells`（含出处与链路）、把方案置为 `confirmed`、写确认日志。

因此成功时一次落实全部裁切和新展板；源件被取走的位置成为缺口（查询中 `taken/missing` 可见），其余格仍可使用。并行确认争用同一片布时，SQLite 写锁把两个事务串行化：先提交者取走格，后提交者的重校验看到缺口而失败——**最多一方取走它**（例子第 10 步用两个线程 + Barrier 验证恰好一成一败，败方明细含 `CELL_ALREADY_TAKEN`）。

### 8.6 复测：按最初样布编号与原始格位，最后接受为准

```http
POST /api/cut/cloths/CL-SCRAP-A/retest
{"retest_id": "RT-MAIN-1",
 "reason": "迟到复测",
 "measurements": [{"x": 3, "y": 2, "thickness": 4}]}
```

- 复测值是该原始格的**新绝对实测厚度**（非增量），坐标仍是最初样布的统一坐标；每次复测追加 `cut_retests` 历史并 upsert `cut_cell_thickness`。同一 `retest_id` 同内容重放返回原结果，同号改内容 `409 RETEST_CONFLICT`。
- 并发/连续复测在写事务中串行，**以工单台最后接受的复测为准**（例子中先把关键格改成 4 使再裁展板超差，再用 `RT-MAIN-2` 改回 3 恢复达标）。
- 响应 `affected_boards` 列出沿 `origin_cloth_id/origin_x/origin_y` 追溯到的、当前仍在板上的受影响格（已被再次裁走的中间板格不计）。

### 8.7 展板查询：原始出处 + 最新厚度 + 再裁/旋转链路

`GET /api/cut/boards/{board_id}` 对每个现有格返回：

- 当前 `thickness`（实时解析自**最初样布原始格位**的最后接受复测）、裁切时厚度 `thickness_at_cut`、图案区间与 `ok/under/over` 状态；
- `coverage`（铺满格数/缺失缺口）；
- `provenance`：`origin_cloth_id/origin_x/origin_y`（最初样布编号与原始格位）、直接来源 `source_kind/source_id/source_x/source_y`、本次 `orientation`、`cut_id`，以及 `lineage`——每经过一次“从某块板再裁 + 旋转”就追加一条链路（含裁切矩形、朝向、源格→本板格映射）。经过再次裁切、旋转后，出处与最新厚度依然逐格可追溯。
- `deviation` / `latest_deviation`：按当前最新厚度重算的整板偏差（结构同既有 `build_deviation`，含每格 `lower/upper/actual/status` 与 `violations/compliant`）。

### 8.8 发运：铺满 + 当前达标才登记；冻结偏差，迟到复测给最新偏差

```http
POST /api/cut/boards/B-XIN/ship  {"ship_id": "SHIP-XIN-01"}
```

- 只有 `coverage.complete`（没有被后续再裁切出缺口）且当前 `deviation.compliant`（全部格最新厚度在区间内）的板才能发运；否则 `409 SHIP_NOT_FULL` / `409 SHIP_THICKNESS_NOT_OK` 并附违规格。
- 成功后写 `cut_shipments` 与 `cut_boards.status='shipped'`：`frozen_cells` 固定发运当时每格厚度/区间/出处，`deviation` 固定当时偏差；`ship_id` 幂等（同号重放原记录，同号改内容 `409 REQUEST_CONFLICT`），一块板只能发运一次。
- 发运后的板退出可裁原料（求解器与确认校验都排除 `shipped`）。
- 复测迟到后再查该板：`shipment.deviation` 仍是冻结的发运偏差，而 `latest_deviation` 与每格 `thickness` 给出最新结果——与旧生产流程 `/api/cloths/{id}/deviation` 的“交付快照不可变 + 最新偏差”语义一致。

### 8.9 本地 HTTP 手工用法

只启动工单台即可体验完整裁拼服务：

```bash
cd /workspace
# 终端 A：只启动工单台（裁拼服务不需要设备进程）
python3 -m flocklab.server --role workorder \
  --db runtime/manual/workorder.db --host 127.0.0.1 --port 18080

# 终端 B：下面的 curl 流程（已随 run_cutting_example 的同一套逻辑验证）

# 1) 登记一块 1x4 报废色阶竖条样布，封样实测厚度自上而下 [1,2,3,2]
#    manifest 可直接换成设备 POST /api/cloths/{id}/seal 返回的 manifest 对象
curl -s localhost:18080/api/cut/cloths/register -H 'Content-Type: application/json' -d '{
  "cloth_id": "CL-ROT",
  "manifest": {"schema":"flocklab-manifest/1","cloth_id":"CL-ROT","device_id":"DEV-A",
    "pattern":{"width":1,"height":4,"cells":[]},
    "actual_cells":[{"x":0,"y":0,"thickness":1},{"x":0,"y":1,"thickness":2},
                    {"x":0,"y":2,"thickness":3},{"x":0,"y":3,"thickness":2}]},
  "reuse_cells":[{"x":0,"y":0},{"x":0,"y":1},{"x":0,"y":2},{"x":0,"y":3}]}'

# 2) 一块 4x1 展板，目标厚度按 R90 装入后的 [2,3,2,1] 逐格给出（槽位铺满板面）
curl -s localhost:18080/api/cut/plans -H 'Content-Type: application/json' -d '{
  "plan_id":"PLAN-ROT-1",
  "boards":[{"board_id":"B-ROT","width":4,"height":1,
    "cells":[{"x":0,"y":0,"min":2,"max":2},{"x":1,"y":0,"min":3,"max":3},
             {"x":2,"y":0,"min":2,"max":2},{"x":3,"y":0,"min":1,"max":1}],
    "slots":[{"slot_id":"S1","x":0,"y":0,"w":4,"h":1}]}],
  "sources":{"cloth_ids":["CL-ROT"],"board_ids":[]}}' | python3 -m json.tool
#   方案中 S1 分配 CL-ROT 裁切范围 {x:0,y:0,w:1,h:4}、orientation=90、
#   thickness_matrix=[[2,3,2,1]]，每个展板格都带 origin 原始格位。

# 3) 确认整批（confirm_id 是业务编号：同号重试返回原结果，同号改内容 409）
curl -s localhost:18080/api/cut/plans/PLAN-ROT-1/confirm \
  -H 'Content-Type: application/json' -d '{"confirm_id":"CF-ROT-1"}' | python3 -m json.tool

# 4) 查询展板：每格原始出处/最新厚度/旋转链路；查看余料与服务计数
curl -s localhost:18080/api/cut/boards/B-ROT | python3 -m json.tool
curl -s localhost:18080/api/cut/leftovers
curl -s localhost:18080/api/cut/state

# 5) 按最初样布编号+原始格位登记复测：CL-ROT(0,2) 3 -> 4（它经 R90 对应 B-ROT(1,0)）
curl -s localhost:18080/api/cut/cloths/CL-ROT/retest \
  -H 'Content-Type: application/json' \
  -d '{"retest_id":"RT-ROT-1","measurements":[{"x":0,"y":2,"thickness":4}]}'

# 6) 此时 B-ROT(1,0) 最新厚度 4 超出 [3,3]，发运被拒；更正复测恢复 3 后才能发运
curl -s -X POST localhost:18080/api/cut/boards/B-ROT/ship \
  -H 'Content-Type: application/json' -d '{"ship_id":"SHIP-ROT-1"}'
curl -s localhost:18080/api/cut/cloths/CL-ROT/retest -H 'Content-Type: application/json' \
  -d '{"retest_id":"RT-ROT-2","measurements":[{"x":0,"y":2,"thickness":3}]}' >/dev/null
curl -s -X POST localhost:18080/api/cut/boards/B-ROT/ship \
  -H 'Content-Type: application/json' -d '{"ship_id":"SHIP-ROT-1"}'

# 7) 发运后又来迟到复测 3 -> 4：发运快照仍冻结为 3/合规，查询另给 latest_deviation 超差
curl -s localhost:18080/api/cut/cloths/CL-ROT/retest -H 'Content-Type: application/json' \
  -d '{"retest_id":"RT-ROT-3","measurements":[{"x":0,"y":2,"thickness":4}]}' >/dev/null
curl -s localhost:18080/api/cut/boards/B-ROT | python3 -c \
  'import sys,json; b=json.load(sys.stdin); print("frozen:",b["shipment"]["deviation"]["compliant"]); print("latest:",b["latest_deviation"]["compliant"])'
```

可重复运行的完整叙事（多板分配、再裁链路、复测传导、失败重排、幂等与并发）见 `python3 run_cutting_example.py`（或 `./scripts/run_cutting_demo.sh`），报告在 `runtime/cutting-demo/cutting-demo-report.txt`。

### 8.10 裁拼 API 与不变量摘要

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/cut/state` | 裁拼各表计数 |
| POST | `/api/cut/cloths/register` | 登记报废样布 + 封样清单 + 允许留用格位 |
| GET | `/api/cut/cloths` / `/api/cut/cloths/{id}` | 原料列表/详情（当前厚度、留用、缺口、复测史） |
| POST | `/api/cut/cloths/{id}/retest` | 按原始格位登记新实测厚度（最后接受为准） |
| GET | `/api/cut/leftovers` | 样布与在手旧展板的余料格/缺口格 |
| POST | `/api/cut/plans` | 提交一批展板规格+可选原料，求一套方案或无法配齐诊断 |
| GET | `/api/cut/plans` / `/api/cut/plans/{id}` | 方案列表/详情（详情含 `fresh_check`） |
| POST | `/api/cut/plans/{id}/confirm` | 确认整批裁拼（`confirm_id` 幂等、同号改内容拒绝、并发串行） |
| GET | `/api/cut/boards` / `/api/cut/boards/{id}` | 展板详情：每格出处链、最新厚度、最新/冻结偏差 |
| POST | `/api/cut/boards/{id}/ship` | 铺满且当前达标才发运（`ship_id` 幂等、冻结偏差） |

关键不变量：

- 槽位矩形严格铺满板面且互不重叠；每个槽位恰好分配一整块旋转匹配的源矩形。
- 整批所选源格两两不重叠；任何确认都以当前在手状态重校验，失败零落实。
- 成功确认在单个 `BEGIN IMMEDIATE` 事务内写齐裁切事件、缺口台账、新展板与格位出处；并发争用同一格至多一方成功。
- 成功确认号重放只返回原响应；同号异内容 `409 REQUEST_CONFLICT`。
- 厚度唯一事实源是“最初登记样布的原始格位 + 最后接受复测”；展板格（含再裁/旋转后代）实时解析该值，出处链只追加。
- 已交付旧样布不能登记；已发运裁拼展板不能再作为原料；发运冻结厚度/偏差，迟到复测只更新 `latest_deviation`。
- 裁拼表与既有表一样由 SQLite 持久化，工单台重启后方案、确认日志、缺口、出处链、发运快照全部保留。

## 9. HTTP API 摘要

### 工单台

- `GET /health`
- `POST /api/devices/register`，`GET /api/devices`
- `POST/GET /api/patterns`，`GET /api/patterns/{id}`
- `POST/GET /api/cloths`，`GET /api/cloths/{id}`
- `POST /api/cloths/{id}/retarget`
- `GET /api/cloths/{id}/deviation`
- `POST /api/batches`，`GET /api/batches`，`GET /api/batches/{id}`
- `POST /api/batches/{id}/mark-claimed`
- `POST /api/batches/{id}/reschedule`
- `POST /api/handoffs`，`GET /api/handoffs/{id}`
- `POST /api/handoffs/{id}/receipts`
- `POST /api/handoffs/{id}/progress`
- `POST /api/waste-reports`
- `POST /api/qc-corrections`
- `POST /api/deliveries`
- `POST /api/feasibility/analyze`
- `GET /api/powder/lots/available`，`POST/GET /api/powder/lots`，`GET /api/powder/lots/{id}`
- `POST/GET /api/powder/deactivations`，`POST /api/powder/deactivations/{batch}/acks`
- `POST /api/powder/dispatch`，`GET /api/powder/orders`，`GET /api/powder/orders/{id}`，
  `POST /api/powder/orders/{id}/receive`
- `POST/GET /api/powder/returns`，`POST /api/powder/returns/{id}/receive`
- `POST/GET /api/powder/usage-reports`
- `GET /api/powder/trace?batch_id=...`
- `GET /api/cut/state`
- `POST /api/cut/cloths/register`，`GET /api/cut/cloths`，`GET /api/cut/cloths/{id}`
- `POST /api/cut/cloths/{id}/retest`
- `GET /api/cut/leftovers`
- `POST/GET /api/cut/plans`，`GET /api/cut/plans/{id}`，`POST /api/cut/plans/{id}/confirm`
- `GET /api/cut/boards`，`GET /api/cut/boards/{id}`，`POST /api/cut/boards/{id}/ship`
- `GET /api/state`

### 设备

- `GET /health`
- `GET /api/device`
- `POST /api/batches/claim`，`GET /api/batches`，`GET /api/batches/{id}`
- `GET /api/cloths`，`GET /api/cloths/{id}/state`
- `POST /api/cloths/{id}/apply-target`
- `POST /api/presses`（启用粉追踪时必须带 `usage_weight`）
- `POST /api/cloths/{id}/seal`
- `POST /api/handoffs/receive`
- `POST /api/handoffs/verify`
- `POST /api/qc-corrections`
- `POST/GET /api/waste`
- `POST /api/cloths/{id}/deliver`
- `GET /api/cloths/{id}/feasibility`
- `GET/POST /api/powder/tracking`
- `POST /api/powder/sync-notices`，`GET /api/powder/notices`
- `POST /api/powder/orders/receive`，`GET /api/powder/orders`
- `GET /api/powder/inventory`
- `GET /api/powder/tank`，`POST /api/powder/tank/load`，
  `POST /api/powder/tank/return`，`POST /api/powder/tank/clear`，`GET /api/powder/tank/events`
- `POST/GET /api/powder/returns`
- `GET /api/powder/usage`，`POST /api/powder/usage/sync`
- `GET /api/powder/trace?batch_id=...`
- `GET /api/records`

## 10. 目录

```text
flocklab/
  coords.py                      # 网格变换、目标上下界、可达性/有界规划
  db.py                          # 三套 SQLite schema 与连接（含粉账表、裁拼 cut_* 表、轻量迁移）
  powder.py                      # 成分按比例分割/合并、正整数校验、请求号幂等
  cutting.py                     # 裁拼领域：槽位铺满校验、直角旋转映射、矩形候选枚举、精确整批求解与诊断
  quality.py                     # 偏差计算
  httpclient.py                  # 服务间 JSON HTTP 客户端
  web.py                         # HTTP 错误/JSON 基础
  routes_workorder.py            # 工单台路由（生产业务，链式挂载粉账与裁拼路由）
  routes_powder_workorder.py     # 工单台粉账：拨料/退料/停用/追批
  routes_cutting.py               # 工单台裁拼：登记/复测/方案/确认事务/展板查询/发运
  routes_device.py               # 设备路由（含实压扣粉、封样附带用粉清单）
  routes_powder_device.py        # 设备粉账：库存/混料槽/退料/通知/补报
  server.py                      # 独立进程入口
run_example.py                   # 色阶/跨机端到端例子（62 项断言）
run_powder_example.py            # 领退料/追批端到端例子（81 项断言）
run_cutting_example.py           # 报废样布裁拼展板端到端例子（61 项断言）
tests/test_domain.py             # 坐标与可行性单元测试
tests/test_powder.py             # 粉成分数学与幂等哈希单元测试
tests/test_cutting.py            # 裁拼几何/求解/诊断 + 进程内 HTTP 全链路测试（9 项）
configs/                         # 甲/乙设备模板、整数厚度、朝向配置
scripts/                         # 启动、停止、运行演示脚本（含 run_cutting_demo.sh）
runtime/demo/                    # 色阶演示的数据库、日志、报告和结果 JSON
runtime/powder-demo/             # 粉账演示的数据库、日志、报告和结果 JSON
runtime/cutting-demo/            # 裁拼演示的数据库、日志、报告和结果 JSON
```

系统不依赖第三方包，也不访问网络或实体设备；所有跨机行为都通过本机 HTTP 和各自 SQLite 数据库完成。
