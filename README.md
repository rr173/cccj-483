# FlockLab：植绒色阶补做与跨机交接

一个仅使用 Python 标准库、SQLite 和 HTTP 的可运行原型。它把**工单台、加工设备甲、加工设备乙**实现为三个可以独立启动/停止的进程，每个进程使用自己的 SQLite 数据库；不连接任何实体设备。

## 1. 一键运行完整例子

```bash
cd /workspace
python3 run_example.py
# 或
./scripts/run_demo.sh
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

## 7. HTTP API 摘要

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
- `GET /api/state`

### 设备

- `GET /health`
- `GET /api/device`
- `POST /api/batches/claim`，`GET /api/batches`，`GET /api/batches/{id}`
- `GET /api/cloths`，`GET /api/cloths/{id}/state`
- `POST /api/cloths/{id}/apply-target`
- `POST /api/presses`
- `POST /api/cloths/{id}/seal`
- `POST /api/handoffs/receive`
- `POST /api/handoffs/verify`
- `POST /api/qc-corrections`
- `POST/GET /api/waste`
- `POST /api/cloths/{id}/deliver`
- `GET /api/cloths/{id}/feasibility`
- `GET /api/records`

## 8. 目录

```text
flocklab/
  coords.py           # 网格变换、目标上下界、可达性/有界规划
  db.py               # 三套 SQLite schema 与连接
  quality.py          # 偏差计算
  httpclient.py       # 服务间 JSON HTTP 客户端
  web.py              # HTTP 错误/JSON 基础
  routes_workorder.py # 工单台路由
  routes_device.py    # 设备路由
  server.py           # 独立进程入口
run_example.py        # 可运行端到端例子（62 项断言）
tests/test_domain.py  # 坐标与可行性单元测试
configs/              # 甲/乙设备模板、整数厚度、朝向配置
scripts/              # 启动、停止、运行演示脚本
runtime/demo/         # 最近一次演示的数据库、日志、报告和结果 JSON
```

系统不依赖第三方包，也不访问网络或实体设备；所有跨机行为都通过本机 HTTP 和各自 SQLite 数据库完成。
