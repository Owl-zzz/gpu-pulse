#!/usr/bin/env python3
"""Zero-dependency GPU telemetry agent for multi-server real-time monitoring.

Deploy this single file to any Linux/Windows/macOS GPU server with Python 3.8+:
    python3 gpu_agent.py --server http://<monitor-host>:8765 --interval 2

Supports:
  - NVIDIA GPUs via `nvidia-smi -q -x` (with CSV fallback)
  - AMD GPUs via `rocm-smi --json` (fallback when nvidia-smi is absent)
  - Host CPU, RAM, load average, uptime, and GPU process user/command enrichment
  - Mock mode (`--mock`) for testing connectivity without physical GPUs
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple


_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_PREV_CPU_TIMES: Optional[Tuple[int, int]] = None


def _parse_number(text: Optional[str], default: float = 0.0) -> float:
    if not text:
        return default
    cleaned = text.strip()
    if not cleaned or cleaned.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]", "NONE"):
        return default
    match = _NUM_RE.search(cleaned)
    if not match:
        return default
    try:
        return float(match.group(0))
    except ValueError:
        return default


def _parse_optional_int(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    cleaned = text.strip()
    if not cleaned or cleaned.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]", "NONE"):
        return None
    match = _NUM_RE.search(cleaned)
    if not match:
        return None
    try:
        return int(round(float(match.group(0))))
    except ValueError:
        return None


def _detect_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def _detect_os_name() -> str:
    if os.path.exists("/etc/os-release"):
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return f"{platform.system()} {platform.release()}"


def _read_linux_cpu_percent() -> float:
    global _PREV_CPU_TIMES
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            first = f.readline().strip().split()
        if not first or first[0] != "cpu":
            return 0.0
        values = [int(v) for v in first[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        if _PREV_CPU_TIMES is None:
            _PREV_CPU_TIMES = (idle, total)
            time.sleep(0.05)
            with open("/proc/stat", "r", encoding="utf-8") as f2:
                second = f2.readline().strip().split()
            values2 = [int(v) for v in second[1:]]
            idle2 = values2[3] + (values2[4] if len(values2) > 4 else 0)
            total2 = sum(values2)
            _PREV_CPU_TIMES = (idle2, total2)
            d_idle = idle2 - idle
            d_total = total2 - total
        else:
            prev_idle, prev_total = _PREV_CPU_TIMES
            _PREV_CPU_TIMES = (idle, total)
            d_idle = idle - prev_idle
            d_total = total - prev_total
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)
    except OSError:
        return 0.0


def _subprocess_kwargs() -> Dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _find_nvidia_smi() -> Optional[str]:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ]
        for path in candidates:
            if os.path.exists(path):
                return path
    return None


def _collect_windows_mem_uptime() -> Tuple[float, float, int]:
    """Read Windows RAM (used GB, total GB) and uptime (seconds) using stdlib ctypes."""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        total_gb = used_gb = 0.0
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            total_gb = round(mem.ullTotalPhys / (1024 ** 3), 2)
            used_gb = round((mem.ullTotalPhys - mem.ullAvailPhys) / (1024 ** 3), 2)
        uptime_s = int(kernel32.GetTickCount64() // 1000)
        return used_gb, total_gb, uptime_s
    except Exception:  # noqa: BLE001
        return 0.0, 0.0, 0


def _collect_host_metrics() -> Dict[str, Any]:
    cpu_cores = os.cpu_count() or 1
    cpu_percent = 0.0
    mem_total_gb = 0.0
    mem_used_gb = 0.0
    load_1m = load_5m = load_15m = 0.0
    uptime_seconds = 0

    try:
        l1, l5, l15 = os.getloadavg()
        load_1m, load_5m, load_15m = round(l1, 2), round(l5, 2), round(l15, 2)
    except (OSError, AttributeError):
        pass

    if os.path.exists("/proc/meminfo"):
        cpu_percent = _read_linux_cpu_percent()
        try:
            meminfo: Dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        val = parts[1].strip().split()[0]
                        if val.isdigit():
                            meminfo[parts[0]] = int(val)
            total_kb = meminfo.get("MemTotal", 0)
            avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            used_kb = max(0, total_kb - avail_kb)
            mem_total_gb = round(total_kb / (1024 * 1024), 2)
            mem_used_gb = round(used_kb / (1024 * 1024), 2)
        except OSError:
            pass
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                uptime_seconds = int(float(f.read().split()[0]))
        except (OSError, ValueError):
            pass
    else:
        cpu_percent = round(min(100.0, (load_1m / max(1, cpu_cores)) * 100.0), 1)
        if platform.system() == "Darwin":
            try:
                out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2)
                mem_total_gb = round(int(out.strip()) / (1024 ** 3), 2)
            except Exception:  # noqa: BLE001
                pass
        elif sys.platform == "win32":
            mem_used_gb, mem_total_gb, uptime_seconds = _collect_windows_mem_uptime()

    return {
        "cpu_percent": cpu_percent,
        "cpu_cores": cpu_cores,
        "memory_used_gb": mem_used_gb,
        "memory_total_gb": mem_total_gb,
        "load_1m": load_1m,
        "load_5m": load_5m,
        "load_15m": load_15m,
        "uptime_seconds": uptime_seconds,
    }


def _enrich_pids(pids: List[int]) -> Dict[int, Tuple[str, str]]:
    """Map PID -> (username, full_command) using `ps` on Unix (graceful no-op on Windows)."""
    if not pids or sys.platform == "win32":
        return {}
    pid_str = ",".join(str(p) for p in sorted(set(pids)) if p > 0)
    if not pid_str:
        return {}
    result: Dict[int, Tuple[str, str]] = {}
    try:
        out = subprocess.check_output(
            ["ps", "-p", pid_str, "-o", "pid=,user=,args="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        for line in out.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 2)
            if len(parts) >= 2 and parts[0].isdigit():
                pid = int(parts[0])
                user = parts[1]
                cmd = parts[2] if len(parts) > 2 else ""
                result[pid] = (user, cmd[:240])
    except Exception:  # noqa: BLE001
        pass
    return result


def parse_nvidia_smi_xml(xml_text: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Parse `nvidia-smi -q -x` output into (driver_version, cuda_version, gpus)."""
    root = ET.fromstring(xml_text)
    driver_version = (root.findtext("driver_version") or "").strip()
    cuda_version = (root.findtext("cuda_version") or "").strip()

    gpus: List[Dict[str, Any]] = []
    all_pids: List[int] = []

    for idx, gpu_el in enumerate(root.findall("gpu")):
        pci_bus = (gpu_el.attrib.get("id") or "").strip()
        name = (gpu_el.findtext("product_name") or "NVIDIA GPU").strip()
        uuid = (gpu_el.findtext("uuid") or f"gpu-{idx}").strip()
        minor = gpu_el.findtext("minor_number")
        gpu_index = _parse_optional_int(minor)
        if gpu_index is None:
            gpu_index = idx

        util_el = gpu_el.find("utilization")
        util_gpu = int(round(_parse_number(util_el.findtext("gpu_util") if util_el is not None else None)))
        util_mem = int(round(_parse_number(util_el.findtext("memory_util") if util_el is not None else None)))

        fb_el = gpu_el.find("fb_memory_usage")
        mem_used = int(round(_parse_number(fb_el.findtext("used") if fb_el is not None else None)))
        mem_total = int(round(_parse_number(fb_el.findtext("total") if fb_el is not None else None)))

        temp_el = gpu_el.find("temperature")
        temp_c = int(round(_parse_number(temp_el.findtext("gpu_temp") if temp_el is not None else None)))

        fan_speed = _parse_optional_int(gpu_el.findtext("fan_speed"))
        pstate = (gpu_el.findtext("performance_state") or "").strip()

        power_el = gpu_el.find("gpu_power_readings")
        if power_el is None:
            power_el = gpu_el.find("power_readings")
        power_draw = 0.0
        power_limit = 0.0
        if power_el is not None:
            power_draw = _parse_number(
                power_el.findtext("power_draw") or power_el.findtext("instant_power_draw")
            )
            power_limit = _parse_number(
                power_el.findtext("current_power_limit")
                or power_el.findtext("power_limit")
                or power_el.findtext("enforced_power_limit")
                or power_el.findtext("default_power_limit")
            )

        clocks_el = gpu_el.find("clocks")
        clock_sm = int(round(_parse_number(clocks_el.findtext("sm_clock") if clocks_el is not None else None)))
        clock_mem = int(round(_parse_number(clocks_el.findtext("mem_clock") if clocks_el is not None else None)))

        processes: List[Dict[str, Any]] = []
        procs_el = gpu_el.find("processes")
        if procs_el is not None:
            for p_el in procs_el.findall("process_info"):
                pid = int(round(_parse_number(p_el.findtext("pid"))))
                if pid > 0:
                    all_pids.append(pid)
                pname_full = (p_el.findtext("process_name") or "unknown").strip()
                pname = os.path.basename(pname_full.split()[0]) if pname_full else "unknown"
                processes.append(
                    {
                        "pid": pid,
                        "user": "-",
                        "name": pname,
                        "command": pname_full[:240],
                        "memory_used_mb": int(round(_parse_number(p_el.findtext("used_memory")))),
                        "type": (p_el.findtext("type") or "C").strip(),
                    }
                )

        gpus.append(
            {
                "index": gpu_index,
                "uuid": uuid,
                "name": name,
                "vendor": "nvidia",
                "pci_bus": pci_bus,
                "utilization_gpu": max(0, min(100, util_gpu)),
                "utilization_memory": max(0, min(100, util_mem)),
                "memory_used_mb": max(0, mem_used),
                "memory_total_mb": max(0, mem_total),
                "temperature_c": temp_c,
                "fan_speed_pct": fan_speed,
                "power_draw_w": round(max(0.0, power_draw), 1),
                "power_limit_w": round(max(0.0, power_limit), 1),
                "pstate": pstate,
                "clock_sm_mhz": max(0, clock_sm),
                "clock_mem_mhz": max(0, clock_mem),
                "processes": processes,
            }
        )

    pid_info = _enrich_pids(all_pids)
    for g in gpus:
        for p in g["processes"]:
            if p["pid"] in pid_info:
                user, cmd = pid_info[p["pid"]]
                p["user"] = user
                if cmd:
                    p["command"] = cmd

    gpus.sort(key=lambda item: item["index"])
    return driver_version, cuda_version, gpus


def _collect_nvidia_gpus() -> Tuple[str, str, List[Dict[str, Any]], Optional[str]]:
    nvidia_smi = _find_nvidia_smi()
    if not nvidia_smi:
        return "", "", [], None
    try:
        xml_out = subprocess.check_output(
            [nvidia_smi, "-q", "-x"],
            text=True,
            stderr=subprocess.PIPE,
            timeout=8,
            **_subprocess_kwargs(),
        )
        driver, cuda, gpus = parse_nvidia_smi_xml(xml_out)
        return driver, cuda, gpus, None
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or exc.output or str(exc)).strip()
        return "", "", [], f"nvidia-smi failed: {err[:200]}"
    except Exception as exc:  # noqa: BLE001
        return "", "", [], f"nvidia-smi parse error: {exc}"


def _collect_rocm_gpus() -> Tuple[str, str, List[Dict[str, Any]], Optional[str]]:
    if not shutil.which("rocm-smi"):
        return "", "", [], None
    try:
        out = subprocess.check_output(
            ["rocm-smi", "--showuse", "--showmeminfo", "vram", "--showtemp", "--showpower", "--showproductname", "--json"],
            text=True,
            stderr=subprocess.PIPE,
            timeout=8,
        )
        data = json.loads(out)
        gpus: List[Dict[str, Any]] = []
        for idx, (card_key, info) in enumerate(sorted(data.items())):
            if not isinstance(info, dict) or not card_key.startswith("card"):
                continue
            name = str(info.get("Card series") or info.get("Card model") or "AMD ROCm GPU")
            util_gpu = int(round(_parse_number(str(info.get("GPU use (%)", 0)))))
            vram_total_b = _parse_number(str(info.get("VRAM Total Memory (B)", 0)))
            vram_used_b = _parse_number(str(info.get("VRAM Total Used Memory (B)", 0)))
            temp = 0
            for tk, tv in info.items():
                if "Temperature" in tk and "edge" in tk.lower():
                    temp = int(round(_parse_number(str(tv))))
                    break
            power_draw = 0.0
            for pk, pv in info.items():
                if "Average Graphics Package Power" in pk:
                    power_draw = _parse_number(str(pv))
                    break
            gpus.append(
                {
                    "index": idx,
                    "uuid": f"ROCM-{card_key}",
                    "name": name,
                    "vendor": "amd",
                    "pci_bus": "",
                    "utilization_gpu": max(0, min(100, util_gpu)),
                    "utilization_memory": 0,
                    "memory_used_mb": int(round(vram_used_b / (1024 * 1024))),
                    "memory_total_mb": int(round(vram_total_b / (1024 * 1024))),
                    "temperature_c": temp,
                    "fan_speed_pct": None,
                    "power_draw_w": round(power_draw, 1),
                    "power_limit_w": 0.0,
                    "pstate": "",
                    "clock_sm_mhz": 0,
                    "clock_mem_mhz": 0,
                    "processes": [],
                }
            )
        return "ROCm", "", gpus, None
    except Exception as exc:  # noqa: BLE001
        return "", "", [], f"rocm-smi error: {exc}"


def _collect_mock_gpus(node_id: str, count: int) -> Tuple[str, str, List[Dict[str, Any]]]:
    now = time.time()
    gpus: List[Dict[str, Any]] = []
    for i in range(count):
        wave = math.sin(now * 0.2 + i * 1.3)
        idle = i == count - 1 and count > 1
        util = random.randint(0, 3) if idle else int(max(10, min(99, 68 + 25 * wave + random.uniform(-4, 4))))
        mem_total = 24564
        mem_used = random.randint(120, 420) if idle else int(mem_total * (0.4 + 0.35 * (util / 100.0)))
        temp = 35 if idle else int(36 + util * 0.43)
        power = 28.0 if idle else round(65.0 + util * 3.4, 1)
        procs = (
            []
            if idle
            else [
                {
                    "pid": 21000 + i * 11,
                    "user": "researcher",
                    "name": "python3",
                    "command": f"python3 train.py --gpu {i}",
                    "memory_used_mb": max(128, mem_used - 200),
                    "type": "C",
                }
            ]
        )
        gpus.append(
            {
                "index": i,
                "uuid": f"GPU-MOCK-{node_id}-{i}",
                "name": "NVIDIA GeForce RTX 4090 (Mock)",
                "vendor": "nvidia",
                "pci_bus": f"00000000:{16 + i * 16:02x}:00.0",
                "utilization_gpu": util,
                "utilization_memory": int(util * 0.8),
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "temperature_c": temp,
                "fan_speed_pct": int(max(25, min(95, temp * 1.1))),
                "power_draw_w": power,
                "power_limit_w": 450.0,
                "pstate": "P8" if idle else "P0",
                "clock_sm_mhz": 210 if idle else 2520,
                "clock_mem_mhz": 405 if idle else 10501,
                "processes": procs,
            }
        )
    return "550.90.07", "12.4", gpus


def collect_snapshot(
    node_id: Optional[str] = None,
    tags: Optional[List[str]] = None,
    source: str = "agent",
    mock_gpus: int = 0,
) -> Dict[str, Any]:
    """Collect one complete telemetry payload for this machine."""
    hostname = socket.gethostname()
    resolved_id = (node_id or hostname).strip()
    host_metrics = _collect_host_metrics()
    error: Optional[str] = None

    if mock_gpus > 0:
        driver, cuda, gpus = _collect_mock_gpus(resolved_id, mock_gpus)
    else:
        driver, cuda, gpus, error = _collect_nvidia_gpus()
        if not gpus and not error:
            driver, cuda, gpus, error = _collect_rocm_gpus()
        if not gpus and not error:
            error = "未检测到 nvidia-smi 或 rocm-smi"

    return {
        "node_id": resolved_id,
        "hostname": hostname,
        "ip": _detect_local_ip(),
        "source": source,
        "tags": tags or [],
        "timestamp": time.time(),
        "os": _detect_os_name(),
        "driver_version": driver,
        "cuda_version": cuda,
        "host": host_metrics,
        "gpus": gpus,
        "error": error,
    }


def post_report(server_url: str, payload: Dict[str, Any], token: str = "", timeout: float = 5.0) -> None:
    endpoint = server_url.rstrip("/") + "/api/report"
    headers = {"Content-Type": "application/json", "User-Agent": "gpu-monitor-agent/1.0"}
    if token:
        headers["X-API-Token"] = token
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read(256)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-server GPU Monitor Agent (zero dependencies)")
    parser.add_argument("--server", required=True, help="Central monitor URL, e.g. http://10.0.0.10:8765")
    parser.add_argument("--node-id", default="", help="Custom node ID (defaults to hostname)")
    parser.add_argument("--token", default=os.environ.get("GPU_MONITOR_TOKEN", ""), help="API token if enabled")
    parser.add_argument("--interval", type=float, default=2.0, help="Report interval in seconds (default: 2.0)")
    parser.add_argument("--tags", default="", help="Comma-separated node tags, e.g. training,beijing")
    parser.add_argument("--mock", type=int, default=0, metavar="N", help="Simulate N GPUs for testing")
    parser.add_argument("--once", action="store_true", help="Collect and send once, then exit")
    args = parser.parse_args(argv)

    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    interval = max(0.5, args.interval)
    stop = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    print(
        f"[gpu-agent] Starting agent node_id={args.node_id or socket.gethostname()} "
        f"-> {args.server} (interval={interval}s)",
        flush=True,
    )
    consecutive_errors = 0

    while not stop:
        started = time.monotonic()
        try:
            payload = collect_snapshot(
                node_id=args.node_id or None,
                tags=tags,
                source="agent",
                mock_gpus=args.mock,
            )
            post_report(args.server, payload, token=args.token)
            if consecutive_errors > 0:
                print(f"[gpu-agent] Connection restored to {args.server}", flush=True)
            consecutive_errors = 0
        except urllib.error.HTTPError as exc:
            consecutive_errors += 1
            if consecutive_errors in (1, 5) or consecutive_errors % 20 == 0:
                print(f"[gpu-agent] HTTP error {exc.code}: {exc.reason}", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001
            consecutive_errors += 1
            if consecutive_errors in (1, 5) or consecutive_errors % 20 == 0:
                print(f"[gpu-agent] Failed to report: {exc}", file=sys.stderr, flush=True)

        if args.once:
            return 0 if consecutive_errors == 0 else 1

        elapsed = time.monotonic() - started
        sleep_for = max(0.1, interval - elapsed)
        end_at = time.monotonic() + sleep_for
        while not stop and time.monotonic() < end_at:
            time.sleep(min(0.2, end_at - time.monotonic()))

    print("[gpu-agent] Stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
