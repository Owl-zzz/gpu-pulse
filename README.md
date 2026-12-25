# GPU Pulse · 多服务器显卡实时监控系统

一个**零第三方依赖**、支持 **Windows / macOS / Linux** 的多服务器 GPU 实时监控系统，内置 macOS 原生风格网页控制台（自动跟随系统浅色/深色外观），同时提供 **Windows 系统托盘版（`GPU Pulse.exe`）** 和 **macOS 顶部菜单栏版（`GPU Pulse.app`）**，方便随时一键开关。

## 核心特性

- **极低资源占用、零依赖**：后端与节点 Agent 均仅使用 Python 3.9+ 标准库（实测中心端仅占 ~20 MB 内存），前端零外部 CDN，断网/纯内网机房也能秒级启动。
- **实时流式推送（SSE）**：后端基于 Server-Sent Events（`/api/stream`）实时推送集群数据，断线自动重连。
- **双模式接入多台服务器（可混用）**：
  - **方式一：SSH 免部署拉取（推荐个人/实验室）** — 目标 GPU 服务器**无需安装任何文件**，只要本机能 SSH 免密登录即可在网页端一键测试并并行轮询（macOS/Linux 自动启用 SSH 长连接复用，Windows 自动适配内置 OpenSSH 并隐藏黑框）。
  - **方式二：单文件 Agent 主动上报** — `agent/gpu_agent.py` 支持 NVIDIA（`nvidia-smi`）和 AMD（`rocm-smi`），穿透 NAT/防火墙，网页端自带 `systemd` 开机自启脚本生成器。
- **桌面常驻一键开关**：
  - **Windows**：原生系统托盘程序 `GPU Pulse.exe`（右键开关服务、打开网页、演示模式、开机自启；GitHub Releases 提供免 Python 绿色便携包）。
  - **macOS**：原生顶部菜单栏程序 `GPU Pulse.app`（状态栏实时显示空闲卡数与平均算力，点击下拉一键控制）。
- **实用运维功能**：
  - 集群总览 KPI、实时趋势折线图（算力 / 显存 / 功耗 / 温度）、全集群显卡热力矩阵。
  - **一键找空闲卡**并复制对应节点的 `CUDA_VISIBLE_DEVICES=...`。
  - 节点卡片 / 总览表格 / 全集群 GPU 进程三视图切换。
  - 温度 / 显存 / 节点离线告警与 Webhook 推送（飞书 / 钉钉 / 企业微信 / Slack / 通用 JSON）。

---

## 下载与快速使用

### Windows 用户（Windows 10 / 11）

#### 方式 1：直接下载绿色免安装版（无需安装 Python）
1. 前往本仓库 **Releases** 页面下载 `GPU-Pulse-Windows-x64.zip` 并解压。
2. 双击 **`GPU Pulse.exe`** 启动：右下角系统托盘会出现 GPU 图标，自动拉起监控服务。
3. **双击托盘图标**（或右键 → 打开监控网页）打开 `http://127.0.0.1:8765`，右键可随时启动/停止、设置开机自启。

#### 方式 2：从源码一键编译 `GPU Pulse.exe`
前提：安装 Python 3.9+（Windows 10/11 已自带 `.NET Framework 4.x` 编译器，无需装 Visual Studio）：
```bat
git clone <你的仓库地址>
cd gpu-monitor
windows\build_windows.bat
```
编译完成后双击根目录生成的 **`GPU Pulse.exe`** 即可（也可直接运行 `windows\GPU-Pulse.bat` 或 `python gpu-pulse open`）。

> 若需要自行打包绿色免 Python 便携包（`dist\GPU-Pulse-Windows-x64.zip`）：
> ```powershell
> pip install pyinstaller
> .\windows\build_portable.ps1
> ```

---

### macOS 用户

#### 方式 1：直接下载打包版
前往 **Releases** 下载 `GPU-Pulse-macOS-*.zip`，解压后把 **`GPU Pulse.app`** 拖入 `应用程序`（`~/Applications`）双击运行即可。

#### 方式 2：从源码构建 `GPU Pulse.app`
```bash
./macos/build_app.sh
open -a "$HOME/Applications/GPU Pulse.app"
```

---

### Linux / 服务器命令行部署

```bash
# 1. 启动监控中心（含模拟演示数据可加 --demo）
cp config.example.json config.json
python3 -m server.main --config config.json --host 0.0.0.0 --port 8765 --token "your-secret-token"

# 或使用跨平台控制脚本后台启停
./gpu-pulse start
./gpu-pulse status
./gpu-pulse stop
```

#### 在远端 GPU 服务器部署轻量 Agent（可选）
```bash
curl -sSL http://<监控中心IP>:8765/agent/gpu_agent.py -o gpu_agent.py
python3 gpu_agent.py --server http://<监控中心IP>:8765 --token "your-secret-token" --interval 2 --tags "训练集群"
```

---

## 目录结构

```
gpu-monitor/
├── server/                 # Python 零依赖中心服务（HTTP / SSE / 存储 / 告警 / SSH 采集）
├── agent/                  # 单文件零依赖节点采集 Agent（gpu_agent.py）
├── web/                    # macOS 风格网页端控制台（自动跟随系统浅色/深色）
├── windows/                # Windows 原生托盘程序源码（C#）、图标与一键打包脚本
├── macos/                  # macOS 原生菜单栏程序源码（Swift）、图标与打包脚本
├── .github/workflows/      # GitHub Actions 跨平台自动测试与 Win/macOS 自动打包发布
├── tests/                  # 单元测试与 HTTP/SSE 集成测试
├── gpu-pulse               # 跨平台命令行启停工具
└── config.example.json     # 配置文件模板
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
