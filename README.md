# FlockLab：植绒色阶补做、跨机交接与领退料追批

一个仅使用 Python 标准库、SQLite 和 HTTP 的可运行原型。它把**工单台、加工设备甲、加工设备乙**实现为三个可以独立启动/停止的进程，每个进程使用自己的 SQLite 数据库；不连接任何实体设备。

## 1. 一键运行完整例子

```bash
cd /workspace
python3 run_example.py          # 色阶补做/跨机交接（62 项断言）
python3 run_powder_example.py   # 领退料/混料槽/停用追批（81 项断言）
# 或
./scripts/run_demo.sh
./scripts/run_powder_demo.sh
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

最近一次验证结果：

```text
Ran 5 tests ... OK
ALL CHECKS PASSED: 62 assertions
Report: /workspace/runtime/demo/demo-report.txt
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

## 8. HTTP API 摘要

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

## 9. 目录

```text
flocklab/
  coords.py                      # 网格变换、目标上下界、可达性/有界规划
  db.py                          # 三套 SQLite schema 与连接（含粉账表、轻量迁移）
  powder.py                      # 成分按比例分割/合并、正整数校验、请求号幂等
  quality.py                     # 偏差计算
  httpclient.py                  # 服务间 JSON HTTP 客户端
  web.py                         # HTTP 错误/JSON 基础
  routes_workorder.py            # 工单台路由（生产业务）
  routes_powder_workorder.py     # 工单台粉账：拨料/退料/停用/追批
  routes_device.py               # 设备路由（含实压扣粉、封样附带用粉清单）
  routes_powder_device.py        # 设备粉账：库存/混料槽/退料/通知/补报
  server.py                      # 独立进程入口
run_example.py                   # 色阶/跨机端到端例子（62 项断言）
run_powder_example.py            # 领退料/追批端到端例子（81 项断言）
tests/test_domain.py             # 坐标与可行性单元测试
tests/test_powder.py             # 粉成分数学与幂等哈希单元测试
configs/                         # 甲/乙设备模板、整数厚度、朝向配置
scripts/                         # 启动、停止、运行演示脚本
runtime/demo/                    # 色阶演示的数据库、日志、报告和结果 JSON
runtime/powder-demo/             # 粉账演示的数据库、日志、报告和结果 JSON
```

系统不依赖第三方包，也不访问网络或实体设备；所有跨机行为都通过本机 HTTP 和各自 SQLite 数据库完成。
