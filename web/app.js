/* GPU Pulse Frontend Application */

(function () {
  "use strict";

  const { LineChart, PALETTE, renderSparklineSVG } = window.GPUPulseCharts;

  const MAX_CLUSTER_HISTORY = 180;
  const MAX_SPARK_POINTS = 30;

  const state = {
    connected: false,
    demoEnabled: false,
    serverTime: 0,
    cluster: null,
    clusterHistory: [],
    nodes: [],
    alerts: [],
    alertHistory: [],
    alertConfig: {
      temp_warn_c: 80,
      temp_crit_c: 88,
      vram_warn_pct: 95,
      free_gpu_util_max: 10,
      free_gpu_vram_max_pct: 10,
      webhook_url: "",
      webhook_type: "generic",
      webhook_cooldown_sec: 300,
    },
    sparklines: new Map(), // `${node_id}:${gpu_idx}` -> number[]
    clusterChartMetric: "util_vram",
    drawerChartMetric: "util",
    filterStatus: "all",
    filterTag: "",
    searchQuery: "",
    sortBy: "name",
    viewMode: "cards",
    selectedNodeId: null,
    drawerHistory: null,
  };

  let eventSource = null;
  let clusterChart = null;
  let drawerChart = null;
  let toastTimer = null;

  // ---------- Helpers ----------

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatGiB(mb) {
    if (!mb || mb <= 0) return "0.0";
    return (mb / 1024).toFixed(1);
  }

  function formatUptime(sec) {
    if (!sec || sec <= 0) return "-";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function formatTimestamp(ts) {
    if (!ts) return "--:--:--";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function utilColorClass(util) {
    if (util >= 90) return "bar-crit";
    if (util >= 65) return "bar-high";
    if (util >= 20) return "bar-mid";
    return "bar-low";
  }

  function sparkColor(gpu) {
    if (gpu.temperature_c >= state.alertConfig.temp_warn_c) return "#FF3B30";
    if (gpu.is_free) return "#34C759";
    if (gpu.utilization_gpu >= 75) return "#5856D6";
    return "#007AFF";
  }

  function showToast(msg) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function copyText(text, okMsg = "已复制到剪贴板") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(okMsg);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      showToast(okMsg);
    }
  }

  // ---------- SSE Connection ----------

  function setConnStatus(mode, text) {
    const badge = document.getElementById("conn-badge");
    const label = document.getElementById("conn-text");
    badge.className = `conn-badge ${mode}`;
    label.textContent = text;
  }

  function connectSSE() {
    if (eventSource) {
      eventSource.close();
    }
    setConnStatus("connecting", "正在连接实时流...");
    eventSource = new EventSource("/api/stream");

    eventSource.addEventListener("init", (ev) => {
      const data = JSON.parse(ev.data);
      state.connected = true;
      setConnStatus("live", "实时推送 SSE");
      applySnapshot(data, true);
    });

    eventSource.addEventListener("update", (ev) => {
      const data = JSON.parse(ev.data);
      state.connected = true;
      setConnStatus("live", "实时推送 SSE");
      applySnapshot(data, false);
    });

    eventSource.onerror = () => {
      state.connected = false;
      setConnStatus("disconnected", "连接中断，自动重连中...");
    };
  }

  function applySnapshot(data, isInit) {
    state.serverTime = data.server_time || Date.now() / 1000;
    state.demoEnabled = Boolean(data.demo_enabled);
    state.cluster = data.cluster;
    state.nodes = data.nodes || [];
    state.alerts = data.alerts || [];
    if (data.alert_config) {
      state.alertConfig = { ...state.alertConfig, ...data.alert_config };
    }

    if (isInit && Array.isArray(data.cluster_history)) {
      state.clusterHistory = data.cluster_history.slice(-MAX_CLUSTER_HISTORY);
    } else if (data.cluster_point) {
      const last = state.clusterHistory[state.clusterHistory.length - 1];
      if (!last || data.cluster_point.t > last.t) {
        state.clusterHistory.push(data.cluster_point);
        if (state.clusterHistory.length > MAX_CLUSTER_HISTORY) {
          state.clusterHistory.shift();
        }
      }
    }

    if (isInit && Array.isArray(data.alert_history)) {
      state.alertHistory = data.alert_history;
    }

    // Update per-GPU sparkline cache
    for (const node of state.nodes) {
      for (const gpu of node.gpus || []) {
        const key = `${node.node_id}:${gpu.index}`;
        if (isInit && Array.isArray(gpu.sparkline) && gpu.sparkline.length) {
          state.sparklines.set(key, gpu.sparkline.slice(-MAX_SPARK_POINTS));
        } else {
          const arr = state.sparklines.get(key) || [];
          arr.push(gpu.utilization_gpu);
          if (arr.length > MAX_SPARK_POINTS) arr.shift();
          state.sparklines.set(key, arr);
        }
      }
    }

    // Append live point to open drawer if active
    if (state.selectedNodeId && state.drawerHistory) {
      const activeNode = state.nodes.find((n) => n.node_id === state.selectedNodeId);
      if (activeNode) {
        const ts = state.serverTime;
        for (const gpu of activeNode.gpus || []) {
          const k = String(gpu.index);
          const list = state.drawerHistory.gpu_history[k] || [];
          const prev = list[list.length - 1];
          if (!prev || ts > prev.t) {
            list.push({
              t: ts,
              util: gpu.utilization_gpu,
              mem_pct: gpu.memory_pct,
              mem_used_mb: gpu.memory_used_mb,
              temp: gpu.temperature_c,
              power: gpu.power_draw_w,
            });
            if (list.length > 300) list.shift();
            state.drawerHistory.gpu_history[k] = list;
          }
        }
      }
    }

    renderAll();
  }

  // ---------- Rendering ----------

  function renderAll() {
    renderHeader();
    renderAlerts();
    renderKPIs();
    renderClusterChart();
    renderHeatmap();
    renderTagFilters();
    renderMainView();
    if (state.selectedNodeId) {
      renderDrawer();
    }
  }

  function renderHeader() {
    document.getElementById("server-clock").textContent = formatTimestamp(state.serverTime);
    const demoDot = document.getElementById("demo-dot");
    const demoLabel = document.getElementById("demo-label");
    demoDot.classList.toggle("on", state.demoEnabled);
    demoLabel.textContent = state.demoEnabled ? "演示集群: 开" : "演示集群: 关";

    const alertBadge = document.getElementById("alert-badge");
    if (state.alerts.length > 0) {
      alertBadge.textContent = String(state.alerts.length);
      alertBadge.classList.remove("hidden");
    } else {
      alertBadge.classList.add("hidden");
    }
  }

  function renderAlerts() {
    const strip = document.getElementById("alert-strip");
    if (!state.alerts.length) {
      strip.classList.add("hidden");
      strip.innerHTML = "";
      return;
    }
    strip.classList.remove("hidden");
    strip.innerHTML = state.alerts
      .slice(0, 6)
      .map(
        (a) => `
        <div class="alert-chip ${esc(a.severity)}" data-open-node="${esc(a.node_id)}">
          <strong>${a.severity === "critical" ? "严重" : "告警"}</strong>
          <span>${esc(a.message)}</span>
        </div>`
      )
      .join("");
  }

  function renderKPIs() {
    const c = state.cluster;
    if (!c) return;

    document.getElementById("kpi-nodes").textContent = `${c.nodes_online} / ${c.nodes_total}`;
    document.getElementById("kpi-nodes-sub").textContent =
      c.nodes_offline > 0
        ? `${c.nodes_offline} 台离线`
        : c.nodes_total > 0
        ? "全部节点在线正常"
        : "等待节点接入";

    document.getElementById("kpi-gpus").textContent = `${c.gpus_free} / ${c.gpus_total}`;
    document.getElementById("kpi-gpus-sub").textContent =
      c.gpus_free > 0 ? `点击一键定位 ${c.gpus_free} 张空闲卡` : "当前无空闲显卡";

    document.getElementById("kpi-util").textContent = `${c.avg_gpu_util.toFixed(1)}%`;
    document.getElementById("kpi-util-bar").style.width = `${Math.min(100, c.avg_gpu_util)}%`;

    document.getElementById("kpi-vram").innerHTML = `${Math.round(c.vram_used_mb / 1024)} / ${Math.round(c.vram_total_mb / 1024)} <span class="kpi-unit">GiB (${c.vram_pct}%)</span>`;
    document.getElementById("kpi-vram-bar").style.width = `${Math.min(100, c.vram_pct)}%`;

    document.getElementById("kpi-power").textContent = `${Math.round(c.power_draw_w)} W`;
    const pwrPct = c.power_limit_w > 0 ? Math.round((c.power_draw_w / c.power_limit_w) * 100) : 0;
    document.getElementById("kpi-power-sub").textContent = `总上限 ${Math.round(c.power_limit_w)} W (${pwrPct}%)`;

    const tempEl = document.getElementById("kpi-temp");
    tempEl.textContent = `${c.max_temp_c}°C`;
    tempEl.className = "kpi-value tabular";
    if (c.max_temp_c >= state.alertConfig.temp_crit_c) tempEl.classList.add("accent-rose");
    else if (c.max_temp_c >= state.alertConfig.temp_warn_c) tempEl.classList.add("accent-amber");
    else tempEl.classList.add("accent-emerald");

    document.getElementById("kpi-procs-sub").textContent = `${c.active_processes} 个活跃 GPU 进程`;
  }

  function renderClusterChart() {
    if (!clusterChart) return;
    const hist = state.clusterHistory;
    const timestamps = hist.map((p) => p.t);

    if (state.clusterChartMetric === "util_vram") {
      clusterChart.setData({
        timestamps,
        yMin: 0,
        yMax: 100,
        unit: "%",
        series: [
          { label: "平均算力", color: "#007AFF", values: hist.map((p) => p.avg_util), fill: true },
          { label: "显存占比", color: "#5856D6", values: hist.map((p) => p.vram_pct), fill: false },
        ],
      });
    } else if (state.clusterChartMetric === "power") {
      clusterChart.setData({
        timestamps,
        yMin: 0,
        yMax: null,
        unit: "W",
        series: [
          { label: "集群总功耗", color: "#FF9500", values: hist.map((p) => p.power_w), fill: true, decimals: 0 },
        ],
      });
    } else {
      clusterChart.setData({
        timestamps,
        yMin: 20,
        yMax: 100,
        unit: "°C",
        thresholds: [
          {
            value: state.alertConfig.temp_warn_c,
            color: "#FF9500",
            label: `警告 ${state.alertConfig.temp_warn_c}°C`,
          },
          {
            value: state.alertConfig.temp_crit_c,
            color: "#FF3B30",
            label: `严重 ${state.alertConfig.temp_crit_c}°C`,
          },
        ],
        series: [
          { label: "最高温度", color: "#FF3B30", values: hist.map((p) => p.max_temp), fill: true, decimals: 0 },
        ],
      });
    }
  }

  function renderHeatmap() {
    const wrap = document.getElementById("gpu-heatmap");
    const tiles = [];
    for (const node of state.nodes) {
      for (const gpu of node.gpus || []) {
        let cls = "low";
        if (node.status === "offline") cls = "offline";
        else if (gpu.temperature_c >= state.alertConfig.temp_warn_c) cls = "hot";
        else if (gpu.is_free) cls = "free";
        else if (gpu.utilization_gpu >= 75) cls = "high";
        else if (gpu.utilization_gpu >= 35) cls = "mid";

        tiles.push(`
          <div class="heat-tile ${cls}" data-open-node="${esc(node.node_id)}"
               title="${esc(node.display_name)} GPU ${gpu.index} (${esc(gpu.name)})&#10;算力 ${gpu.utilization_gpu}% | 显存 ${gpu.memory_pct}% | ${gpu.temperature_c}°C | ${gpu.power_draw_w}W">
            <div class="heat-node">${esc(node.display_name)}</div>
            <div class="heat-main">
              <span class="heat-idx">G${gpu.index}</span>
              <span class="heat-val tabular">${gpu.utilization_gpu}%</span>
            </div>
            <div class="heat-sub tabular">
              <span>${gpu.memory_pct}%M</span>
              <span>${gpu.temperature_c}°C</span>
            </div>
          </div>
        `);
      }
    }
    wrap.innerHTML = tiles.length ? tiles.join("") : '<div class="empty-mini">暂无显卡数据</div>';
  }

  function renderTagFilters() {
    const container = document.getElementById("tag-filters");
    const tagSet = new Set();
    for (const n of state.nodes) {
      for (const t of n.tags || []) tagSet.add(t);
    }
    const tags = Array.from(tagSet);
    if (!tags.length) {
      container.innerHTML = "";
      return;
    }
    container.innerHTML = tags
      .map(
        (t) => `<button class="pill ${state.filterTag === t ? "active" : ""}" data-tag="${esc(t)}"># ${esc(t)}</button>`
      )
      .join("");
  }

  function getFilteredNodes() {
    const q = state.searchQuery.trim().toLowerCase();
    let list = state.nodes.filter((node) => {
      if (state.filterTag && !(node.tags || []).includes(state.filterTag)) return false;

      if (state.filterStatus === "free" && node.summary.free_gpu_count === 0) return false;
      if (state.filterStatus === "busy" && node.summary.avg_gpu_util < 70) return false;
      if (
        state.filterStatus === "issue" &&
        node.status === "online" &&
        !node.error &&
        node.summary.max_temp_c < state.alertConfig.temp_warn_c
      ) {
        return false;
      }

      if (!q) return true;
      const haystack = [
        node.display_name,
        node.hostname,
        node.node_id,
        node.ip,
        node.os,
        ...(node.tags || []),
        ...(node.gpus || []).flatMap((g) => [
          g.name,
          ...(g.processes || []).flatMap((p) => [p.user, p.name, p.command, String(p.pid)]),
        ]),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });

    const sort = state.sortBy;
    list.sort((a, b) => {
      if (sort === "util_desc") return b.summary.avg_gpu_util - a.summary.avg_gpu_util;
      if (sort === "vram_desc") return b.summary.vram_pct - a.summary.vram_pct;
      if (sort === "temp_desc") return b.summary.max_temp_c - a.summary.max_temp_c;
      if (sort === "free_desc") return b.summary.free_gpu_count - a.summary.free_gpu_count;
      return a.display_name.localeCompare(b.display_name, "zh-CN");
    });

    return list;
  }

  function renderMainView() {
    const cardsEl = document.getElementById("nodes-container");
    const tableEl = document.getElementById("table-container");
    const procsEl = document.getElementById("processes-container");

    cardsEl.classList.toggle("hidden", state.viewMode !== "cards");
    tableEl.classList.toggle("hidden", state.viewMode !== "table");
    procsEl.classList.toggle("hidden", state.viewMode !== "processes");

    const filtered = getFilteredNodes();

    if (state.viewMode === "cards") {
      renderNodeCards(cardsEl, filtered);
    } else if (state.viewMode === "table") {
      renderSummaryTable(tableEl, filtered);
    } else {
      renderProcessesTable(procsEl, filtered);
    }
  }

  function renderEmptyState() {
    if (state.nodes.length === 0) {
      return `
        <div class="empty-state">
          <h3>还没有接入任何 GPU 服务器</h3>
          <p>你可以点击“添加服务器”通过单文件 Agent 或 SSH 免安装方式快速接入自己的服务器，或者先开启内置演示集群体验实时监控面板。</p>
          <div class="empty-actions">
            <button class="btn btn-primary" id="empty-add-server">+ 添加服务器</button>
            <button class="btn btn-secondary" id="empty-start-demo">开启演示集群预览</button>
          </div>
        </div>`;
    }
    return `
      <div class="empty-state">
        <h3>没有符合当前筛选条件的节点</h3>
        <p>尝试清空搜索关键词或切换筛选标签。</p>
      </div>`;
  }

  function renderNodeCards(container, nodes) {
    if (!nodes.length) {
      container.innerHTML = renderEmptyState();
      return;
    }

    container.innerHTML = nodes
      .map((node) => {
        const freeIndices = (node.gpus || []).filter((g) => g.is_free).map((g) => g.index);
        const visibleGpus =
          state.filterStatus === "free"
            ? (node.gpus || []).filter((g) => g.is_free)
            : node.gpus || [];

        const gpuHtml = visibleGpus
          .map((gpu) => {
            const spark = state.sparklines.get(`${node.node_id}:${gpu.index}`) || [];
            const isHot = gpu.temperature_c >= state.alertConfig.temp_warn_c;
            const isCritTemp = gpu.temperature_c >= state.alertConfig.temp_crit_c;
            const statePill = isHot
              ? '<span class="gpu-state-pill hot">高温</span>'
              : gpu.is_free
              ? '<span class="gpu-state-pill free">空闲</span>'
              : gpu.pstate
              ? `<span class="tag-chip mono">${esc(gpu.pstate)}</span>`
              : "";

            const procsHtml = (gpu.processes || []).length
              ? `<div class="gpu-procs">${gpu.processes
                  .slice(0, 3)
                  .map(
                    (p) => `
                  <div class="proc-mini" title="PID ${p.pid} | ${esc(p.command)}">
                    <div class="proc-mini-left">
                      <span class="proc-user">${esc(p.user)}</span>
                      <span class="proc-cmd">${esc(p.command || p.name)}</span>
                    </div>
                    <span class="proc-mem tabular">${p.memory_used_mb}M</span>
                  </div>`
                  )
                  .join("")}</div>`
              : "";

            return `
              <div class="gpu-card ${gpu.is_free ? "is-free" : ""} ${isHot ? "is-hot" : ""}">
                <div class="gpu-top">
                  <div class="gpu-ident">
                    <div class="gpu-title">
                      <span class="gpu-idx-badge">GPU ${gpu.index}</span>
                      ${statePill}
                    </div>
                    <div class="gpu-model" title="${esc(gpu.name)}">${esc(gpu.name)}</div>
                  </div>
                  ${renderSparklineSVG(spark, sparkColor(gpu))}
                </div>

                <div class="metric-row">
                  <div class="metric-head">
                    <span class="label">算力利用率</span>
                    <span class="tabular"><strong>${gpu.utilization_gpu}%</strong></span>
                  </div>
                  <div class="bar-track">
                    <div class="bar-fill ${utilColorClass(gpu.utilization_gpu)}" style="width:${gpu.utilization_gpu}%"></div>
                  </div>
                </div>

                <div class="metric-row">
                  <div class="metric-head">
                    <span class="label">显存</span>
                    <span class="tabular">${formatGiB(gpu.memory_used_mb)} / ${formatGiB(gpu.memory_total_mb)} GiB (${gpu.memory_pct}%)</span>
                  </div>
                  <div class="bar-track">
                    <div class="bar-fill bar-vram" style="width:${Math.min(100, gpu.memory_pct)}%"></div>
                  </div>
                </div>

                <div class="gpu-stats-strip tabular">
                  <span class="stat-chip ${isCritTemp ? "crit" : isHot ? "warn" : ""}">温度 ${gpu.temperature_c}°C</span>
                  <span class="stat-chip">功耗 ${Math.round(gpu.power_draw_w)}/${Math.round(gpu.power_limit_w)}W</span>
                  <span class="stat-chip">${gpu.fan_speed_pct !== null && gpu.fan_speed_pct !== undefined ? `风扇 ${gpu.fan_speed_pct}%` : `SM ${gpu.clock_sm_mhz}MHz`}</span>
                </div>
                ${procsHtml}
              </div>`;
          })
          .join("");

        const sourceMap = { agent: "Agent", ssh: "SSH", demo: "Demo", local: "Local" };
        const tagsHtml = (node.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("");

        return `
          <article class="node-card ${esc(node.status)}">
            <div class="node-header">
              <div>
                <div class="node-title-row">
                  <span class="status-dot ${esc(node.status)}" title="状态: ${esc(node.status)}"></span>
                  <span class="node-name">${esc(node.display_name)}</span>
                  <span class="source-pill ${esc(node.source)}">${sourceMap[node.source] || esc(node.source)}</span>
                  ${tagsHtml}
                </div>
                <div class="node-meta tabular">
                  <span class="mono">${esc(node.ip || "-")}</span>
                  ${node.driver_version ? `<span>Driver ${esc(node.driver_version)}</span>` : ""}
                  ${node.cuda_version ? `<span>CUDA ${esc(node.cuda_version)}</span>` : ""}
                  ${node.os ? `<span>${esc(node.os)}</span>` : ""}
                  <span>心跳 ${node.seconds_since_seen.toFixed(1)}s 前</span>
                </div>
              </div>

              <div class="node-actions">
                <div class="node-host-stats tabular">
                  <span>CPU <strong>${node.host.cpu_percent}%</strong> (${node.host.cpu_cores}C)</span>
                  <span>RAM <strong>${node.host.memory_used_gb}/${node.host.memory_total_gb}G</strong></span>
                  <span>Load ${node.host.load_1m}</span>
                  <span>Up ${formatUptime(node.host.uptime_seconds)}</span>
                </div>
                ${
                  freeIndices.length
                    ? `<button class="btn btn-mini" data-copy-cuda="${freeIndices.join(",")}" title="复制该节点所有空闲卡环境变量">CUDA_VISIBLE_DEVICES=${freeIndices.join(",")}</button>`
                    : ""
                }
                <button class="btn btn-mini btn-secondary" data-open-node="${esc(node.node_id)}">曲线 &amp; 详情</button>
                ${
                  node.status === "offline"
                    ? `<button class="btn btn-mini btn-danger" data-remove-node="${esc(node.node_id)}">移除</button>`
                    : ""
                }
              </div>
            </div>

            ${node.error ? `<div class="node-error-box">采集提示：${esc(node.error)}</div>` : ""}
            <div class="gpu-grid">${gpuHtml || '<div class="empty-mini">该节点暂无显卡数据</div>'}</div>
          </article>`;
      })
      .join("");
  }

  function renderSummaryTable(container, nodes) {
    if (!nodes.length) {
      container.innerHTML = renderEmptyState();
      return;
    }
    const rows = [];
    for (const node of nodes) {
      for (const gpu of node.gpus || []) {
        if (state.filterStatus === "free" && !gpu.is_free) continue;
        rows.push(`
          <tr>
            <td>
              <span class="status-dot ${esc(node.status)}" style="display:inline-block;margin-right:6px;"></span>
              <a href="#" data-open-node="${esc(node.node_id)}" style="color:inherit;text-decoration:none;font-weight:600;">${esc(node.display_name)}</a>
            </td>
            <td class="mono">GPU ${gpu.index}</td>
            <td>${esc(gpu.name)}</td>
            <td class="tabular"><strong>${gpu.utilization_gpu}%</strong></td>
            <td class="tabular">${formatGiB(gpu.memory_used_mb)} / ${formatGiB(gpu.memory_total_mb)} GiB (${gpu.memory_pct}%)</td>
            <td class="tabular ${gpu.temperature_c >= state.alertConfig.temp_warn_c ? "accent-rose" : ""}">${gpu.temperature_c}°C</td>
            <td class="tabular">${Math.round(gpu.power_draw_w)} / ${Math.round(gpu.power_limit_w)} W</td>
            <td>${gpu.is_free ? '<span class="gpu-state-pill free">空闲</span>' : `${(gpu.processes || []).length} 进程`}</td>
          </tr>
        `);
      }
    }
    container.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>服务器</th><th>卡号</th><th>显卡型号</th><th>算力</th><th>显存</th><th>温度</th><th>功耗</th><th>状态</th>
          </tr>
        </thead>
        <tbody>${rows.join("") || '<tr><td colspan="8" class="empty-mini">无匹配显卡</td></tr>'}</tbody>
      </table>`;
  }

  function renderProcessesTable(container, nodes) {
    const procs = [];
    for (const node of nodes) {
      for (const gpu of node.gpus || []) {
        for (const p of gpu.processes || []) {
          procs.push({ node, gpu, proc: p });
        }
      }
    }
    procs.sort((a, b) => b.proc.memory_used_mb - a.proc.memory_used_mb);

    container.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>服务器</th><th>GPU</th><th>用户</th><th>PID</th><th>显存占用</th><th>进程命令</th>
          </tr>
        </thead>
        <tbody>
          ${
            procs.length
              ? procs
                  .map(
                    ({ node, gpu, proc }) => `
              <tr>
                <td><a href="#" data-open-node="${esc(node.node_id)}" style="color:inherit;font-weight:600;text-decoration:none;">${esc(node.display_name)}</a></td>
                <td class="mono">GPU ${gpu.index} (${esc(gpu.name.replace(/^NVIDIA\s+/i, ""))})</td>
                <td class="mono" style="color:var(--cyan);">${esc(proc.user)}</td>
                <td class="mono tabular">${proc.pid}</td>
                <td class="mono tabular"><strong>${proc.memory_used_mb} MiB</strong></td>
                <td class="cmd-cell" title="${esc(proc.command)}">${esc(proc.command || proc.name)}</td>
              </tr>`
                  )
                  .join("")
              : '<tr><td colspan="6" class="empty-mini">当前没有活跃的 GPU 计算进程</td></tr>'
          }
        </tbody>
      </table>`;
  }

  // ---------- Node Detail Drawer ----------

  async function openNodeDrawer(nodeId) {
    state.selectedNodeId = nodeId;
    document.getElementById("drawer-backdrop").classList.remove("hidden");
    document.getElementById("node-drawer").classList.remove("hidden");

    const node = state.nodes.find((n) => n.node_id === nodeId);
    if (node) {
      document.getElementById("drawer-alias-input").value = node.alias || "";
    }
    renderDrawer();

    try {
      const hist = await apiFetch(`/api/nodes/${encodeURIComponent(nodeId)}/history`);
      if (state.selectedNodeId === nodeId) {
        state.drawerHistory = hist;
        renderDrawerChart();
      }
    } catch (err) {
      showToast(`加载历史数据失败: ${err.message}`);
    }
  }

  function closeNodeDrawer() {
    state.selectedNodeId = null;
    state.drawerHistory = null;
    document.getElementById("drawer-backdrop").classList.add("hidden");
    document.getElementById("node-drawer").classList.add("hidden");
  }

  function renderDrawer() {
    const node = state.nodes.find((n) => n.node_id === state.selectedNodeId);
    if (!node) return;

    document.getElementById("drawer-title").textContent = node.display_name;
    document.getElementById("drawer-status").textContent = node.status;
    document.getElementById("drawer-meta").textContent = [
      `ID: ${node.node_id}`,
      `IP: ${node.ip || "-"}`,
      node.os,
      node.driver_version ? `Driver ${node.driver_version}` : "",
      node.cuda_version ? `CUDA ${node.cuda_version}` : "",
    ]
      .filter(Boolean)
      .join(" · ");

    renderDrawerChart();

    document.getElementById("drawer-gpus").innerHTML = (node.gpus || [])
      .map(
        (g) => `
      <div class="drawer-gpu-row tabular">
        <div>
          <strong>GPU ${g.index} · ${esc(g.name)}</strong>
          <div class="mono" style="font-size:11px;color:var(--text-dim);">${esc(g.pci_bus || g.uuid)}</div>
        </div>
        <div>
          <div>算力 <strong>${g.utilization_gpu}%</strong> (显存带宽 ${g.utilization_memory}%)</div>
          <div>显存 ${formatGiB(g.memory_used_mb)} / ${formatGiB(g.memory_total_mb)} GiB</div>
        </div>
        <div>
          <div>温度 <strong>${g.temperature_c}°C</strong> · 功耗 ${g.power_draw_w}/${g.power_limit_w}W</div>
          <div>SM ${g.clock_sm_mhz} MHz · MEM ${g.clock_mem_mhz} MHz · ${esc(g.pstate || "-")}</div>
        </div>
      </div>`
      )
      .join("");

    const allProcs = [];
    for (const g of node.gpus || []) {
      for (const p of g.processes || []) allProcs.push({ gpuIdx: g.index, ...p });
    }
    document.getElementById("drawer-procs").innerHTML = allProcs.length
      ? `<table class="data-table">
          <thead><tr><th>GPU</th><th>用户</th><th>PID</th><th>显存</th><th>命令</th></tr></thead>
          <tbody>
            ${allProcs
              .map(
                (p) => `<tr>
                <td class="mono">G${p.gpuIdx}</td>
                <td class="mono">${esc(p.user)}</td>
                <td class="mono">${p.pid}</td>
                <td class="mono">${p.memory_used_mb} MiB</td>
                <td class="cmd-cell" title="${esc(p.command)}">${esc(p.command || p.name)}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>`
      : '<div class="empty-mini">该节点当前无运行中的 GPU 进程</div>';
  }

  function renderDrawerChart() {
    if (!drawerChart || !state.drawerHistory) return;
    const gpuHist = state.drawerHistory.gpu_history || {};
    const keys = Object.keys(gpuHist).sort((a, b) => Number(a) - Number(b));
    if (!keys.length) return;

    const firstList = gpuHist[keys[0]] || [];
    const timestamps = firstList.map((p) => p.t);
    const metric = state.drawerChartMetric;
    const unitMap = { util: "%", mem_pct: "%", temp: "°C", power: "W" };
    const yMaxMap = { util: 100, mem_pct: 100, temp: 100, power: null };

    const series = keys.map((k, idx) => ({
      label: `GPU ${k}`,
      color: PALETTE[idx % PALETTE.length],
      values: (gpuHist[k] || []).map((p) => p[metric]),
      decimals: metric === "power" ? 0 : 1,
    }));

    drawerChart.setData({
      timestamps,
      yMin: metric === "temp" ? 20 : 0,
      yMax: yMaxMap[metric],
      unit: unitMap[metric],
      series,
    });

    document.getElementById("drawer-chart-legend").innerHTML = series
      .map(
        (s) =>
          `<span class="chart-legend-item"><i class="chart-tooltip-dot" style="background:${s.color}"></i>${s.label}</span>`
      )
      .join("");
  }

  // ---------- Modals (Agent, SSH, Alerts) ----------

  function updateAgentSnippets() {
    const serverUrl = (document.getElementById("agent-server-url").value || window.location.origin).replace(/\/$/, "");
    const tags = document.getElementById("agent-tags").value.trim();
    const token = document.getElementById("agent-token").value.trim();

    const extraFlags = [
      tags ? ` --tags "${tags}"` : "",
      token ? ` --token "${token}"` : "",
    ].join("");

    const quickCmd = `curl -sSL ${serverUrl}/agent/gpu_agent.py -o gpu_agent.py\npython3 gpu_agent.py --server ${serverUrl} --interval 2${extraFlags}`;
    document.getElementById("agent-cmd-quick").textContent = quickCmd;

    const systemdCmd = `sudo curl -sSL ${serverUrl}/agent/gpu_agent.py -o /usr/local/bin/gpu_agent.py
sudo chmod +x /usr/local/bin/gpu_agent.py
sudo tee /etc/systemd/system/gpu-monitor-agent.service >/dev/null <<'EOF'
[Unit]
Description=GPU Pulse Monitoring Agent
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/gpu_agent.py --server ${serverUrl} --interval 2${extraFlags}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload && sudo systemctl enable --now gpu-monitor-agent`;
    document.getElementById("agent-cmd-systemd").textContent = systemdCmd;
  }

  async function loadSshNodesList() {
    const listEl = document.getElementById("ssh-nodes-list");
    try {
      const data = await apiFetch("/api/ssh-nodes");
      const nodes = data.ssh_nodes || [];
      if (!nodes.length) {
        listEl.innerHTML = '<div class="empty-mini">暂未配置 SSH 免部署节点</div>';
        return;
      }
      listEl.innerHTML = nodes
        .map(
          (n) => `
        <div class="ssh-node-item">
          <div>
            <strong>${esc(n.name || n.id)}</strong>
            <span class="mono" style="color:var(--text-muted);margin-left:8px;">${esc(n.user)}@${esc(n.host)}:${n.port}</span>
            <span class="tag-chip" style="margin-left:6px;">${n.interval_sec}s</span>
            ${(n.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("")}
          </div>
          <button class="btn btn-mini btn-danger" data-delete-ssh="${esc(n.id)}">删除</button>
        </div>`
        )
        .join("");
    } catch (err) {
      listEl.innerHTML = `<div class="empty-mini">加载失败: ${esc(err.message)}</div>`;
    }
  }

  async function openAlertsModal() {
    const form = document.getElementById("alerts-form");
    const cfg = state.alertConfig;
    form.temp_warn_c.value = cfg.temp_warn_c;
    form.temp_crit_c.value = cfg.temp_crit_c;
    form.vram_warn_pct.value = cfg.vram_warn_pct;
    form.free_gpu_util_max.value = cfg.free_gpu_util_max;
    form.free_gpu_vram_max_pct.value = cfg.free_gpu_vram_max_pct;
    form.webhook_cooldown_sec.value = cfg.webhook_cooldown_sec;
    form.webhook_type.value = cfg.webhook_type || "generic";
    form.webhook_url.value = cfg.webhook_url || "";

    document.getElementById("modal-alerts").classList.remove("hidden");

    const histEl = document.getElementById("alert-history-list");
    try {
      const data = await apiFetch("/api/alerts/history");
      const items = data.alerts || [];
      histEl.innerHTML = items.length
        ? items
            .slice(0, 30)
            .map(
              (a) => `
          <div class="alert-hist-item">
            <span><strong>[${a.severity.toUpperCase()}]</strong> ${esc(a.message)}</span>
            <span class="mono" style="color:var(--text-dim);">${formatTimestamp(a.timestamp)}</span>
          </div>`
            )
            .join("")
        : '<div class="empty-mini">暂无历史告警记录</div>';
    } catch {
      histEl.innerHTML = '<div class="empty-mini">无法加载告警历史</div>';
    }
  }

  // ---------- Event Wiring ----------

  function applyThemePref(pref) {
    const sysDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    const effective = pref === "auto" ? (sysDark ? "dark" : "light") : pref;
    document.documentElement.setAttribute("data-theme", effective);
    const btn = document.getElementById("btn-theme");
    if (pref === "auto") {
      btn.textContent = "跟随系统";
      btn.title = `当前外观：跟随 macOS 系统（${effective === "dark" ? "深色" : "浅色"}），点击切换`;
    } else if (pref === "light") {
      btn.textContent = "浅色";
      btn.title = "当前外观：浅色，点击切换为深色";
    } else {
      btn.textContent = "深色";
      btn.title = "当前外观：深色，点击切换为跟随系统";
    }
  }

  function initTheme() {
    const saved = localStorage.getItem("gpu_pulse_theme_pref") || "auto";
    applyThemePref(saved);
    if (window.matchMedia) {
      window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
        if ((localStorage.getItem("gpu_pulse_theme_pref") || "auto") === "auto") {
          applyThemePref("auto");
          renderClusterChart();
          renderDrawerChart();
        }
      });
    }
  }

  function bindEvents() {
    // Theme cycle: auto -> light -> dark -> auto
    document.getElementById("btn-theme").addEventListener("click", () => {
      const curr = localStorage.getItem("gpu_pulse_theme_pref") || "auto";
      const next = curr === "auto" ? "light" : curr === "light" ? "dark" : "auto";
      localStorage.setItem("gpu_pulse_theme_pref", next);
      applyThemePref(next);
      renderClusterChart();
      renderDrawerChart();
    });

    // Demo toggle
    const toggleDemo = async (forceEnable = null) => {
      const next = forceEnable === null ? !state.demoEnabled : forceEnable;
      try {
        await apiFetch("/api/demo", { method: "POST", body: JSON.stringify({ enabled: next }) });
        showToast(next ? "已开启多服务器演示集群" : "已关闭演示集群");
      } catch (err) {
        showToast(`操作失败: ${err.message}`);
      }
    };
    document.getElementById("btn-demo-toggle").addEventListener("click", () => toggleDemo());

    // Open Add Server modal
    const openServerModal = () => {
      document.getElementById("agent-server-url").value = window.location.origin;
      updateAgentSnippets();
      loadSshNodesList();
      document.getElementById("modal-server").classList.remove("hidden");
    };
    document.getElementById("btn-add-server").addEventListener("click", openServerModal);

    // Alerts modal
    document.getElementById("btn-alerts").addEventListener("click", openAlertsModal);

    // Close modals
    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.getElementById(btn.dataset.close).classList.add("hidden");
      });
    });
    document.querySelectorAll(".modal").forEach((modal) => {
      modal.addEventListener("click", (ev) => {
        if (ev.target === modal) modal.classList.add("hidden");
      });
    });

    // Server modal tabs
    document.getElementById("server-modal-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".tab-btn");
      if (!btn) return;
      document.querySelectorAll("#server-modal-tabs .tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      const tab = btn.dataset.tab;
      document.getElementById("tab-agent").classList.toggle("hidden", tab !== "agent");
      document.getElementById("tab-ssh").classList.toggle("hidden", tab !== "ssh");
    });

    // Live update agent install command
    ["agent-server-url", "agent-tags", "agent-token"].forEach((id) => {
      document.getElementById(id).addEventListener("input", updateAgentSnippets);
    });

    // SSH Test & Submit
    document.getElementById("btn-test-ssh").addEventListener("click", async () => {
      const form = document.getElementById("ssh-form");
      const resBox = document.getElementById("ssh-test-result");
      const payload = {
        id: form.id.value.trim(),
        host: form.host.value.trim(),
        port: Number(form.port.value) || 22,
        user: form.user.value.trim() || "root",
        identity_file: form.identity_file.value.trim(),
        proxy_jump: form.proxy_jump.value.trim(),
      };
      if (!payload.host) {
        showToast("请先填写服务器 IP 或域名");
        return;
      }
      resBox.className = "test-result";
      resBox.textContent = "正在通过 SSH 测试连接与 nvidia-smi 探测...";
      resBox.classList.remove("hidden");
      try {
        const res = await apiFetch("/api/ssh-nodes/test", { method: "POST", body: JSON.stringify(payload) });
        if (res.ok) {
          resBox.className = "test-result ok";
          resBox.textContent = `连接成功！主机 ${res.hostname} (${res.os || "Linux"})，驱动 ${res.driver_version || "-"}，检测到 ${res.gpu_count} 张显卡：${(res.gpus || []).join(", ") || "无"}`;
        } else {
          resBox.className = "test-result err";
          resBox.textContent = `探测失败：${res.error || "未知错误"}`;
        }
      } catch (err) {
        resBox.className = "test-result err";
        resBox.textContent = `请求失败：${err.message}`;
      }
    });

    document.getElementById("ssh-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const form = ev.target;
      const tags = form.tags.value
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean);
      const payload = {
        id: form.id.value.trim(),
        name: form.id.value.trim(),
        host: form.host.value.trim(),
        port: Number(form.port.value) || 22,
        user: form.user.value.trim() || "root",
        identity_file: form.identity_file.value.trim(),
        proxy_jump: form.proxy_jump.value.trim(),
        interval_sec: Number(form.interval_sec.value) || 3,
        tags,
        enabled: true,
      };
      try {
        await apiFetch("/api/ssh-nodes", { method: "POST", body: JSON.stringify(payload) });
        showToast(`已保存并启动 SSH 采集：${payload.id}`);
        form.reset();
        form.port.value = "22";
        form.user.value = "root";
        form.interval_sec.value = "3";
        loadSshNodesList();
      } catch (err) {
        showToast(`保存失败: ${err.message}`);
      }
    });

    // Save alert settings
    document.getElementById("alerts-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const form = ev.target;
      const payload = {
        temp_warn_c: Number(form.temp_warn_c.value),
        temp_crit_c: Number(form.temp_crit_c.value),
        vram_warn_pct: Number(form.vram_warn_pct.value),
        free_gpu_util_max: Number(form.free_gpu_util_max.value),
        free_gpu_vram_max_pct: Number(form.free_gpu_vram_max_pct.value),
        webhook_cooldown_sec: Number(form.webhook_cooldown_sec.value),
        webhook_type: form.webhook_type.value,
        webhook_url: form.webhook_url.value.trim(),
      };
      try {
        const data = await apiFetch("/api/alerts/config", { method: "PUT", body: JSON.stringify(payload) });
        state.alertConfig = data.alerts;
        showToast("告警配置已保存");
        document.getElementById("modal-alerts").classList.add("hidden");
        renderAll();
      } catch (err) {
        showToast(`保存失败: ${err.message}`);
      }
    });

    // KPI Free GPU quick filter
    document.getElementById("kpi-free-card").addEventListener("click", () => {
      state.filterStatus = state.filterStatus === "free" ? "all" : "free";
      document.querySelectorAll("#status-filters .pill").forEach((p) => {
        p.classList.toggle("active", p.dataset.filter === state.filterStatus);
      });
      renderMainView();
    });

    // Chart metric switchers
    document.getElementById("cluster-chart-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".seg-btn");
      if (!btn) return;
      document.querySelectorAll("#cluster-chart-tabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.clusterChartMetric = btn.dataset.metric;
      renderClusterChart();
    });

    document.getElementById("drawer-chart-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".seg-btn");
      if (!btn) return;
      document.querySelectorAll("#drawer-chart-tabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.drawerChartMetric = btn.dataset.metric;
      renderDrawerChart();
    });

    // Filters, search, sort, view mode
    document.getElementById("search-input").addEventListener("input", (ev) => {
      state.searchQuery = ev.target.value;
      renderMainView();
    });

    document.getElementById("status-filters").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".pill");
      if (!btn) return;
      state.filterStatus = btn.dataset.filter;
      document.querySelectorAll("#status-filters .pill").forEach((p) => p.classList.toggle("active", p === btn));
      renderMainView();
    });

    document.getElementById("tag-filters").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".pill");
      if (!btn) return;
      const tag = btn.dataset.tag;
      state.filterTag = state.filterTag === tag ? "" : tag;
      renderTagFilters();
      renderMainView();
    });

    document.getElementById("sort-select").addEventListener("change", (ev) => {
      state.sortBy = ev.target.value;
      renderMainView();
    });

    document.getElementById("view-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".seg-btn");
      if (!btn) return;
      state.viewMode = btn.dataset.view;
      document.querySelectorAll("#view-tabs .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderMainView();
    });

    // Drawer close & save alias
    document.getElementById("btn-close-drawer").addEventListener("click", closeNodeDrawer);
    document.getElementById("drawer-backdrop").addEventListener("click", closeNodeDrawer);
    document.getElementById("btn-save-alias").addEventListener("click", async () => {
      if (!state.selectedNodeId) return;
      const alias = document.getElementById("drawer-alias-input").value.trim();
      try {
        await apiFetch(`/api/nodes/${encodeURIComponent(state.selectedNodeId)}/alias`, {
          method: "PUT",
          body: JSON.stringify({ alias }),
        });
        showToast("节点备注名已更新");
      } catch (err) {
        showToast(`保存失败: ${err.message}`);
      }
    });

    // Global delegated clicks (copy buttons, open drawer, remove node, delete ssh, empty state actions)
    document.addEventListener("click", async (ev) => {
      const copyTarget = ev.target.closest("[data-copy-target]");
      if (copyTarget) {
        const el = document.getElementById(copyTarget.dataset.copyTarget);
        if (el) copyText(el.textContent);
        return;
      }

      const copyCuda = ev.target.closest("[data-copy-cuda]");
      if (copyCuda) {
        const val = `CUDA_VISIBLE_DEVICES=${copyCuda.dataset.copyCuda}`;
        copyText(val, `已复制 ${val}`);
        return;
      }

      const openNode = ev.target.closest("[data-open-node]");
      if (openNode) {
        ev.preventDefault();
        openNodeDrawer(openNode.dataset.openNode);
        return;
      }

      const removeNode = ev.target.closest("[data-remove-node]");
      if (removeNode) {
        const nid = removeNode.dataset.removeNode;
        try {
          await apiFetch(`/api/nodes/${encodeURIComponent(nid)}`, { method: "DELETE" });
          showToast(`已移除节点 ${nid}`);
        } catch (err) {
          showToast(`移除失败: ${err.message}`);
        }
        return;
      }

      const delSsh = ev.target.closest("[data-delete-ssh]");
      if (delSsh) {
        const nid = delSsh.dataset.deleteSsh;
        try {
          await apiFetch(`/api/ssh-nodes/${encodeURIComponent(nid)}`, { method: "DELETE" });
          showToast(`已删除 SSH 节点 ${nid}`);
          loadSshNodesList();
        } catch (err) {
          showToast(`删除失败: ${err.message}`);
        }
        return;
      }

      if (ev.target.closest("#empty-add-server")) {
        openServerModal();
        return;
      }
      if (ev.target.closest("#empty-start-demo")) {
        toggleDemo(true);
      }
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        closeNodeDrawer();
        document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
      }
    });
  }

  // ---------- Bootstrap ----------

  function init() {
    initTheme();
    clusterChart = new LineChart(
      document.getElementById("cluster-chart"),
      document.getElementById("cluster-chart-tooltip")
    );
    drawerChart = new LineChart(
      document.getElementById("drawer-chart"),
      document.getElementById("drawer-chart-tooltip")
    );
    bindEvents();
    connectSSE();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
