"""Unit and integration tests for GPU Pulse multi-server monitor."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from unittest import mock

from agent.gpu_agent import collect_snapshot, main as agent_main, parse_nvidia_smi_xml
from server.config import ConfigManager
from server.main import create_server
from server.ssh_collector import _build_ssh_command, parse_remote_probe_output
from server.store import TelemetryStore


SAMPLE_NVIDIA_XML = """<?xml version="1.0" ?>
<nvidia_smi_log>
  <driver_version>550.90.07</driver_version>
  <cuda_version>12.4</cuda_version>
  <gpu id="00000000:18:00.0">
    <product_name>NVIDIA H100 80GB HBM3</product_name>
    <uuid>GPU-1111-2222</uuid>
    <minor_number>0</minor_number>
    <fan_speed>N/A</fan_speed>
    <performance_state>P0</performance_state>
    <fb_memory_usage>
      <total>81559 MiB</total>
      <used>62000 MiB</used>
      <free>19559 MiB</free>
    </fb_memory_usage>
    <utilization>
      <gpu_util>91 %</gpu_util>
      <memory_util>74 %</memory_util>
    </utilization>
    <temperature>
      <gpu_temp>76 C</gpu_temp>
    </temperature>
    <gpu_power_readings>
      <power_draw>588.42 W</power_draw>
      <current_power_limit>700.00 W</current_power_limit>
    </gpu_power_readings>
    <clocks>
      <sm_clock>1830 MHz</sm_clock>
      <mem_clock>2619 MHz</mem_clock>
    </clocks>
    <processes>
      <process_info>
        <pid>999999</pid>
        <type>C</type>
        <process_name>/usr/bin/python3</process_name>
        <used_memory>61500 MiB</used_memory>
      </process_info>
    </processes>
  </gpu>
  <gpu id="00000000:2a:00.0">
    <product_name>NVIDIA H100 80GB HBM3</product_name>
    <uuid>GPU-3333-4444</uuid>
    <minor_number>1</minor_number>
    <fan_speed>42 %</fan_speed>
    <performance_state>P8</performance_state>
    <fb_memory_usage>
      <total>81559 MiB</total>
      <used>256 MiB</used>
      <free>81303 MiB</free>
    </fb_memory_usage>
    <utilization>
      <gpu_util>0 %</gpu_util>
      <memory_util>0 %</memory_util>
    </utilization>
    <temperature>
      <gpu_temp>34 C</gpu_temp>
    </temperature>
    <power_readings>
      <power_draw>64.5 W</power_draw>
      <power_limit>700.0 W</power_limit>
    </power_readings>
    <clocks>
      <sm_clock>210 MHz</sm_clock>
      <mem_clock>405 MHz</mem_clock>
    </clocks>
    <processes></processes>
  </gpu>
</nvidia_smi_log>
"""

SAMPLE_SSH_OUTPUT = """===META===
gpu-srv-09
Ubuntu 22.04.4 LTS
64
8.40 7.20 6.10 2/810 19221
123456.78 987654.32
MemTotal: 528384000
MemAvailable: 314572800
===CPU===
1000 100 200 8700 100 0 0
===NVIDIA_HDR===
535.161.07
12.2
===GPUS===
0, GPU-AAA, NVIDIA A100-SXM4-80GB, 00000000:07:00.0, 82, 65, 51200, 81920, 72, N/A, 320.5, 400.0, P0, 1410, 1593
1, GPU-BBB, NVIDIA A100-SXM4-80GB, 00000000:0F:00.0, 1, 0, 128, 81920, 33, N/A, 48.2, 400.0, P8, 210, 405
===PROCS===
GPU-AAA, 4210, /opt/conda/bin/python, 50900
===PS===
4210 alice python3 train_vit.py --epochs 100
"""


class ParserTests(unittest.TestCase):
    def test_parse_nvidia_smi_xml(self) -> None:
        driver, cuda, gpus = parse_nvidia_smi_xml(SAMPLE_NVIDIA_XML)
        self.assertEqual(driver, "550.90.07")
        self.assertEqual(cuda, "12.4")
        self.assertEqual(len(gpus), 2)

        g0, g1 = gpus
        self.assertEqual(g0["index"], 0)
        self.assertEqual(g0["utilization_gpu"], 91)
        self.assertEqual(g0["memory_used_mb"], 62000)
        self.assertEqual(g0["temperature_c"], 76)
        self.assertIsNone(g0["fan_speed_pct"])
        self.assertAlmostEqual(g0["power_draw_w"], 588.4, places=1)
        self.assertEqual(len(g0["processes"]), 1)
        self.assertEqual(g0["processes"][0]["pid"], 999999)

        # Legacy <power_readings> tag and integer fan speed
        self.assertEqual(g1["fan_speed_pct"], 42)
        self.assertAlmostEqual(g1["power_draw_w"], 64.5, places=1)
        self.assertAlmostEqual(g1["power_limit_w"], 700.0, places=1)

    def test_parse_ssh_probe_output(self) -> None:
        cfg = {"id": "ssh-a100", "name": "A100机", "host": "10.0.1.9", "tags": ["A100"]}
        payload, cpu_tuple = parse_remote_probe_output(cfg, SAMPLE_SSH_OUTPUT, prev_cpu=(8000, 9000))
        self.assertEqual(payload["node_id"], "ssh-a100")
        self.assertEqual(payload["hostname"], "gpu-srv-09")
        self.assertEqual(payload["driver_version"], "535.161.07")
        self.assertEqual(payload["cuda_version"], "12.2")
        self.assertEqual(payload["host"]["cpu_cores"], 64)
        self.assertIsNotNone(cpu_tuple)
        # Delta: total +1100, idle +800 -> busy ~27.3%
        self.assertAlmostEqual(payload["host"]["cpu_percent"], 27.3, places=1)
        self.assertEqual(len(payload["gpus"]), 2)
        self.assertEqual(payload["gpus"][0]["processes"][0]["user"], "alice")
        self.assertIn("train_vit.py", payload["gpus"][0]["processes"][0]["command"])

    def test_agent_mock_snapshot(self) -> None:
        snap = collect_snapshot(node_id="mock-01", tags=["test"], mock_gpus=3)
        self.assertEqual(snap["node_id"], "mock-01")
        self.assertEqual(len(snap["gpus"]), 3)
        self.assertIsNone(snap["error"])

    def test_ssh_command_windows_vs_unix(self) -> None:
        cfg = {"id": "srv1", "host": "10.0.0.5", "user": "alice", "port": 2222}
        with mock.patch("server.ssh_collector.sys.platform", "win32"):
            win_cmd = _build_ssh_command(cfg)
            self.assertNotIn("ControlMaster=auto", win_cmd)
            self.assertIn("ClearAllForwardings=yes", win_cmd)
        with mock.patch("server.ssh_collector.sys.platform", "darwin"):
            mac_cmd = _build_ssh_command(cfg)
            self.assertIn("ControlMaster=auto", mac_cmd)
            self.assertIn("ClearAllForwardings=yes", mac_cmd)


class StoreAndAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigManager(str(Path(self.tmp.name) / "config.json"))
        self.store = TelemetryStore(self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ingest_free_gpu_and_alerts(self) -> None:
        self.store.ingest(
            {
                "node_id": "node-a",
                "hostname": "node-a",
                "ip": "10.0.0.1",
                "source": "agent",
                "gpus": [
                    {
                        "index": 0,
                        "name": "RTX 4090",
                        "utilization_gpu": 98,
                        "memory_used_mb": 24000,
                        "memory_total_mb": 24564,
                        "temperature_c": 90,
                        "power_draw_w": 430.0,
                        "power_limit_w": 450.0,
                    },
                    {
                        "index": 1,
                        "name": "RTX 4090",
                        "utilization_gpu": 2,
                        "memory_used_mb": 200,
                        "memory_total_mb": 24564,
                        "temperature_c": 35,
                        "power_draw_w": 25.0,
                        "power_limit_w": 450.0,
                    },
                ],
            }
        )

        snap = self.store.get_snapshot()
        self.assertEqual(snap["cluster"]["nodes_online"], 1)
        self.assertEqual(snap["cluster"]["gpus_total"], 2)
        self.assertEqual(snap["cluster"]["gpus_free"], 1)
        self.assertEqual(snap["cluster"]["max_temp_c"], 90)

        categories = {a["category"] for a in snap["alerts"]}
        self.assertIn("temperature", categories)
        self.assertIn("vram", categories)
        temp_alert = next(a for a in snap["alerts"] if a["category"] == "temperature")
        self.assertEqual(temp_alert["severity"], "critical")

    def test_offline_detection(self) -> None:
        old_ts = time.time() - 30.0
        self.store.ingest(
            {
                "node_id": "node-stale",
                "hostname": "node-stale",
                "gpus": [{"index": 0, "name": "L40S", "utilization_gpu": 10, "memory_used_mb": 100, "memory_total_mb": 46068, "temperature_c": 40}],
            },
            sample_time=old_ts,
        )
        snap = self.store.get_snapshot()
        self.assertEqual(snap["cluster"]["nodes_offline"], 1)
        self.assertEqual(snap["nodes"][0]["status"], "offline")
        self.assertTrue(any(a["category"] == "offline" for a in snap["alerts"]))


class HTTPIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = str(Path(self.tmp.name) / "config.json")
        self.server = create_server(
            config_path=self.cfg_path,
            host="127.0.0.1",
            port=0,
            token="secret-123",
            demo=True,
            interval=0.6,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.app.shutdown_event.set()
        self.server.app.demo_sim.stop(clear_nodes=False)
        self.server.app.ssh_manager.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(self.base_url + path, data=data, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8"), resp.headers

    def test_static_and_agent_download(self) -> None:
        status, html, _ = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("GPU Pulse", html)

        status, agent_code, _ = self._req("/agent/gpu_agent.py")
        self.assertEqual(status, 200)
        self.assertIn("def collect_snapshot", agent_code)

    def test_health_and_demo_snapshot(self) -> None:
        status, raw, _ = self._req("/api/health")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertTrue(data["demo_enabled"])
        self.assertEqual(data["nodes_total"], 4)
        self.assertEqual(data["gpus_total"], 18)

        status, raw_snap, _ = self._req("/api/snapshot")
        self.assertEqual(status, 200)
        snap = json.loads(raw_snap)
        self.assertGreaterEqual(len(snap["cluster_history"]), 10)

    def test_agent_report_auth_and_alias_and_history(self) -> None:
        payload = collect_snapshot(node_id="real-srv-01", tags=["prod"], mock_gpus=2)

        # Reject missing token
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/report", method="POST", body=payload)
        self.assertEqual(ctx.exception.code, 401)

        # Accept valid token
        status, raw, _ = self._req(
            "/api/report",
            method="POST",
            body=payload,
            headers={"X-API-Token": "secret-123"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

        # Set alias
        status, _, _ = self._req("/api/nodes/real-srv-01/alias", method="PUT", body={"alias": "核心训练机"})
        self.assertEqual(status, 200)

        # Check snapshot reflects alias & history exists
        _, raw_snap, _ = self._req("/api/snapshot")
        snap = json.loads(raw_snap)
        node = next(n for n in snap["nodes"] if n["node_id"] == "real-srv-01")
        self.assertEqual(node["display_name"], "核心训练机")

        status, raw_hist, _ = self._req("/api/nodes/real-srv-01/history")
        self.assertEqual(status, 200)
        hist = json.loads(raw_hist)
        self.assertIn("0", hist["gpu_history"])
        self.assertIn("1", hist["gpu_history"])

    def test_sse_stream_init_and_update(self) -> None:
        req = urllib.request.Request(self.base_url + "/api/stream", method="GET")
        events = []
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            current_event = None
            for raw_line in resp:
                line = raw_line.decode("utf-8").strip()
                if line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    payload = json.loads(line.split(":", 1)[1].strip())
                    events.append((current_event, payload))
                    if len(events) >= 2:
                        break

        self.assertEqual(events[0][0], "init")
        self.assertIn("cluster_history", events[0][1])
        self.assertEqual(events[1][0], "update")
        self.assertIn("cluster_point", events[1][1])

    def test_demo_toggle_and_alert_config(self) -> None:
        status, raw, _ = self._req("/api/demo", method="POST", body={"enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["demo_enabled"])

        status, raw_alerts, _ = self._req(
            "/api/alerts/config",
            method="PUT",
            body={"temp_warn_c": 75, "free_gpu_util_max": 5},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw_alerts)["alerts"]["temp_warn_c"], 75)

    def test_agent_cli_once_and_ssh_crud(self) -> None:
        rc = agent_main(
            [
                "--server",
                self.base_url,
                "--token",
                "secret-123",
                "--node-id",
                "cli-agent-01",
                "--tags",
                "dev,gpu",
                "--mock",
                "2",
                "--once",
            ]
        )
        self.assertEqual(rc, 0)

        _, raw_snap, _ = self._req("/api/snapshot")
        snap = json.loads(raw_snap)
        node = next(n for n in snap["nodes"] if n["node_id"] == "cli-agent-01")
        self.assertEqual(len(node["gpus"]), 2)
        self.assertEqual(node["tags"], ["dev", "gpu"])

        # SSH node CRUD (disabled so no real ssh call happens)
        status, raw_save, _ = self._req(
            "/api/ssh-nodes",
            method="POST",
            body={
                "id": "ssh-test-1",
                "host": "10.9.9.9",
                "user": "ubuntu",
                "port": 2222,
                "tags": ["ssh-tag"],
                "enabled": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw_save)["ok"])

        status, raw_list, _ = self._req("/api/ssh-nodes")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw_list)["ssh_nodes"]), 1)

        status, raw_del, _ = self._req("/api/ssh-nodes/ssh-test-1", method="DELETE")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw_del)["removed"])


if __name__ == "__main__":
    unittest.main()
