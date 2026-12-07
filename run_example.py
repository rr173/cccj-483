#!/usr/bin/env python3
"""Runnable end-to-end example for the FlockLab SQLite/HTTP workshop.

It starts three independent OS processes (work-order table, device A, device B),
runs the complete cross-machine scenario, asserts the invariant rules, and then
stops the processes.  No physical equipment is used.

Run:
    python3 run_example.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from flocklab.httpclient import HttpError, http_json  # noqa: E402

RUNTIME = ROOT / "runtime" / "demo"
LOG_DIR = RUNTIME / "logs"


class Reporter:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[tuple[bool, str, str]] = []

    def step(self, title: str) -> None:
        line = f"\n=== {title} ==="
        print(line, flush=True)
        self.lines.append(line)

    def info(self, message: str) -> None:
        print(f"  · {message}", flush=True)
        self.lines.append(f"  · {message}")

    def check(self, condition: bool, name: str, detail: str = "") -> bool:
        self.checks.append((condition, name, detail))
        mark = "PASS" if condition else "FAIL"
        line = f"  [{mark}] {name}" + (f" — {detail}" if detail else "")
        print(line, flush=True)
        self.lines.append(line)
        if not condition:
            raise AssertionError(f"check failed: {name} {detail}")
        return True

    def expect_error(self, fn: Any, expected_status: int, expected_code: str, name: str) -> dict[str, Any]:
        try:
            fn()
        except HttpError as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            code = payload.get("error", {}).get("code")
            ok = exc.status == expected_status and code == expected_code
            self.check(ok, name, f"got HTTP {exc.status}/{code}: {exc.message}")
            return payload
        raise AssertionError(f"expected {expected_status}/{expected_code} but request succeeded: {name}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_health(base_url: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1.5) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            last = exc
            time.sleep(0.25)
    raise RuntimeError(f"service did not become healthy at {base_url}: {last}")


def wait_down(base_url: str, timeout: float = 8.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.8):
                time.sleep(0.2)
        except (urllib.error.URLError, ConnectionError, OSError):
            return
    raise RuntimeError(f"service still healthy at {base_url}")


class ServiceProcess:
    def __init__(self, name: str, cmd: list[str], log_path: Path):
        self.name = name
        self.cmd = cmd
        self.log_path = log_path
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_file = None

    def start(self, base_url: str) -> dict[str, Any]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_path.open("ab", buffering=0)
        self.proc = subprocess.Popen(
            self.cmd, cwd=str(ROOT), stdout=self.log_file,
            stderr=subprocess.STDOUT, env=os.environ.copy(),
        )
        health = wait_health(base_url)
        print(f"  started {self.name} pid={self.proc.pid} health={health['role']} db={health['db']}", flush=True)
        return health

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        print(f"  stopped {self.name}", flush=True)


def get(base: str, path: str) -> Any:
    return http_json("GET", base + path, timeout=10)


def post(base: str, path: str, payload: dict[str, Any]) -> Any:
    return http_json("POST", base + path, payload, timeout=10)


def cell_set(layers: list[dict[str, Any]]) -> set[tuple[int, int]]:
    return {(int(x), int(y)) for layer in layers for x, y in [(layer["x"], layer["y"])]}


def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    reporter = Reporter()
    processes: list[ServiceProcess] = []

    wo_port, a_port, b_port = free_port(), free_port(), free_port()
    wo_base = f"http://127.0.0.1:{wo_port}"
    a_base = f"http://127.0.0.1:{a_port}"
    b_base = f"http://127.0.0.1:{b_port}"

    config_a = {
        "device_id": "DEV-A",
        "name": "甲机：横向双格模板，仅 R0 朝向",
        "template": {
            "template_id": "T-H2", "name": "横向双格模板", "width": 2, "height": 1,
            "cells": [[0, 0], [1, 0]],
        },
        "layer_thickness": 1,
        "orientations": [0],
    }
    config_b = {
        "device_id": "DEV-B",
        "name": "乙机：横向三格模板，仅 R90 朝向",
        "template": {
            "template_id": "T-H3", "name": "横向三格模板", "width": 3, "height": 1,
            "cells": [[0, 0], [1, 0], [2, 0]],
        },
        "layer_thickness": 1,
        "orientations": [90],
    }
    config_a_path = RUNTIME / "device_a.json"
    config_b_path = RUNTIME / "device_b.json"
    config_a_path.write_text(json.dumps(config_a, ensure_ascii=False, indent=2), encoding="utf-8")
    config_b_path.write_text(json.dumps(config_b, ensure_ascii=False, indent=2), encoding="utf-8")

    py = sys.executable
    wo_cmd = [py, "-m", "flocklab.server", "--role", "workorder",
              "--db", str(RUNTIME / "workorder.db"), "--host", "127.0.0.1", "--port", str(wo_port)]
    a_cmd = [py, "-m", "flocklab.server", "--role", "device",
             "--db", str(RUNTIME / "device_a.db"), "--host", "127.0.0.1", "--port", str(a_port),
             "--device-config", str(config_a_path), "--workorder-url", wo_base]
    b_cmd = [py, "-m", "flocklab.server", "--role", "device",
             "--db", str(RUNTIME / "device_b.db"), "--host", "127.0.0.1", "--port", str(b_port),
             "--device-config", str(config_b_path), "--workorder-url", wo_base]

    wo = ServiceProcess("workorder", wo_cmd, LOG_DIR / "workorder.log")
    dev_a = ServiceProcess("device-A", a_cmd, LOG_DIR / "device_a.log")
    dev_b = ServiceProcess("device-B", b_cmd, LOG_DIR / "device_b.log")
    processes.extend([wo, dev_a, dev_b])

    try:
        reporter.step("0. 启动三个可独立启停的 SQLite HTTP 进程")
        wo.start(wo_base)
        dev_a.start(a_base)
        dev_b.start(b_base)
        reporter.info(f"工单台 {wo_base} / 甲机 {a_base} / 乙机 {b_base}")
        reporter.info(f"各自数据库：{RUNTIME/'workorder.db'}、device_a.db、device_b.db")

        post(wo_base, "/api/devices/register", {**config_a, "base_url": a_base})
        post(wo_base, "/api/devices/register", {**config_b, "base_url": b_base})
        dev_a_info = get(a_base, "/api/device")
        dev_b_info = get(b_base, "/api/device")
        reporter.check(dev_a_info["available_orientations"] == [0], "甲机可用朝向为 R0",
                       json.dumps(dev_a_info["available_orientations"], ensure_ascii=False))
        reporter.check(dev_b_info["available_orientations"] == [90], "乙机可用朝向为 R90",
                       json.dumps(dev_b_info["available_orientations"], ensure_ascii=False))

        reporter.step("1. 建立整数网格色阶图案；未列格上限自动为 0")
        lscale_cells = [
            {"x": 0, "y": 1, "min": 1, "max": 2},
            {"x": 1, "y": 1, "min": 2, "max": 3},
            {"x": 2, "y": 1, "min": 2, "max": 3},
            {"x": 3, "y": 1, "min": 3, "max": 3},
            {"x": 4, "y": 1, "min": 2, "max": 3},
            {"x": 4, "y": 2, "min": 2, "max": 3},
            {"x": 4, "y": 3, "min": 2, "max": 3},
            {"x": 4, "y": 4, "min": 2, "max": 3},
        ]
        pattern = post(wo_base, "/api/patterns", {
            "pattern_id": "P-LSCALE", "name": "L 形植绒色阶 5x5",
            "width": 5, "height": 5, "cells": lscale_cells,
        })
        reporter.check(pattern["width"] == 5 and pattern["height"] == 5, "图案网格为 5x5",
                       f"指定格 {len(lscale_cells)} 个，其余 {25-len(lscale_cells)} 个留空格 upper=0")

        remake_cells = [
            {"x": 0, "y": 1, "min": 2, "max": 2},
            {"x": 1, "y": 1, "min": 1, "max": 2},
            {"x": 1, "y": 2, "min": 1, "max": 2},
            {"x": 1, "y": 3, "min": 1, "max": 2},
            {"x": 1, "y": 4, "min": 1, "max": 2},
        ]
        post(wo_base, "/api/patterns", {
            "pattern_id": "P-REMAKE-V", "name": "在制余料改作纵向色阶 5x5",
            "width": 5, "height": 5, "cells": remake_cells,
        })
        tiny_cells = [
            {"x": 0, "y": 1, "min": 1, "max": 2},
            {"x": 2, "y": 1, "min": 1, "max": 2},
        ]
        post(wo_base, "/api/patterns", {
            "pattern_id": "P-TINY-H2", "name": "3x2 小布诊断图案",
            "width": 3, "height": 2, "cells": tiny_cells,
        })

        for cid, pid in [("CL-001", "P-LSCALE"), ("CL-002", "P-LSCALE"),
                         ("CL-W01", "P-LSCALE"), ("CL-IMPOSSIBLE", "P-TINY-H2")]:
            post(wo_base, "/api/cloths", {"cloth_id": cid, "pattern_id": pid})
        reporter.info("样布：CL-001 跨机主件、CL-002 局部订正后改目标、CL-W01 废片、CL-IMPOSSIBLE 永不可达诊断")

        reporter.step("2. 尺寸/朝向/未来镜面/剩余压层的不可达标诊断")
        diagnosis = post(wo_base, "/api/feasibility/analyze", {
            "cloth_id": "CL-IMPOSSIBLE", "remaining_layers": 2,
            "allow_mirror": True, "device_ids": ["DEV-B"],
        })
        reporter.check(diagnosis["continuable"] is False, "3x2 布交给仅 R90 的乙机：原目标不可续压")
        diag_text = json.dumps(diagnosis["blockers"], ensure_ascii=False)
        reporter.check("(0,1)" in diag_text and "(2,1)" in diag_text,
                       "注明不可达格位置 (0,1)/(2,1)")
        reporter.check("3x" in diag_text or "占位 1x3" in diag_text,
                       "原因包含样布尺寸与旋转模板占位冲突",
                       diagnosis["diagnosis"])
        for blocker in diagnosis["blockers"]:
            for reason in blocker["reasons"]:
                reporter.info(f"不可达标 {blocker['x']},{blocker['y']}（界 [{blocker['lower']},{blocker['upper']}]，当前 {blocker['actual']}）：{reason}")

        reporter.step("3. 工单台派批，甲机领取已领批快照")
        batch = post(wo_base, "/api/batches", {
            "batch_id": "B-DEMO-A", "pattern_id": "P-LSCALE",
            "group_name": "手作教室样布补做", "assigned_device_id": "DEV-A",
            "cloth_ids": ["CL-001", "CL-002", "CL-W01"], "remaining_layers": 2,
        })
        claim = post(a_base, "/api/batches/claim", {"batch_id": "B-DEMO-A"})
        reporter.check(claim["ok"] and set(claim["claimed_cloth_ids"]) == {"CL-001", "CL-002", "CL-W01"},
                       "甲机从工单台领取批次并在本机 SQLite 保存快照",
                       f"callback={claim['workorder_callback_ok']}")
        a_records = get(a_base, "/api/records")
        reporter.check(a_records["counts"]["claimed_batches"] == 1 and a_records["counts"]["cloth_tasks"] == 3,
                       "甲机自有库包含 1 个已领批和 3 块布任务")

        reporter.step("4. 停止工单台；甲机离线执行已领批（压痕/废片留在甲机库）")
        wo.stop()
        wait_down(wo_base)
        reporter.check(True, "工单台进程已停止，端口健康检查失败")
        a_health = get(a_base, "/health")
        b_health = get(b_base, "/health")
        reporter.check(a_health["ok"] and b_health["ok"], "两台设备进程仍独立运行")

        # CL-001: A's horizontal R0 plan. Counts solve the L-scale bounds.
        c1_a_plan = [
            ("P-C1-A-H0", 0, 1),
            ("P-C1-A-H1", 1, 1),
            ("P-C1-A-H2", 2, 1),
            ("P-C1-A-H3a", 3, 1),
            ("P-C1-A-H3b", 3, 1),
        ]
        for press_id, ox, oy in c1_a_plan:
            result = post(a_base, "/api/presses", {
                "press_id": press_id, "cloth_id": "CL-001", "batch_id": "B-DEMO-A",
                "orientation": 0, "face": "front", "origin_x": ox, "origin_y": oy,
                "idempotency_key": press_id, "note": "甲机 R0 横向色阶",
            })
            expected = {(ox, oy), (ox + 1, oy)}
            reporter.check(cell_set(result["unified_layers"]) == expected,
                           f"CL-001 甲机压层 {press_id} 统一坐标正确",
                           str(sorted(cell_set(result["unified_layers"]))))
        c1_a_state = get(a_base, "/api/cloths/CL-001/state")
        reporter.check(c1_a_state["actual_cells"] == [
            {"x": 0, "y": 1, "thickness": 1}, {"x": 1, "y": 1, "thickness": 2},
            {"x": 2, "y": 1, "thickness": 2}, {"x": 3, "y": 1, "thickness": 3},
            {"x": 4, "y": 1, "thickness": 2},
        ], "CL-001 甲机累计实际厚度符合规划", json.dumps(c1_a_state["actual_cells"], ensure_ascii=False))

        # CL-002: one front R0 press and one back-face R0 press. Back face mirrors x.
        p_front = post(a_base, "/api/presses", {
            "press_id": "P-C2-A-FRONT", "cloth_id": "CL-002", "batch_id": "B-DEMO-A",
            "orientation": 0, "face": "front", "origin_x": 0, "origin_y": 1,
            "idempotency_key": "P-C2-A-FRONT",
        })
        p_back = post(a_base, "/api/presses", {
            "press_id": "P-C2-A-BACK", "cloth_id": "CL-002", "batch_id": "B-DEMO-A",
            "orientation": 0, "face": "back", "origin_x": 3, "origin_y": 1,
            "idempotency_key": "P-C2-A-BACK",
            "note": "反面压层：按布面镜像到统一坐标",
        })
        reporter.check(cell_set(p_front["unified_layers"]) == {(0, 1), (1, 1)},
                       "CL-002 正面 R0 映射", str(sorted(cell_set(p_front["unified_layers"]))))
        reporter.check(cell_set(p_back["unified_layers"]) == {(0, 1), (1, 1)},
                       "CL-002 反面 R0 经 face 换算后与正面坐标统一累加",
                       f"face={p_back['face']}, layers={[(x['x'], x['y']) for x in p_back['unified_layers']]}")

        # CL-W01: a real but defective press onto blank cells, then immutable waste.
        bad_press = post(a_base, "/api/presses", {
            "press_id": "P-W01-BAD", "cloth_id": "CL-W01", "batch_id": "B-DEMO-A",
            "orientation": 0, "face": "front", "origin_x": 0, "origin_y": 0,
            "idempotency_key": "P-W01-BAD", "note": "误压留空格",
        })
        reporter.check(cell_set(bad_press["unified_layers"]) == {(0, 0), (1, 0)},
                       "废片样布的实际压痕仍被完整记录", str(sorted(cell_set(bad_press["unified_layers"]))))
        waste = post(a_base, "/api/waste", {
            "waste_id": "W-W01-01", "cloth_id": "CL-W01", "batch_id": "B-DEMO-A",
            "locations": [{"x": 0, "y": 0}, {"x": 1, "y": 0}],
            "reason": "留空格 (0,0)/(1,0) 上限为 0，实际压入整数厚度 1，无法通过后续压层消除",
            "related_press_id": "P-W01-BAD", "mark_cloth_waste": True,
        })
        reporter.check(waste["immutable"] and waste["waste_id"] == "W-W01-01",
                       "废片记录已追加到甲机数据库", waste["reason"])
        a_records_offline = get(a_base, "/api/records")
        reporter.check(a_records_offline["counts"]["press_events"] == 8,
                       "离线期间共记录 8 条实际压痕事件",
                       json.dumps(a_records_offline["counts"], ensure_ascii=False))
        reporter.check(a_records_offline["counts"]["waste_pieces"] == 1, "离线废片 1 条")

        reporter.step("5. 重启工单台；重排已领批被拒绝，历史不被覆盖")
        wo.start(wo_base)
        wo_batch = get(wo_base, "/api/batches/B-DEMO-A")
        reporter.check(wo_batch["status"] == "claimed" and wo_batch["assigned_device_id"] == "DEV-A",
                       "工单台重启后仍保留已领批状态")

        # The waste was recorded while WO was down; reconcile the immutable copy now.
        offline_waste = get(a_base, "/api/waste?cloth_id=CL-W01")
        for item in offline_waste:
            post(wo_base, "/api/waste-reports", {
                "waste_id": item["waste_id"], "cloth_id": item["cloth_id"],
                "batch_id": item["batch_id"], "device_id": "DEV-A",
                "locations": item["locations"], "reason": item["reason"],
                "related_press_id": item.get("related_press_id"),
                "severity": item.get("severity", "waste"), "created_at": item["created_at"],
            })
        wo_w01 = get(wo_base, "/api/cloths/CL-W01")
        reporter.check(wo_w01["status"] == "waste",
                       "离线产生的废片记录在工单台重启后同步，CL-W01 状态为 waste")

        reporter.expect_error(
            lambda: post(wo_base, "/api/batches/B-DEMO-A/reschedule",
                          {"assigned_device_id": "DEV-B", "reason": "试图重排已领批"}),
            409, "CLAIMED_BATCH_IMMUTABLE", "工单台拒绝重排已领批"
        )
        a_records_after = get(a_base, "/api/records")
        reporter.check(a_records_after["counts"]["press_events"] == 8
                       and a_records_after["counts"]["waste_pieces"] == 1,
                       "重排尝试后甲机压痕/废片计数不变")
        wo_batch_after = get(wo_base, "/api/batches/B-DEMO-A")
        reporter.check(wo_batch_after["status"] == "claimed", "批次仍归甲机，未被重排覆盖")

        reporter.step("6. 原机完成封样；封样后本机继续压被锁")
        seal_c1 = post(a_base, "/api/cloths/CL-001/seal", {
            "seal_id": "SEAL-C1", "note": "甲机完成 CL-001 横向压层并封样",
        })
        reporter.check(len(seal_c1["manifest"]["layers"]) == 10
                       and seal_c1["manifest"]["press_count"] == 5,
                       "CL-001 封样清单含 5 次压层/10 个格层和哈希",
                       seal_c1["manifest_hash"][:16])
        reporter.expect_error(
            lambda: post(a_base, "/api/presses", {
                "cloth_id": "CL-001", "orientation": 0, "origin_x": 0, "origin_y": 1,
                "idempotency_key": "P-C1-A-AFTER-SEAL",
            }),
            409, "CLOTH_SEALED", "甲机封样后不能再压 CL-001"
        )
        seal_c2 = post(a_base, "/api/cloths/CL-002/seal", {
            "seal_id": "SEAL-C2", "note": "甲机完成 CL-002 局部压层并封样",
        })
        reporter.check(seal_c2["manifest"]["press_count"] == 2, "CL-002 封样清单含 2 次压层（含反面）")

        reporter.step("7. 跨机交接：迟到接管回执不解锁；乙机必须接收并核对原实压")
        handoff_c1 = post(wo_base, "/api/handoffs", {
            "handoff_id": "H-C1", "cloth_id": "CL-001", "batch_id": "B-DEMO-A",
            "from_device_id": "DEV-A", "to_device_id": "DEV-B",
            "manifest": seal_c1["manifest"], "manifest_hash": seal_c1["manifest_hash"],
        })
        reporter.check(handoff_c1["status"] == "handed_over", "工单台建立 H-C1 交接单")

        receive_c1 = post(b_base, "/api/handoffs/receive", {
            "handoff_id": "H-C1", "manifest": seal_c1["manifest"],
        })
        reporter.check(receive_c1["status"] == "received_unverified"
                       and receive_c1["inbound_layer_rows"] == 10,
                       "乙机接收 CL-001 原实压清单，但状态为待核对")

        late_receipt = post(wo_base, "/api/handoffs/H-C1/receipts", {
            "receipt_id": "RCPT-LATE-C1", "kind": "takeover_receipt", "late": True,
            "payload": {"note": "迟到的物流接管回执，不能替代目标机核对"},
        })
        reporter.check(late_receipt["ok"], "迟到接管回执已登记")
        reporter.expect_error(
            lambda: post(b_base, "/api/presses", {
                "cloth_id": "CL-001", "orientation": 90, "face": "front",
                "origin_x": 4, "origin_y": 2, "idempotency_key": "P-C1-B-BEFORE-VERIFY",
                "takeover_receipt_id": "RCPT-LATE-C1",
            }),
            409, "HANDOFF_NOT_VERIFIED",
            "仅有迟到回执/已接收未核对时，乙机同一布仍不能压"
        )
        verify_c1 = post(b_base, "/api/handoffs/verify", {"handoff_id": "H-C1"})
        reporter.check(verify_c1["status"] == "verified"
                       and verify_c1["workorder_callback_ok"],
                       "乙机重算哈希核对原实压成功并回传工单台",
                       verify_c1["manifest_hash"][:16])

        handoff_c2 = post(wo_base, "/api/handoffs", {
            "handoff_id": "H-C2", "cloth_id": "CL-002", "batch_id": "B-DEMO-A",
            "from_device_id": "DEV-A", "to_device_id": "DEV-B",
            "manifest": seal_c2["manifest"], "manifest_hash": seal_c2["manifest_hash"],
        })
        receive_c2 = post(b_base, "/api/handoffs/receive", {
            "handoff_id": "H-C2", "manifest": seal_c2["manifest"],
        })
        verify_c2 = post(b_base, "/api/handoffs/verify", {"handoff_id": "H-C2"})
        reporter.check(verify_c2["status"] == "verified", "CL-002 同样完成接收+原实压核对")

        reporter.step("8. 局部 QC 厚度订正；重新可行性判断后只有 CL-001 可按原目标续压")
        feas_c1_before = get(b_base, "/api/cloths/CL-001/feasibility?remaining_layers=2&allow_mirror=true")
        reporter.check(feas_c1_before["continuable"] is True,
                       "订正前 CL-001 在剩余 2 压层内可由乙机 R90 三格模板完成竖向色阶",
                       f"plan={feas_c1_before['plan']['press_count'] if feas_c1_before['plan'] else None}")
        feas_c2_before = get(b_base, "/api/cloths/CL-002/feasibility?remaining_layers=2&allow_mirror=true")
        reporter.check(feas_c2_before["continuable"] is False,
                       "CL-002 原 L 目标在乙机朝向下已存在安全续压障碍")
        for blocker in feas_c2_before["blockers"]:
            reporter.info(f"CL-002 障碍 ({blocker['x']},{blocker['y']}): " + "；".join(blocker["reasons"]))

        qc_c2 = post(b_base, "/api/qc-corrections", {
            "correction_id": "QC-C2-LOCAL", "cloth_id": "CL-002",
            "reason": "后到质检局部复测：(1,1) 累计厚度由记录 2 订正为 1；只订正实际层厚度，不重新压",
            "items": [{"x": 1, "y": 1, "old_value": 2, "new_value": 1, "delta": -1,
                       "press_id": "P-C2-A-BACK"}],
        })
        reporter.check(qc_c2["press_events_created"] == 0 and len(qc_c2["items"]) == 1,
                       "CL-002 局部厚度订正已追加，压痕事件数不变")
        feas_c2_after = get(b_base, "/api/cloths/CL-002/feasibility?remaining_layers=2&allow_mirror=true")
        reporter.check(feas_c2_after["continuable"] is False,
                       "订正后 CL-002 按原目标仍不可续压（仅 CL-001 可继续原目标）")
        c2_blocker_cells = {(b["x"], b["y"]) for b in feas_c2_after["blockers"]}
        reporter.check({(1, 1), (2, 1), (3, 1)} & c2_blocker_cells == {(1, 1), (2, 1), (3, 1)},
                       "订正后障碍位置包含 (1,1)/(2,1)/(3,1)", str(sorted(c2_blocker_cells)))

        reporter.step("9. CL-001 由乙机 R90 完成剩余竖向压层并确认交付")
        for press_id in ("P-C1-B-V1", "P-C1-B-V2"):
            result = post(b_base, "/api/presses", {
                "press_id": press_id, "cloth_id": "CL-001", "batch_id": "B-DEMO-A",
                "orientation": 90, "face": "front", "origin_x": 4, "origin_y": 2,
                "idempotency_key": press_id, "note": "乙机 R90 竖向三格色阶",
            })
            expected = {(4, 2), (4, 3), (4, 4)}
            reporter.check(cell_set(result["unified_layers"]) == expected,
                           f"乙机 R90 压层 {press_id} 换算到统一坐标",
                           str(sorted(cell_set(result["unified_layers"]))))
        c1_b_state = get(b_base, "/api/cloths/CL-001/state")
        reporter.check(c1_b_state["deviation"]["compliant"] is True,
                       "CL-001 最终全部格满足厚度上下界",
                       json.dumps(c1_b_state["deviation"]["violations"], ensure_ascii=False))
        delivery_c1 = post(b_base, "/api/cloths/CL-001/deliver", {
            "delivery_id": "DEL-C1-001", "sync_to_workorder": True,
        })
        reporter.check(delivery_c1["workorder_sync"]["ok"] is True
                       and delivery_c1["deviation"]["compliant"] is True,
                       "CL-001 交付快照同步工单台",
                       f"total_press_events={delivery_c1['press_count_total']}")
        wo_c1 = get(wo_base, "/api/cloths/CL-001")
        reporter.check(wo_c1["status"] == "delivered" and wo_c1["delivered_at"] is not None,
                       "工单台确认 CL-001 已交付并冻结原交付版本")

        reporter.step("10. 已交付件收到迟到 QC 订正：原版本不变，查询同时给最新偏差")
        late_qc = post(wo_base, "/api/qc-corrections", {
            "correction_id": "QC-LATE-C1", "cloth_id": "CL-001",
            "reason": "交付后质检复测 P-C1-A-H3a：该压层整数厚度应为 2，订正 (3,1)/(4,1) 有效厚度",
            "items": [
                {"x": 3, "y": 1, "delta": 1, "old_value": 3, "new_value": 4, "press_id": "P-C1-A-H3a"},
                {"x": 4, "y": 1, "delta": 1, "old_value": 2, "new_value": 3, "press_id": "P-C1-A-H3a"},
            ],
        })
        reporter.check(late_qc["press_events_created"] == 0, "迟到 QC 订正没有被当作重新压一次")
        deviation_view = get(wo_base, "/api/cloths/CL-001/deviation")
        delivered_violations = deviation_view["delivered"]["deviation"]["violations"]
        latest_violations = deviation_view["latest"]["deviation"]["violations"]
        delivered_c3 = next(c for c in deviation_view["delivered"]["deviation"]["cells"]
                            if c["x"] == 3 and c["y"] == 1)
        latest_c3 = next(c for c in deviation_view["latest"]["deviation"]["cells"]
                         if c["x"] == 3 and c["y"] == 1)
        reporter.check(delivered_c3["actual"] == 3 and delivered_c3["status"] == "ok",
                       "原交付版本中 (3,1) 实际厚度 3，满足上界 3")
        reporter.check(latest_c3["actual"] == 4 and latest_c3["status"] == "over",
                       "最新偏差中 (3,1) 订正后为 4，超过上界 3",
                       json.dumps(latest_violations, ensure_ascii=False))
        reporter.check(not delivered_violations and len(latest_violations) == 1,
                       "交付版本保持合格；最新偏差只报告订正后的 (3,1) 超标")
        a_final_records = get(a_base, "/api/records")
        b_final_records = get(b_base, "/api/records")
        reporter.check(a_final_records["counts"]["press_events"] == 8
                       and b_final_records["counts"]["press_events"] == 2,
                       "两台设备的实际压痕事件数未被 QC/查询改变",
                       f"A={a_final_records['counts']['press_events']}, B={b_final_records['counts']['press_events']}")

        reporter.step("11. 在制 CL-002 用现有余料改作另一组目标样布；不得借用已交付件")
        retarget_c2 = post(wo_base, "/api/cloths/CL-002/retarget", {
            "pattern_id": "P-REMAKE-V",
            "reason": "局部订正后原 L 目标只有 CL-001 可续；CL-002 仍在制，将现有余料转为纵向目标组",
        })
        reporter.check(retarget_c2["target_version"] == 2
                       and retarget_c2["target"]["pattern_id"] == "P-REMAKE-V",
                       "工单台为 CL-002 建立新目标版本 v2")
        applied = post(b_base, "/api/cloths/CL-002/apply-target", {"target": retarget_c2["target"]})
        reporter.check(applied["target_cells"] == remake_cells, "乙机本地任务已应用新目标，原实压历史保留")
        feas_remake = get(b_base, "/api/cloths/CL-002/feasibility?remaining_layers=1&allow_mirror=true")
        reporter.check(feas_remake["continuable"] is True,
                       "新纵向目标下 CL-002 剩余 1 压层即可完成",
                       f"plan_presses={feas_remake['plan']['press_count'] if feas_remake['plan'] else None}")
        remake_press = post(b_base, "/api/presses", {
            "press_id": "P-C2-REMAKE-V1", "cloth_id": "CL-002", "batch_id": "B-DEMO-A",
            "orientation": 90, "face": "front", "origin_x": 1, "origin_y": 2,
            "idempotency_key": "P-C2-REMAKE-V1", "note": "余料改目标后的乙机续压",
        })
        reporter.check(cell_set(remake_press["unified_layers"]) == {(1, 2), (1, 3), (1, 4)},
                       "CL-002 新目标续压坐标正确")
        c2_final = get(b_base, "/api/cloths/CL-002/state")
        reporter.check(c2_final["deviation"]["compliant"] is True,
                       "CL-002 改作 P-REMAKE-V 后全部达标",
                       json.dumps(c2_final["deviation"]["violations"], ensure_ascii=False))
        delivery_c2 = post(b_base, "/api/cloths/CL-002/deliver", {
            "delivery_id": "DEL-C2-002", "sync_to_workorder": True,
        })
        reporter.check(delivery_c2["deviation"]["compliant"] and delivery_c2["workorder_sync"]["ok"],
                       "CL-002 作为另一组目标样布确认交付")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cloths/CL-001/retarget",
                          {"pattern_id": "P-REMAKE-V", "reason": "试图借用已交付 CL-001"}),
            409, "DELIVERED_VERSION_LOCKED", "已交付 CL-001 不能被改目标或借用"
        )
        reporter.expect_error(
            lambda: post(wo_base, "/api/cloths/CL-W01/retarget",
                          {"pattern_id": "P-REMAKE-V", "reason": "试图复用废片"}),
            409, "WASTE_CLOTH_LOCKED", "废片 CL-W01 不能重定目标"
        )

        reporter.step("12. 汇总数据库与进程独立性")
        wo_state = get(wo_base, "/api/state")
        a_state = get(a_base, "/api/state") if False else get(a_base, "/api/records")
        b_state = get(b_base, "/api/records")
        reporter.info(f"工单台库计数：{json.dumps(wo_state['counts'], ensure_ascii=False)}")
        reporter.info(f"甲机库计数：{json.dumps(a_state['counts'], ensure_ascii=False)}")
        reporter.info(f"乙机库计数：{json.dumps(b_state['counts'], ensure_ascii=False)}")
        reporter.check(wo_state["counts"]["deliveries"] == 2, "工单台保存 CL-001/CL-002 两个确认交付")
        reporter.check(a_state["counts"]["seals"] == 2 and b_state["counts"]["inbound_handoffs"] == 2,
                       "两台设备各自保存封样/接管核对记录")
        reporter.check(Path(RUNTIME / "workorder.db").exists()
                       and Path(RUNTIME / "device_a.db").exists()
                       and Path(RUNTIME / "device_b.db").exists(),
                       "三个进程分别拥有独立 SQLite 数据库文件")

        report_path = RUNTIME / "demo-report.txt"
        report_path.write_text("\n".join(reporter.lines) + "\n", encoding="utf-8")
        summary = {
            "passed": all(ok for ok, _, _ in reporter.checks),
            "check_count": len(reporter.checks),
            "failed": [name for ok, name, _ in reporter.checks if not ok],
            "runtime_dir": str(RUNTIME),
            "urls": {"workorder": wo_base, "device_a": a_base, "device_b": b_base},
            "logs": {name: str(path) for name, path in [
                ("workorder", LOG_DIR / "workorder.log"),
                ("device_a", LOG_DIR / "device_a.log"),
                ("device_b", LOG_DIR / "device_b.log")]},
        }
        (RUNTIME / "demo-result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nALL CHECKS PASSED: {len(reporter.checks)} assertions", flush=True)
        print(f"Report: {report_path}", flush=True)
        print(f"Runtime data/logs: {RUNTIME}", flush=True)
        return 0

    except Exception as exc:
        print(f"\nDEMO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        for name, log_path in [("workorder", LOG_DIR / "workorder.log"),
                                ("device_a", LOG_DIR / "device_a.log"),
                                ("device_b", LOG_DIR / "device_b.log")]:
            if log_path.exists():
                print(f"\n--- tail {name} log {log_path} ---", file=sys.stderr, flush=True)
                lines = log_path.read_text(errors="replace").splitlines()[-40:]
                print("\n".join(lines), file=sys.stderr, flush=True)
        try:
            (RUNTIME / "demo-result.json").write_text(
                json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:
            pass
        return 1
    finally:
        for proc in reversed(processes):
            proc.stop()


if __name__ == "__main__":
    raise SystemExit(main())
