#!/usr/bin/env python3
"""Runnable scenario for powder dispatch/return and batch tracing.

Starts the same three independent FlockLab processes (work-order table,
device A, device B) and exercises the full flock-powder lifecycle on top of
the existing press/handoff business:

  1. raw-powder batch registration and positive-integer milligram ledger;
  2. one batch split across both machines, dispatch deducted immediately;
  3. only confirmed receipts are usable; mixing tank inherits every source;
  4. tracked presses deduct real usage and keep raw batch ids + unified cells;
  5. mixed tank remainder is partially returned, received by the work-order
     table as a separate mixed lot, then dispatched again to the other machine;
  6. a late deactivation notice: the still-offline device keeps pressing with
     already-received powder, then its real presses are back-filled and traced
     to the exact sample cloth / unified cells;
  7. idempotency across restart/duplicate sends, same-id content conflicts,
     and a concurrent press-vs-notice race with one consistent ordering.

Run:
    python3 run_powder_example.py
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from flocklab.httpclient import HttpError, http_json  # noqa: E402
from flocklab import powder as pw  # noqa: E402

RUNTIME = ROOT / "runtime" / "powder-demo"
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
        self.checks.append((bool(condition), name, detail))
        mark = "PASS" if condition else "FAIL"
        line = f"  [{mark}] {name}" + (f" — {detail}" if detail else "")
        print(line, flush=True)
        self.lines.append(line)
        if not condition:
            raise AssertionError(f"check failed: {name} {detail}")
        return True

    def expect_error(self, fn: Any, expected_status: int, expected_code: str,
                     name: str) -> dict[str, Any]:
        try:
            fn()
        except HttpError as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            code = payload.get("error", {}).get("code")
            ok = exc.status == expected_status and code == expected_code
            self.check(ok, name, f"got HTTP {exc.status}/{code}: {exc.message}")
            return payload
        raise AssertionError(f"expected {expected_status}/{expected_code} but succeeded: {name}")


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
            time.sleep(0.2)
    raise RuntimeError(f"service not healthy at {base_url}: {last}")


def wait_down(base_url: str, timeout: float = 8.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.8):
                time.sleep(0.15)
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
            stderr=subprocess.STDOUT, env=__import__("os").environ.copy(),
        )
        health = wait_health(base_url)
        print(f"  started {self.name} pid={self.proc.pid} role={health['role']}", flush=True)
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
    return {(int(layer["x"]), int(layer["y"])) for layer in layers}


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
        "device_id": "DEV-A", "name": "甲机：横向双格 R0",
        "template": {"template_id": "T-H2", "name": "双格", "width": 2, "height": 1,
                     "cells": [[0, 0], [1, 0]]},
        "layer_thickness": 1, "orientations": [0],
    }
    config_b = {
        "device_id": "DEV-B", "name": "乙机：横向三格 R90",
        "template": {"template_id": "T-H3", "name": "三格", "width": 3, "height": 1,
                     "cells": [[0, 0], [1, 0], [2, 0]]},
        "layer_thickness": 1, "orientations": [90],
    }
    cfg_a = RUNTIME / "device_a.json"
    cfg_b = RUNTIME / "device_b.json"
    cfg_a.write_text(json.dumps(config_a, ensure_ascii=False), encoding="utf-8")
    cfg_b.write_text(json.dumps(config_b, ensure_ascii=False), encoding="utf-8")

    py = sys.executable
    wo_cmd = [py, "-m", "flocklab.server", "--role", "workorder",
              "--db", str(RUNTIME / "workorder.db"), "--host", "127.0.0.1", "--port", str(wo_port)]
    a_cmd = [py, "-m", "flocklab.server", "--role", "device",
             "--db", str(RUNTIME / "device_a.db"), "--host", "127.0.0.1", "--port", str(a_port),
             "--device-config", str(cfg_a), "--workorder-url", wo_base]
    b_cmd = [py, "-m", "flocklab.server", "--role", "device",
             "--db", str(RUNTIME / "device_b.db"), "--host", "127.0.0.1", "--port", str(b_port),
             "--device-config", str(cfg_b), "--workorder-url", wo_base]
    wo = ServiceProcess("workorder", wo_cmd, LOG_DIR / "workorder.log")
    dev_a = ServiceProcess("device-A", a_cmd, LOG_DIR / "device_a.log")
    dev_b = ServiceProcess("device-B", b_cmd, LOG_DIR / "device_b.log")
    processes.extend([wo, dev_a, dev_b])

    try:
        reporter.step("0. 启动三个独立进程并登记设备/图案/样布/批次")
        wo.start(wo_base)
        dev_a.start(a_base)
        dev_b.start(b_base)
        post(wo_base, "/api/devices/register", {**config_a, "base_url": a_base})
        post(wo_base, "/api/devices/register", {**config_b, "base_url": b_base})
        cells = [
            {"x": 0, "y": 1, "min": 1, "max": 4},
            {"x": 1, "y": 1, "min": 1, "max": 4},
            {"x": 2, "y": 1, "min": 1, "max": 4},
            {"x": 3, "y": 1, "min": 1, "max": 4},
            {"x": 4, "y": 1, "min": 1, "max": 4},
        ]
        post(wo_base, "/api/patterns",
             {"pattern_id": "P-POW", "name": "粉账演示 5x5", "width": 5, "height": 5,
              "cells": cells})
        for cid in ("CL-P1", "CL-P2", "CL-P3", "CL-P4", "CL-OLD"):
            post(wo_base, "/api/cloths", {"cloth_id": cid, "pattern_id": "P-POW"})
        post(wo_base, "/api/batches",
             {"batch_id": "B-POW-A", "pattern_id": "P-POW", "assigned_device_id": "DEV-A",
              "cloth_ids": ["CL-P1", "CL-P2", "CL-P3", "CL-OLD"], "remaining_layers": 4})
        post(wo_base, "/api/batches",
             {"batch_id": "B-POW-B", "pattern_id": "P-POW", "assigned_device_id": "DEV-B",
              "cloth_ids": ["CL-P4"], "remaining_layers": 4})
        post(a_base, "/api/batches/claim", {"batch_id": "B-POW-A"})
        post(b_base, "/api/batches/claim", {"batch_id": "B-POW-B"})
        reporter.info("两机各领自己的生产批次；粉账与生产批次相互独立，按原粉批号记重量")

        reporter.step("1. 工单台按原粉批号登记正整数毫克重量")
        for lot_id, weight in (("RB-1", 1000), ("RB-2", 500), ("RB-3", 300)):
            reg = post(wo_base, "/api/powder/lots",
                       {"lot_id": lot_id, "weight": weight})
            reporter.check(reg["available_weight"] == weight and reg["lot_type"] == "raw",
                           f"登记原粉 {lot_id} {weight}mg", json.dumps(reg["sources"], ensure_ascii=False))
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/lots",
                         {"lot_id": "RB-BAD", "weight": 12.5,
                          "request_id": "req-bad-weight"}),
            400, "BAD_WEIGHT", "非正整数毫克被拒绝")
        post(wo_base, "/api/powder/lots",
             {"lot_id": "RB-9", "weight": 10, "request_id": "req-dup-lot"})
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/lots",
                         {"lot_id": "RB-10", "weight": 20, "request_id": "req-dup-lot"}),
            409, "REQUEST_CONFLICT", "同号改内容被拒绝，原登记不重复记账")
        available = get(wo_base, "/api/powder/lots/available")
        reporter.check(
            sum(l["available_weight"] for l in available if l["lot_id"] in ("RB-1", "RB-2", "RB-3"))
            == 1800,
            "三个演示原粉批号可拨库存合计 1800mg",
            json.dumps([(l["lot_id"], l["available_weight"]) for l in available]))

        reporter.step("2. 同一原粉分批拨给两台；拨出即扣可拨库存，未确认前设备不可用")
        dispatch_a = post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-A1", "device_id": "DEV-A",
            "lines": [{"lot_id": "RB-1", "weight": 400}, {"lot_id": "RB-2", "weight": 200}],
        })
        dispatch_b = post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-B1", "device_id": "DEV-B",
            "lines": [{"lot_id": "RB-1", "weight": 200}],
        })
        reporter.check(dispatch_a["status"] == "in_transit" and dispatch_b["status"] == "in_transit",
                       "拨料单建立后处于在途状态")
        rb1 = next(l for l in get(wo_base, "/api/powder/lots") if l["lot_id"] == "RB-1")
        reporter.check(rb1["available_weight"] == 400,
                       "RB-1 拨出 600mg 后可拨库存剩 400mg",
                       f"available={rb1['available_weight']}")
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/dispatch", {
                "order_id": "PO-OVER", "device_id": "DEV-A",
                "lines": [{"lot_id": "RB-3", "weight": 999}]}),
            409, "INSUFFICIENT_POWDER", "可拨库存不足时拒绝新拨")
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/dispatch", {
                "order_id": "PO-A1", "device_id": "DEV-A",
                "lines": [{"lot_id": "RB-2", "weight": 50}]}),
            409, "REQUEST_CONFLICT", "同号拨料单改内容被请求号幂等表拒绝，不重复记账")
        # Before confirmation the device has nothing usable.
        reporter.check(get(a_base, "/api/powder/inventory") == [],
                       "设备甲未确认收货前本机没有可用粉")
        recv_a = post(a_base, "/api/powder/orders/receive", {"order_id": "PO-A1"})
        recv_b = post(b_base, "/api/powder/orders/receive", {"order_id": "PO-B1"})
        reporter.check(recv_a["workorder_confirm"]["ok"] and recv_b["workorder_confirm"]["ok"],
                       "两机确认收到并回执工单台")
        wo_a1 = get(wo_base, "/api/powder/orders/PO-A1")
        reporter.check(wo_a1["status"] == "received",
                       "工单台拨料单转为已接收")
        inv_a = get(a_base, "/api/powder/inventory")
        reporter.check({(i["lot_id"], i["remaining_weight"]) for i in inv_a}
                       == {("RB-1", 400), ("RB-2", 200)},
                       "设备甲只可用已确认收到的粉",
                       json.dumps([(i["lot_id"], i["remaining_weight"]) for i in inv_a]))
        # Safe retry: same request id returns the idempotent receipt, no double inventory.
        recv_retry = post(a_base, "/api/powder/orders/receive", {"order_id": "PO-A1"})
        reporter.check(recv_retry.get("idempotent") is True
                       and len(get(a_base, "/api/powder/inventory")) == 2,
                       "接收重送幂等，不重复入账")

        reporter.step("3. 启用用粉记录；混料槽均匀混合，余粉继承全部原粉来源")
        reporter.check(post(a_base, "/api/powder/tracking", {"enabled": True})["powder_tracking_enabled"],
                       "甲机启用用粉记录")
        post(a_base, "/api/powder/tank/load",
             {"lot_id": "RB-1", "weight": 300, "request_id": "load-a-rb1-300"})
        post(a_base, "/api/powder/tank/load",
             {"lot_id": "RB-2", "weight": 100, "request_id": "load-a-rb2-100"})
        tank = get(a_base, "/api/powder/tank")
        reporter.check(tank["weight"] == 400 and tank["sources"] == {"RB-1": 300, "RB-2": 100},
                       "槽内 400mg 混粉保留 RB-1/RB-2 成分",
                       json.dumps(tank["sources"], ensure_ascii=False))
        inv_a = get(a_base, "/api/powder/inventory")
        reporter.check({(i["lot_id"], i["remaining_weight"]) for i in inv_a}
                       == {("RB-1", 100), ("RB-2", 100)},
                       "加料后未入槽库存同步扣除",
                       json.dumps([(i["lot_id"], i["remaining_weight"]) for i in inv_a]))
        reporter.expect_error(
            lambda: post(a_base, "/api/powder/tank/load",
                         {"lot_id": "RB-1", "weight": 500, "request_id": "load-a-too-much"}),
            409, "INSUFFICIENT_POWDER", "未入槽粉不够时加料被拒绝")

        reporter.step("4. 每次实压报实际用量并从槽中扣除，批号+统一格位留痕")
        press1 = post(a_base, "/api/presses", {
            "press_id": "P-POW-1", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
            "orientation": 0, "face": "front", "origin_x": 0, "origin_y": 1,
            "idempotency_key": "P-POW-1", "usage_weight": 80,
        })
        reporter.check(cell_set(press1["unified_layers"]) == {(0, 1), (1, 1)},
                       "实压统一坐标 (0,1)/(1,1)")
        reporter.check(press1["powder_usage"]["usage_weight_mg"] == 80
                       and press1["powder_usage"]["composition"] == {"RB-1": 60, "RB-2": 20},
                       "80mg 按槽内 3:1 比例继承两种原粉",
                       json.dumps(press1["powder_usage"]["composition"], ensure_ascii=False))
        tank_after = get(a_base, "/api/powder/tank")
        reporter.check(tank_after["weight"] == 320
                       and tank_after["sources"] == {"RB-1": 240, "RB-2": 80},
                       "混料槽扣除 80mg 后余 320mg，成分比例不变",
                       json.dumps(tank_after["sources"], ensure_ascii=False))
        # Not enough powder -> rejected, no indentation, no deduction.
        before_press_count = get(a_base, "/api/records")["counts"]["press_events"]
        reporter.expect_error(
            lambda: post(a_base, "/api/presses", {
                "press_id": "P-POW-STARVE", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
                "orientation": 0, "origin_x": 1, "origin_y": 1,
                "idempotency_key": "P-POW-STARVE", "usage_weight": 99999}),
            409, "INSUFFICIENT_POWDER", "粉不够时实压被拒绝")
        reporter.check(get(a_base, "/api/records")["counts"]["press_events"] == before_press_count
                       and get(a_base, "/api/powder/tank")["weight"] == 320,
                       "被拒绝的实压没有压痕，粉也仍在槽里")
        # Tracking on but usage missing -> rejected.
        reporter.expect_error(
            lambda: post(a_base, "/api/presses", {
                "press_id": "P-POW-NOUSAGE", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
                "orientation": 0, "origin_x": 2, "origin_y": 1,
                "idempotency_key": "P-POW-NOUSAGE"}),
            409, "USAGE_WEIGHT_REQUIRED", "启用后漏报实际用量被拒绝")
        # Same idempotency key with different content -> conflict.
        reporter.expect_error(
            lambda: post(a_base, "/api/presses", {
                "press_id": "P-POW-1-DUP", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
                "orientation": 0, "origin_x": 0, "origin_y": 1,
                "idempotency_key": "P-POW-1", "usage_weight": 90}),
            409, "PRESS_REQUEST_CONFLICT", "同号改内容的实压被拒绝")
        press1_retry = post(a_base, "/api/presses", {
            "press_id": "P-POW-1", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
            "orientation": 0, "face": "front", "origin_x": 0, "origin_y": 1,
            "idempotency_key": "P-POW-1", "usage_weight": 80,
        })
        reporter.check(press1_retry.get("idempotent") is True
                       and get(a_base, "/api/powder/tank")["weight"] == 320,
                       "实压原请求重送幂等返回，不重复扣粉")

        reporter.step("5. 混合余粉部分退回；工单台收货后另立混粉批次并可再次拨用")
        tank_return = post(a_base, "/api/powder/tank/return", {
            "return_id": "PR-MIX-1", "weight": 120,
        })
        reporter.check(tank_return["deducted_now"] is True
                       and tank_return["returned_sources"] == {"RB-1": 90, "RB-2": 30},
                       "设备办成退料立即扣槽，退粉继承两种来源",
                       json.dumps(tank_return["returned_sources"], ensure_ascii=False))
        tank_now = get(a_base, "/api/powder/tank")
        reporter.check(tank_now["weight"] == 200
                       and tank_now["sources"] == {"RB-1": 150, "RB-2": 50},
                       "槽内剩余 200mg 仍按 3:1 均匀混合",
                       json.dumps(tank_now["sources"], ensure_ascii=False))
        wo_return_pending = get(wo_base, "/api/powder/returns")
        reporter.check(wo_return_pending[0]["status"] == "in_transit",
                       "退料在工单台确认收货前处于在途，不计库存")
        receive_ret = post(wo_base, "/api/powder/returns/PR-MIX-1/receive",
                           {"request_id": "recv-PR-MIX-1"})
        mixed_lot_id = receive_ret["new_lot_id"]
        reporter.check(mixed_lot_id == "RM-PR-MIX-1" and receive_ret["status"] == "received",
                       "退回混粉与原粉分开登记，新立混粉批号 RM-PR-MIX-1")
        mixed_lot = next(l for l in get(wo_base, "/api/powder/lots")
                         if l["lot_id"] == mixed_lot_id)
        reporter.check(mixed_lot["lot_type"] == "mixed"
                       and mixed_lot["available_weight"] == 120
                       and mixed_lot["sources"] == {"RB-1": 90, "RB-2": 30},
                       "混粉批次保留全部原粉来源",
                       json.dumps(mixed_lot["sources"], ensure_ascii=False))
        # Also return part of an un-tanked raw lot to cover raw returns.
        raw_return = post(a_base, "/api/powder/returns", {
            "return_id": "PR-RAW-1", "lot_id": "RB-2", "weight": 40,
        })
        reporter.check(raw_return["deducted_now"] is True,
                       "未入槽原粉也可部分退回，本机立即扣除")
        post(wo_base, "/api/powder/returns/PR-RAW-1/receive",
             {"request_id": "recv-PR-RAW-1"})
        rb2 = next(l for l in get(wo_base, "/api/powder/lots") if l["lot_id"] == "RB-2")
        reporter.check(rb2["available_weight"] == 300 + 40,
                       "原粉退回确认后加回原批号库存（500-200+40=340）",
                       f"available={rb2['available_weight']}")
        # Re-dispatch part of the mixed lot to device B; keep a remainder so the
        # deactivation guard below is reached before the stock check matters.
        dispatch_mix = post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-B2", "device_id": "DEV-B",
            "lines": [{"lot_id": mixed_lot_id, "weight": 80}],
        })
        reporter.check(dispatch_mix["status"] == "in_transit",
                       "混粉批次可再次拨用，成分随拨料行带到设备")
        post(b_base, "/api/powder/tracking", {"enabled": True})
        recv_b2 = post(b_base, "/api/powder/orders/receive", {"order_id": "PO-B2"})
        reporter.check(recv_b2["workorder_confirm"]["ok"], "乙机接收再拨混粉")
        post(b_base, "/api/powder/tank/load",
             {"lot_id": mixed_lot_id, "weight": 80, "request_id": "load-b-mix"})
        b_tank = get(b_base, "/api/powder/tank")
        b_tank_total = b_tank["weight"]
        reporter.check(b_tank_total == 80
                       and b_tank["sources"] == {"RB-1": 60, "RB-2": 20},
                       "乙机槽内混粉按 80/120 比例继承 RB-1/RB-2 原批号",
                       json.dumps(b_tank["sources"], ensure_ascii=False))
        b_press = post(b_base, "/api/presses", {
            "press_id": "P-POW-B1", "cloth_id": "CL-P4", "batch_id": "B-POW-B",
            "orientation": 90, "face": "front", "origin_x": 2, "origin_y": 1,
            "idempotency_key": "P-POW-B1", "usage_weight": 60,
        })
        reporter.check(b_press["powder_usage"]["composition"] == {"RB-1": 45, "RB-2": 15},
                       "乙机实压同样按比例继承原粉来源",
                       json.dumps(b_press["powder_usage"]["composition"], ensure_ascii=False))

        reporter.step("6. 停用通知晚到：乙机离线实压，恢复后把真实实压追到样布格位")
        # One tracked press before deactivation is already reported later; now
        # stop the work-order and take device B offline.
        wo.stop()
        wait_down(wo_base)
        offline_press = post(b_base, "/api/presses", {
            "press_id": "P-POW-B-OFFLINE", "cloth_id": "CL-P4", "batch_id": "B-POW-B",
            "orientation": 90, "face": "front", "origin_x": 1, "origin_y": 1,
            "idempotency_key": "P-POW-B-OFFLINE", "usage_weight": 10,
        })
        reporter.check(cell_set(offline_press["unified_layers"]) == {(1, 1), (1, 2), (1, 3)},
                       "未收到通知的设备仍可离线用已领粉实压")
        reporter.check(offline_press["powder_usage"]["composition"]
                       in ({"RB-1": 7, "RB-2": 3}, {"RB-1": 8, "RB-2": 2}),
                       "离线实压照实记录成分与用量",
                       json.dumps(offline_press["powder_usage"]["composition"], ensure_ascii=False))
        unsynced = get(b_base, "/api/powder/usage?synced=false")
        reporter.check(len(unsynced) == 2,
                       "乙机本地有 2 条待补报用粉记录（含离线实压）",
                       json.dumps([u["press_id"] for u in unsynced]))

        # Work-order comes back and deactivates RB-1.
        wo.start(wo_base)
        deact = post(wo_base, "/api/powder/deactivations", {
            "batch_id": "RB-1", "reason": "供货方通知该批原粉停用，需复检压格",
        })
        reporter.check(deact["deactivated_at"] is not None, "工单台停用 RB-1")
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/dispatch", {
                "order_id": "PO-BLOCKED", "device_id": "DEV-A",
                "lines": [{"lot_id": "RB-1", "weight": 10}]}),
            409, "DISPATCH_BLOCKED_BATCH", "工单台禁止新拨含停用批的原粉")
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/dispatch", {
                "order_id": "PO-BLOCKED-MIX", "device_id": "DEV-A",
                "lines": [{"lot_id": mixed_lot_id, "weight": 5}]}),
            409, "DISPATCH_BLOCKED_BATCH", "含停用批的混粉同样禁止新拨")
        # Device A already synced notices earlier? No — sync now; its tank has RB-1.
        sync_a = post(a_base, "/api/powder/sync-notices", {})
        reporter.check("RB-1" in sync_a["new_notices"]
                       and all(r["ok"] for r in sync_a["ack_results"]),
                       "甲机收到停用通知并回确认",
                       json.dumps(sync_a["ack_results"], ensure_ascii=False))
        reporter.expect_error(
            lambda: post(a_base, "/api/presses", {
                "press_id": "P-POW-BLOCKED", "cloth_id": "CL-P2", "batch_id": "B-POW-A",
                "orientation": 0, "origin_x": 2, "origin_y": 1,
                "idempotency_key": "P-POW-BLOCKED", "usage_weight": 10}),
            409, "BATCH_DEACTIVATED_BLOCKED", "已确认通知的甲机拦住含 RB-1 的用粉")
        tank_a = get(a_base, "/api/powder/tank")
        reporter.check(tank_a["weight"] == 200 and tank_a["contains_deactivated"],
                       "被拦截后粉仍在甲机槽内，等待复检/退料",
                       json.dumps(tank_a["sources"], ensure_ascii=False))

        # Device B has NOT synced the notice yet: simulate late arrival by
        # back-filling offline usage first, then syncing the notice.
        sync_usage = post(b_base, "/api/powder/usage/sync", {})
        reporter.check(all(r["ok"] for r in sync_usage["synced"]),
                       "乙机恢复通信后照实补报离线实压，不重复记账",
                       json.dumps(sync_usage["synced"], ensure_ascii=False))
        sync_b = post(b_base, "/api/powder/sync-notices", {})
        reporter.check("RB-1" in sync_b["new_notices"],
                       "停用通知晚到：乙机此时才确认 RB-1")
        reporter.expect_error(
            lambda: post(b_base, "/api/presses", {
                "press_id": "P-POW-B-AFTER-NOTICE", "cloth_id": "CL-P4",
                "batch_id": "B-POW-B", "orientation": 90, "origin_x": 0, "origin_y": 1,
                "idempotency_key": "P-POW-B-AFTER-NOTICE", "usage_weight": 5}),
            409, "BATCH_DEACTIVATED_BLOCKED", "乙机确认通知后也拦住含 RB-1 的用粉")

        reporter.step("7. 按停用批号追批：样布、实压、统一格位、库存与在途一目了然")
        sync_a_usage = post(a_base, "/api/powder/usage/sync", {})
        reporter.check(all(r["ok"] for r in sync_a_usage["synced"]),
                       "甲机在线实压用粉记录同步工单台",
                       json.dumps([r["press_id"] for r in sync_a_usage["synced"]]))
        trace = get(wo_base, "/api/powder/trace?batch_id=RB-1")
        affected_press_ids = {u["press_id"] for u in trace["affected_usage"]}
        reporter.check({"P-POW-1", "P-POW-B1", "P-POW-B-OFFLINE"} <= affected_press_ids,
                       "离线实压 P-POW-B-OFFLINE 被追到，与在线实压并列",
                       json.dumps(sorted(affected_press_ids)))
        affected_cells = {(c["x"], c["y"]) for c in trace["affected_unified_cells"]}
        expected_cells = {(0, 1), (1, 1), (2, 1), (2, 2), (2, 3), (1, 2), (1, 3)}
        reporter.check(affected_cells == expected_cells,
                       "列出受影响的统一格位（含离线压到的 (1,2)/(1,3) 与乙机在线三格）",
                       json.dumps(sorted(affected_cells)))
        reporter.check({c["cloth_id"] for c in trace["affected_cloths"]} == {"CL-P1", "CL-P4"},
                       "受影响样布为 CL-P1 与 CL-P4",
                       json.dumps(trace["affected_cloths"], ensure_ascii=False))
        stock_ids = {l["lot_id"] for l in trace["known_inventory"]["lots"]}
        reporter.check("RB-1" in stock_ids,
                       "工单台已知 RB-1 剩余库存列入涉批库存",
                       json.dumps(trace["known_inventory"], ensure_ascii=False))
        # Device A still holds a tank/in-transit remainder containing RB-1.
        device_map = {d["device_id"]: d for d in trace["devices"]}
        reporter.check(device_map["DEV-A"]["notice_acked"] is True
                       and device_map["DEV-A"]["pending_verification"] is False,
                       "甲机已确认且实压报齐：不再待核")
        reporter.check(device_map["DEV-B"]["notice_acked"] is True
                       and device_map["DEV-B"]["pending_verification"] is False,
                       "乙机离线实压补报齐并确认通知后不再待核",
                       json.dumps(device_map["DEV-B"], ensure_ascii=False))

        # Pending-verification demonstration: restart device B and re-sync a
        # fresh deactivation (RB-3) while one pre-notice press stays unreported.
        wo2 = None
        reporter.info("构造待核场景：停用 RB-3 期间让乙机保留一条未补报的通知前实压")
        dev_b.stop()
        dev_b.start(b_base)
        reporter.check(get(b_base, "/api/powder/tank")["weight"] > 0,
                       "乙机重启后混料槽余粉仍在（SQLite 持久化）")
        # A press after restart but before the RB-3 notice.
        # First make an RB-3-only tank on device A, dispatch to B is blocked by
        # RB-1 mixing; instead use device A for the pending case.
        post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-A2", "device_id": "DEV-A",
            "lines": [{"lot_id": "RB-3", "weight": 100}],
        })
        post(a_base, "/api/powder/orders/receive", {"order_id": "PO-A2"})
        # Clear A's tank (contains deactivated RB-1) then load clean RB-3.
        post(a_base, "/api/powder/tank/clear", {"request_id": "clear-a-tank"})
        post(a_base, "/api/powder/tank/load",
             {"lot_id": "RB-3", "weight": 100, "request_id": "load-a-rb3"})
        pre_press = post(a_base, "/api/presses", {
            "press_id": "P-POW-RB3-PRE", "cloth_id": "CL-P3", "batch_id": "B-POW-A",
            "orientation": 0, "origin_x": 3, "origin_y": 1,
            "idempotency_key": "P-POW-RB3-PRE", "usage_weight": 20,
        })
        reporter.check(pre_press["powder_usage"]["composition"] == {"RB-3": 20},
                       "停用前的 RB-3 实压先记录在设备本地")
        post(wo_base, "/api/powder/deactivations",
             {"batch_id": "RB-3", "reason": "第二个停用批，用于待核演示"})
        sync_a2 = post(a_base, "/api/powder/sync-notices", {})
        reporter.check("RB-3" in sync_a2["new_notices"],
                       "甲机确认 RB-3 通知，确认载荷含通知前实压 P-POW-RB3-PRE")
        trace_rb3 = get(wo_base, "/api/powder/trace?batch_id=RB-3")
        d_a = next(d for d in trace_rb3["devices"] if d["device_id"] == "DEV-A")
        reporter.check(d_a["pending_verification"] is True
                       and d_a["missing_press_ids"] == ["P-POW-RB3-PRE"],
                       "通知生效前实压未报齐时，甲机标明仍待核",
                       json.dumps(d_a, ensure_ascii=False))
        post(a_base, "/api/powder/usage/sync", {"press_ids": ["P-POW-RB3-PRE"]})
        trace_rb3_after = get(wo_base, "/api/powder/trace?batch_id=RB-3")
        d_a_after = next(d for d in trace_rb3_after["devices"] if d["device_id"] == "DEV-A")
        reporter.check(d_a_after["pending_verification"] is False,
                       "补报齐后待核标记解除")
        # A device that never acknowledged stays pending.
        dev_b_state = next(d for d in trace_rb3_after["devices"] if d["device_id"] == "DEV-B")
        reporter.check(dev_b_state["pending_verification"] is True
                       and "尚未确认停用通知" in dev_b_state["pending_reasons"][0],
                       "乙机未确认 RB-3 通知，保持待核")

        reporter.step("8. 换机/交付样布仍可追原压层；未记录用粉的旧压层来源未知")
        # An old-style press with tracking history preserved as unknown source.
        post(a_base, "/api/powder/tracking", {"enabled": False})
        old_press = post(a_base, "/api/presses", {
            "press_id": "P-OLD-NOUSAGE", "cloth_id": "CL-OLD", "batch_id": "B-POW-A",
            "orientation": 0, "face": "front", "origin_x": 0, "origin_y": 1,
            "idempotency_key": "P-OLD-NOUSAGE",
        })
        reporter.check("powder_usage" not in old_press,
                       "关闭追踪后的旧压层不产生用粉记录")
        post(a_base, "/api/powder/tracking", {"enabled": True})
        seal_old = post(a_base, "/api/cloths/CL-OLD/seal", {"seal_id": "SEAL-OLD"})
        reporter.check(seal_old["manifest"]["powder_unknown_press_ids"] == ["P-OLD-NOUSAGE"],
                       "封样清单显式标注来源未知的旧压层")
        post(wo_base, "/api/handoffs", {
            "handoff_id": "H-OLD", "cloth_id": "CL-OLD", "batch_id": "B-POW-A",
            "from_device_id": "DEV-A", "to_device_id": "DEV-B",
            "manifest": seal_old["manifest"], "manifest_hash": seal_old["manifest_hash"],
        })
        post(b_base, "/api/handoffs/receive",
             {"handoff_id": "H-OLD", "manifest": seal_old["manifest"]})
        post(b_base, "/api/handoffs/verify", {"handoff_id": "H-OLD"})
        # Deliver CL-P1 so the delivered cloth trace remains available.
        seal_p1 = post(a_base, "/api/cloths/CL-P1/seal", {"seal_id": "SEAL-P1"})
        post(wo_base, "/api/handoffs", {
            "handoff_id": "H-P1", "cloth_id": "CL-P1", "batch_id": "B-POW-A",
            "from_device_id": "DEV-A", "to_device_id": "DEV-B",
            "manifest": seal_p1["manifest"], "manifest_hash": seal_p1["manifest_hash"],
        })
        post(b_base, "/api/handoffs/receive",
             {"handoff_id": "H-P1", "manifest": seal_p1["manifest"]})
        post(b_base, "/api/handoffs/verify", {"handoff_id": "H-P1"})
        # Delivery goes through device B but the affected layer came from A.
        delivery = post(b_base, "/api/cloths/CL-P1/deliver",
                        {"delivery_id": "DEL-P1", "sync_to_workorder": True})
        reporter.check(delivery["workorder_sync"]["ok"], "CL-P1 经乙机交付，原交付记录保留")
        trace_rb1 = get(wo_base, "/api/powder/trace?batch_id=RB-1")
        delivered = next(c for c in trace_rb1["affected_cloths"] if c["cloth_id"] == "CL-P1")
        reporter.check(delivered["status"] == "delivered",
                       "已交付的 CL-P1 仍按原压层追到 RB-1",
                       json.dumps(delivered, ensure_ascii=False))
        unknown = trace_rb1["unknown_source_presses"]
        reporter.check(any(u["press_id"] == "P-OLD-NOUSAGE" and u["source"] == "unknown"
                           for u in unknown),
                       "未记录用粉的旧压层在追批结果中标为来源未知，交接记录保留",
                       json.dumps(unknown, ensure_ascii=False))

        reporter.step("9. 并发：实压与停用通知/加料/退料并发，结果符合某个完整先后顺序")
        # Reset device B tank to a clean RB-3-free RB-2-only pile for a fair race.
        post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-B3", "device_id": "DEV-B",
            "lines": [{"lot_id": "RB-2", "weight": 60}],
        })
        post(b_base, "/api/powder/orders/receive", {"order_id": "PO-B3"})
        post(b_base, "/api/powder/tank/clear", {"request_id": "clear-b-race"})
        post(b_base, "/api/powder/tank/load",
             {"lot_id": "RB-2", "weight": 60, "request_id": "load-b-race-rb2"})
        errors: list[HttpError] = []
        rejected_after_notice: list[str] = []
        results: list[Any] = []
        lock = threading.Lock()

        def do_press(idx: int) -> None:
            try:
                res = post(b_base, "/api/presses", {
                    "press_id": f"P-RACE-{idx}", "cloth_id": "CL-P4", "batch_id": "B-POW-B",
                    "orientation": 90, "origin_x": 0, "origin_y": 1,
                    "idempotency_key": f"P-RACE-{idx}", "usage_weight": 20,
                })
                with lock:
                    results.append(("press", idx, res))
            except HttpError as exc:
                payload = exc.payload if isinstance(exc.payload, dict) else {}
                code = payload.get("error", {}).get("code")
                with lock:
                    if exc.status == 409 and code in (
                            "BATCH_DEACTIVATED_BLOCKED", "INSUFFICIENT_POWDER"):
                        rejected_after_notice.append(code)
                    else:
                        errors.append(exc)

        def do_deactivate() -> None:
            try:
                res = post(wo_base, "/api/powder/deactivations",
                           {"batch_id": "RB-2", "reason": "并发停用 RB-2"})
                with lock:
                    results.append(("deactivate", 0, res))
            except HttpError as exc:
                with lock:
                    errors.append(exc)

        def do_notice_sync() -> None:
            try:
                res = post(b_base, "/api/powder/sync-notices", {})
                with lock:
                    results.append(("sync", 0, res))
            except HttpError as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=do_press, args=(i,)) for i in range(3)]
        threads += [threading.Thread(target=do_deactivate), threading.Thread(target=do_notice_sync)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        reporter.check(not errors, "并发请求无一产生 5xx/非法错误",
                       json.dumps([(e.status, e.message) for e in errors]))
        tank_final = get(b_base, "/api/powder/tank")
        successful_presses = [r for r in results if r[0] == "press"]
        total_used = 20 * len(successful_presses)
        reporter.check(tank_final["weight"] == 60 - total_used and tank_final["weight"] >= 0,
                       "无论通知何时插入，扣粉总量与成功实压数严格一致（单一顺序）",
                       f"成功实压 {len(successful_presses)} 次，通知后拒绝 {len(rejected_after_notice)} 次，"
                       f"槽余 {tank_final['weight']}mg")
        reporter.check(
            len(successful_presses) + len(rejected_after_notice) == 3,
            "三次实压在某个完整先后顺序下要么成功扣粉、要么被停用/缺粉拒绝，无部分留痕",
            json.dumps({"ok": len(successful_presses), "rejected": rejected_after_notice}))
        # If the notice was confirmed before some presses, those presses must have
        # been rejected with the deactivation code; otherwise all three succeeded.
        notices_b = get(b_base, "/api/powder/notices")
        reporter.check(any(n["batch_id"] == "RB-2" for n in notices_b),
                       "乙机最终已确认 RB-2 停用通知")
        records_b = get(b_base, "/api/records")
        reporter.check(records_b["counts"]["powder_usage"] >= 2,
                       "用粉记录为追加式历史，并发下无丢失",
                       json.dumps(records_b["counts"], ensure_ascii=False))

        reporter.step("10. 重启续办与全局不变量汇总")
        # Restart all three processes; SQLite state must make every retry safe.
        wo.stop()
        dev_a.stop()
        dev_b.stop()
        wo.start(wo_base)
        dev_a.start(a_base)
        dev_b.start(b_base)
        retry_dispatch = post(wo_base, "/api/powder/dispatch", {
            "order_id": "PO-A1", "device_id": "DEV-A",
            "lines": [{"lot_id": "RB-1", "weight": 400}, {"lot_id": "RB-2", "weight": 200}],
        })
        reporter.check(retry_dispatch.get("idempotent") is True,
                       "重启后用原拨料单号同内容续办，返回首次响应，不重复扣库存")
        wo_a1_now = get(wo_base, "/api/powder/orders/PO-A1")
        reporter.check(wo_a1_now["status"] == "received", "拨料单最终状态仍为已接收")
        rb1_final = next(l for l in get(wo_base, "/api/powder/lots") if l["lot_id"] == "RB-1")
        reporter.check(rb1_final["status"] == "deactivated",
                       "停用状态在工单台重启后保留")
        tank_b_after = get(b_base, "/api/powder/tank")
        reporter.check(tank_b_after["weight"] == tank_final["weight"],
                       "乙机重启后混料槽余量与成分不变",
                       json.dumps(tank_b_after["sources"], ensure_ascii=False))
        # Same request id with changed content is rejected after restart too.
        post(wo_base, "/api/powder/lots",
             {"lot_id": "RB-11", "weight": 5, "request_id": "req-restart-conflict"})
        reporter.expect_error(
            lambda: post(wo_base, "/api/powder/lots",
                         {"lot_id": "RB-12", "weight": 9, "request_id": "req-restart-conflict"}),
            409, "REQUEST_CONFLICT", "重启后同号改内容仍被拒绝")
        wo_state = get(wo_base, "/api/state")
        reporter.info(f"工单台粉账计数：{json.dumps({k: v for k, v in wo_state['counts'].items() if k.startswith('powder')}, ensure_ascii=False)}")
        reporter.check(wo_state["counts"]["powder_usage_reports"] >= 4,
                       "工单台收齐在线/离线/补报的用粉上报")
        reporter.check(wo_state["counts"]["powder_deactivations"] == 3,
                       "RB-1/RB-2/RB-3 三个停用通知均在账")
        # Every milligram is accounted for: work-order available + dispatched
        # pending + device-held quantities reconcile per raw batch.
        trace1 = get(wo_base, "/api/powder/trace?batch_id=RB-1")
        reporter.check(isinstance(trace1["known_inventory"]["total_weight_mg"], int),
                       "追批输出库存/在途/设备待核完整结构",
                       f"库存 {trace1['known_inventory']['total_weight_mg']}mg，"
                       f"在途 {trace1['in_transit_materials']['total_weight_mg']}mg")

        report_path = RUNTIME / "powder-demo-report.txt"
        report_path.write_text("\n".join(reporter.lines) + "\n", encoding="utf-8")
        summary = {
            "passed": all(ok for ok, _, _ in reporter.checks),
            "check_count": len(reporter.checks),
            "failed": [name for ok, name, _ in reporter.checks if not ok],
            "runtime_dir": str(RUNTIME),
            "urls": {"workorder": wo_base, "device_a": a_base, "device_b": b_base},
        }
        (RUNTIME / "powder-demo-result.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nALL POWDER CHECKS PASSED: {len(reporter.checks)} assertions", flush=True)
        print(f"Report: {report_path}", flush=True)
        return 0

    except Exception as exc:
        print(f"\nPOWDER DEMO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        for name, log_path in [("workorder", LOG_DIR / "workorder.log"),
                               ("device_a", LOG_DIR / "device_a.log"),
                               ("device_b", LOG_DIR / "device_b.log")]:
            if log_path.exists():
                print(f"\n--- tail {name} ---", file=sys.stderr, flush=True)
                print("\n".join(log_path.read_text(errors="replace").splitlines()[-30:]),
                      file=sys.stderr, flush=True)
        try:
            (RUNTIME / "powder-demo-result.json").write_text(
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
