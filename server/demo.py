"""Realistic multi-server GPU cluster simulator for instant local preview and testing."""

from __future__ import annotations

import math
import random
import threading
import time
from typing import Any, Dict, List, Optional

from server.store import TelemetryStore


class _SimulatedGPU:
    def __init__(
        self,
        index: int,
        node_id: str,
        name: str,
        vram_total_mb: int,
        power_limit_w: float,
        workload: str,
    ) -> None:
        self.index = index
        self.uuid = f"GPU-DEMO-{node_id}-{index:02d}"
        self.name = name
        self.pci_bus = f"00000000:{16 + index * 12:02x}:00.0"
        self.vram_total_mb = vram_total_mb
        self.power_limit_w = power_limit_w
        self.workload = workload  # "training" | "inference" | "bursty" | "idle" | "hot"
        self.phase = random.uniform(0, math.pi * 2)
        self.temp = 36.0 if workload == "idle" else random.uniform(55.0, 72.0)
        self.util = 2.0 if workload == "idle" else random.uniform(45.0, 92.0)
        self.mem_ratio = 0.01 if workload == "idle" else random.uniform(0.45, 0.88)
        self.pids = [random.randint(12000, 58000) for _ in range(2)]

    def step(self, t: float) -> Dict[str, Any]:
        wave = math.sin(t * 0.15 + self.phase)
        wave2 = math.cos(t * 0.07 + self.phase * 1.3)

        if self.workload == "training":
            target_util = 88.0 + 9.0 * wave + random.uniform(-3.0, 3.0)
            target_mem = 0.84 + 0.04 * wave2
        elif self.workload == "hot":
            target_util = 95.0 + 4.0 * wave + random.uniform(-1.5, 1.5)
            target_mem = 0.94 + 0.03 * wave2
        elif self.workload == "inference":
            target_util = 52.0 + 24.0 * wave + random.uniform(-6.0, 6.0)
            target_mem = 0.62 + 0.05 * wave2
        elif self.workload == "bursty":
            burst = 1.0 if math.sin(t * 0.09 + self.phase) > 0.1 else 0.15
            target_util = 78.0 * burst + random.uniform(-5.0, 5.0)
            target_mem = 0.48 if burst > 0.5 else 0.18
        else:  # idle
            target_util = random.uniform(0.0, 3.0)
            target_mem = random.uniform(0.002, 0.012)

        self.util = max(0.0, min(100.0, self.util * 0.65 + target_util * 0.35))
        self.mem_ratio = max(0.002, min(0.985, self.mem_ratio * 0.8 + target_mem * 0.2))

        target_temp = 33.0 + (self.util / 100.0) * (50.0 if self.workload == "hot" else 39.0) + random.uniform(-0.8, 0.8)
        self.temp = max(29.0, min(92.0, self.temp * 0.78 + target_temp * 0.22))

        mem_used_mb = int(self.vram_total_mb * self.mem_ratio)
        mem_bw_util = int(max(0.0, min(100.0, self.util * random.uniform(0.65, 0.92))))
        idle_power = self.power_limit_w * 0.11
        power_draw = min(
            self.power_limit_w,
            idle_power + (self.power_limit_w - idle_power) * ((self.util / 100.0) ** 0.88) + random.uniform(-8, 8),
        )
        fan_speed = None if "H100" in self.name or "A100" in self.name else int(max(25, min(100, (self.temp - 25) * 1.3)))

        processes = self._build_processes(mem_used_mb)
        return {
            "index": self.index,
            "uuid": self.uuid,
            "name": self.name,
            "vendor": "nvidia",
            "pci_bus": self.pci_bus,
            "utilization_gpu": int(round(self.util)),
            "utilization_memory": mem_bw_util,
            "memory_used_mb": mem_used_mb,
            "memory_total_mb": self.vram_total_mb,
            "temperature_c": int(round(self.temp)),
            "fan_speed_pct": fan_speed,
            "power_draw_w": round(max(15.0, power_draw), 1),
            "power_limit_w": self.power_limit_w,
            "pstate": "P8" if self.util < 5 else "P0",
            "clock_sm_mhz": 210 if self.util < 5 else int(1500 + self.util * 4.5),
            "clock_mem_mhz": 405 if self.util < 5 else 2619,
            "processes": processes,
        }

    def _build_processes(self, mem_used_mb: int) -> List[Dict[str, Any]]:
        if self.workload == "idle" or mem_used_mb < 512:
            return []
        if self.workload == "training":
            return [
                {
                    "pid": self.pids[0],
                    "user": "zhangwei",
                    "name": "python3",
                    "command": "torchrun --nproc_per_node=8 train_qwen_sft.py --bf16",
                    "memory_used_mb": max(256, mem_used_mb - 180),
                    "type": "C",
                }
            ]
        if self.workload == "hot":
            return [
                {
                    "pid": self.pids[0],
                    "user": "mlops",
                    "name": "python3",
                    "command": "deepspeed --num_gpus=4 pretrain_70b.py --zero3",
                    "memory_used_mb": max(256, int(mem_used_mb * 0.96)),
                    "type": "C",
                }
            ]
        if self.workload == "inference":
            return [
                {
                    "pid": self.pids[0],
                    "user": "serving",
                    "name": "vllm",
                    "command": "vllm serve Qwen2.5-72B-Instruct --tensor-parallel-size 4",
                    "memory_used_mb": max(256, int(mem_used_mb * 0.78)),
                    "type": "C",
                },
                {
                    "pid": self.pids[1],
                    "user": "serving",
                    "name": "tritonserver",
                    "command": "tritonserver --model-repository=/models/embed",
                    "memory_used_mb": max(128, int(mem_used_mb * 0.2)),
                    "type": "C",
                },
            ]
        return [
            {
                "pid": self.pids[0],
                "user": "linyu",
                "name": "python3",
                "command": "python3 eval_benchmark.py --batch-size 64",
                "memory_used_mb": max(256, mem_used_mb - 120),
                "type": "C",
            }
        ]


class DemoSimulator:
    """Runs a background thread pushing realistic telemetry for 4 simulated GPU servers."""

    def __init__(self, store: TelemetryStore, interval_sec: float = 2.0) -> None:
        self._store = store
        self._interval = max(0.5, interval_sec)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._start_time = time.time()
        self._specs = self._create_cluster()

    @staticmethod
    def _create_cluster() -> List[Dict[str, Any]]:
        return [
            {
                "node_id": "demo-h100-01",
                "hostname": "gpu-h100-01.cluster",
                "ip": "10.20.1.11",
                "os": "Ubuntu 22.04.4 LTS",
                "driver_version": "550.90.07",
                "cuda_version": "12.4",
                "tags": ["训练集群", "H100", "北京机房"],
                "cpu_cores": 128,
                "ram_total_gb": 1024.0,
                "uptime_base": 1842300,
                "gpus": [
                    _SimulatedGPU(0, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "training"),
                    _SimulatedGPU(1, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "training"),
                    _SimulatedGPU(2, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "training"),
                    _SimulatedGPU(3, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "hot"),
                    _SimulatedGPU(4, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "training"),
                    _SimulatedGPU(5, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "training"),
                    _SimulatedGPU(6, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "idle"),
                    _SimulatedGPU(7, "h100-01", "NVIDIA H100 80GB HBM3", 81559, 700.0, "idle"),
                ],
            },
            {
                "node_id": "demo-a100-02",
                "hostname": "gpu-a100-02.cluster",
                "ip": "10.20.1.12",
                "os": "Ubuntu 22.04.4 LTS",
                "driver_version": "535.161.07",
                "cuda_version": "12.2",
                "tags": ["在线推理", "A100", "北京机房"],
                "cpu_cores": 64,
                "ram_total_gb": 512.0,
                "uptime_base": 3129400,
                "gpus": [
                    _SimulatedGPU(0, "a100-02", "NVIDIA A100-SXM4-80GB", 81920, 400.0, "inference"),
                    _SimulatedGPU(1, "a100-02", "NVIDIA A100-SXM4-80GB", 81920, 400.0, "inference"),
                    _SimulatedGPU(2, "a100-02", "NVIDIA A100-SXM4-80GB", 81920, 400.0, "inference"),
                    _SimulatedGPU(3, "a100-02", "NVIDIA A100-SXM4-80GB", 81920, 400.0, "idle"),
                ],
            },
            {
                "node_id": "demo-4090-03",
                "hostname": "dev-4090-03.lab",
                "ip": "10.20.2.25",
                "os": "Ubuntu 24.04 LTS",
                "driver_version": "555.42.06",
                "cuda_version": "12.5",
                "tags": ["实验开发", "RTX4090", "上海机房"],
                "cpu_cores": 32,
                "ram_total_gb": 256.0,
                "uptime_base": 624100,
                "gpus": [
                    _SimulatedGPU(0, "4090-03", "NVIDIA GeForce RTX 4090", 24564, 450.0, "bursty"),
                    _SimulatedGPU(1, "4090-03", "NVIDIA GeForce RTX 4090", 24564, 450.0, "bursty"),
                    _SimulatedGPU(2, "4090-03", "NVIDIA GeForce RTX 4090", 24564, 450.0, "idle"),
                    _SimulatedGPU(3, "4090-03", "NVIDIA GeForce RTX 4090", 24564, 450.0, "training"),
                ],
            },
            {
                "node_id": "demo-l40s-04",
                "hostname": "render-l40s-04.lab",
                "ip": "10.20.2.31",
                "os": "Rocky Linux 9.4",
                "driver_version": "550.54.15",
                "cuda_version": "12.4",
                "tags": ["多模态生成", "L40S", "上海机房"],
                "cpu_cores": 48,
                "ram_total_gb": 384.0,
                "uptime_base": 910200,
                "gpus": [
                    _SimulatedGPU(0, "l40s-04", "NVIDIA L40S", 46068, 350.0, "inference"),
                    _SimulatedGPU(1, "l40s-04", "NVIDIA L40S", 46068, 350.0, "idle"),
                ],
            },
        ]

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self, prefill_points: int = 20) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            if prefill_points > 0:
                self._prefill(prefill_points)
            self._thread = threading.Thread(target=self._loop, name="demo-simulator", daemon=True)
            self._thread.start()

    def stop(self, clear_nodes: bool = True) -> None:
        with self._lock:
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=3.0)
        if clear_nodes:
            self._store.remove_nodes_by_source("demo")

    def _prefill(self, points: int) -> None:
        base = time.time() - points * self._interval
        for i in range(points):
            t = base + i * self._interval
            self._emit_tick(t, historical=True)
            self._store.get_snapshot(
                include_history=False,
                sparkline_points=0,
                record_cluster_point=True,
                now_override=t,
            )

    def _emit_tick(self, now: float, historical: bool = False) -> None:
        elapsed = now - self._start_time
        for spec in self._specs:
            gpus_data = [g.step(now) for g in spec["gpus"]]
            avg_gpu = sum(g["utilization_gpu"] for g in gpus_data) / max(1, len(gpus_data))
            cpu_pct = round(max(4.0, min(95.0, 12.0 + avg_gpu * 0.42 + random.uniform(-4.0, 4.0))), 1)
            ram_ratio = max(0.15, min(0.88, 0.25 + (avg_gpu / 100.0) * 0.4 + random.uniform(-0.02, 0.02)))
            load_1m = round((cpu_pct / 100.0) * spec["cpu_cores"] * 0.65, 2)
            payload = {
                "node_id": spec["node_id"],
                "hostname": spec["hostname"],
                "ip": spec["ip"],
                "source": "demo",
                "tags": spec["tags"],
                "timestamp": now,
                "os": spec["os"],
                "driver_version": spec["driver_version"],
                "cuda_version": spec["cuda_version"],
                "host": {
                    "cpu_percent": cpu_pct,
                    "cpu_cores": spec["cpu_cores"],
                    "memory_used_gb": round(spec["ram_total_gb"] * ram_ratio, 1),
                    "memory_total_gb": spec["ram_total_gb"],
                    "load_1m": load_1m,
                    "load_5m": round(load_1m * 0.94, 2),
                    "load_15m": round(load_1m * 0.89, 2),
                    "uptime_seconds": int(spec["uptime_base"] + max(0.0, elapsed)),
                },
                "gpus": gpus_data,
                "error": None,
            }
            self._store.ingest(payload, sample_time=now if historical else None)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._emit_tick(time.time())
            self._stop_event.wait(self._interval)
