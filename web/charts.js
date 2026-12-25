/* Zero-dependency HiDPI Canvas time-series chart & inline SVG sparkline utilities. */

(function (global) {
  "use strict";

  // Apple HIG System Palette
  const PALETTE = [
    "#007AFF",
    "#5856D6",
    "#34C759",
    "#FF9500",
    "#FF3B30",
    "#00C7BE",
    "#AF52DE",
    "#FF2D55",
  ];

  function formatTimeLabel(ts) {
    const d = new Date(ts * 1000);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    const ss = String(d.getSeconds()).padStart(2, "0");
    return `${hh}:${mm}:${ss}`;
  }

  class LineChart {
    constructor(canvas, tooltipEl) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.tooltipEl = tooltipEl;
      this.config = null;
      this.hoverIndex = null;
      this._pad = { top: 14, right: 16, bottom: 26, left: 46 };
      this._bindEvents();
    }

    _bindEvents() {
      this.canvas.addEventListener("mousemove", (ev) => {
        if (!this.config || !this.config.timestamps.length) return;
        const rect = this.canvas.getBoundingClientRect();
        const x = ev.clientX - rect.left;
        const plotW = Math.max(1, rect.width - this._pad.left - this._pad.right);
        const rel = Math.max(0, Math.min(1, (x - this._pad.left) / plotW));
        const count = this.config.timestamps.length;
        const idx = count === 1 ? 0 : Math.round(rel * (count - 1));
        this.hoverIndex = idx;
        this._draw();
        this._renderTooltip(ev.clientX - rect.left, ev.clientY - rect.top, rect.width, idx);
      });

      this.canvas.addEventListener("mouseleave", () => {
        this.hoverIndex = null;
        if (this.tooltipEl) this.tooltipEl.classList.add("hidden");
        this._draw();
      });

      if (typeof ResizeObserver !== "undefined") {
        this._ro = new ResizeObserver(() => this._draw());
        this._ro.observe(this.canvas.parentElement || this.canvas);
      } else {
        window.addEventListener("resize", () => this._draw());
      }
    }

    setData(config) {
      this.config = config;
      this._draw();
    }

    _themeColors() {
      const dark = document.documentElement.getAttribute("data-theme") === "dark";
      return {
        grid: dark ? "rgba(255, 255, 255, 0.08)" : "rgba(0, 0, 0, 0.065)",
        axis: dark ? "#a1a1a6" : "#86868b",
        crosshair: dark ? "rgba(255, 255, 255, 0.28)" : "rgba(0, 0, 0, 0.22)",
        dotStroke: dark ? "#1c1c1e" : "#ffffff",
      };
    }

    _draw() {
      if (!this.canvas || !this.ctx) return;
      const rect = this.canvas.getBoundingClientRect();
      if (rect.width < 10 || rect.height < 10) return;

      const dpr = window.devicePixelRatio || 1;
      const w = Math.round(rect.width * dpr);
      const h = Math.round(rect.height * dpr);
      if (this.canvas.width !== w || this.canvas.height !== h) {
        this.canvas.width = w;
        this.canvas.height = h;
      }

      const ctx = this.ctx;
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, rect.width, rect.height);

      const colors = this._themeColors();
      const pad = this._pad;
      const plotW = rect.width - pad.left - pad.right;
      const plotH = rect.height - pad.top - pad.bottom;

      if (!this.config || !this.config.timestamps.length || !this.config.series.length) {
        ctx.fillStyle = colors.axis;
        ctx.font = "12px -apple-system, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("等待实时采样数据...", rect.width / 2, rect.height / 2);
        ctx.restore();
        return;
      }

      const { timestamps, series, yMin = 0, yMax = null, unit = "", thresholds = [] } = this.config;

      let computedMax = yMax;
      if (computedMax === null || computedMax === undefined) {
        let maxVal = 10;
        for (const s of series) {
          for (const v of s.values) {
            if (typeof v === "number" && v > maxVal) maxVal = v;
          }
        }
        for (const th of thresholds) {
          if (th.value > maxVal) maxVal = th.value;
        }
        computedMax = Math.ceil((maxVal * 1.15) / 10) * 10;
      }
      const range = Math.max(1, computedMax - yMin);

      const xFor = (i) => {
        if (timestamps.length <= 1) return pad.left + plotW;
        return pad.left + (i / (timestamps.length - 1)) * plotW;
      };
      const yFor = (val) => {
        const clamped = Math.max(yMin, Math.min(computedMax, val));
        return pad.top + plotH - ((clamped - yMin) / range) * plotH;
      };

      // Horizontal grid & Y labels
      const steps = 4;
      ctx.font = "11px ui-monospace, SFMono-Regular, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      for (let i = 0; i <= steps; i++) {
        const frac = i / steps;
        const val = yMin + range * (1 - frac);
        const y = pad.top + plotH * frac;
        ctx.strokeStyle = colors.grid;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();

        ctx.fillStyle = colors.axis;
        const label = val >= 1000 ? `${(val / 1000).toFixed(1)}k` : `${Math.round(val)}`;
        ctx.fillText(`${label}${unit}`, pad.left - 7, y);
      }

      // X time labels
      ctx.textBaseline = "top";
      const labelCount = Math.min(5, timestamps.length);
      for (let i = 0; i < labelCount; i++) {
        const idx = labelCount === 1
          ? 0
          : Math.round((i / (labelCount - 1)) * (timestamps.length - 1));
        const x = xFor(idx);
        if (labelCount === 1) ctx.textAlign = "right";
        else if (i === 0) ctx.textAlign = "left";
        else if (i === labelCount - 1) ctx.textAlign = "right";
        else ctx.textAlign = "center";
        ctx.fillStyle = colors.axis;
        ctx.fillText(formatTimeLabel(timestamps[idx]), x, pad.top + plotH + 7);
      }

      // Optional threshold lines
      for (const th of thresholds) {
        if (th.value < yMin || th.value > computedMax) continue;
        const y = yFor(th.value);
        ctx.save();
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = th.color || "#f43f5e";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();
        if (th.label) {
          ctx.fillStyle = th.color || "#f43f5e";
          ctx.textAlign = "right";
          ctx.textBaseline = "bottom";
          ctx.fillText(th.label, pad.left + plotW - 4, y - 3);
        }
        ctx.restore();
      }

      // Series lines & optional fill
      series.forEach((s, sIdx) => {
        const color = s.color || PALETTE[sIdx % PALETTE.length];
        const pts = [];
        for (let i = 0; i < s.values.length; i++) {
          const v = s.values[i];
          if (typeof v === "number" && !Number.isNaN(v)) {
            pts.push({ x: xFor(i), y: yFor(v), idx: i });
          }
        }
        if (pts.length === 0) return;

        if (s.fill && pts.length > 1) {
          const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
          grad.addColorStop(0, `${color}38`);
          grad.addColorStop(1, `${color}02`);
          ctx.beginPath();
          ctx.moveTo(pts[0].x, pad.top + plotH);
          pts.forEach((p) => ctx.lineTo(p.x, p.y));
          ctx.lineTo(pts[pts.length - 1].x, pad.top + plotH);
          ctx.closePath();
          ctx.fillStyle = grad;
          ctx.fill();
        }

        ctx.beginPath();
        pts.forEach((p, idx) => {
          if (idx === 0) ctx.moveTo(p.x, p.y);
          else ctx.lineTo(p.x, p.y);
        });
        ctx.strokeStyle = color;
        ctx.lineWidth = s.lineWidth || 2;
        ctx.lineJoin = "round";
        ctx.lineCap = "round";
        ctx.stroke();
      });

      // Hover crosshair & dots
      if (this.hoverIndex !== null && this.hoverIndex < timestamps.length) {
        const hx = xFor(this.hoverIndex);
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = colors.crosshair;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(hx, pad.top);
        ctx.lineTo(hx, pad.top + plotH);
        ctx.stroke();
        ctx.restore();

        series.forEach((s, sIdx) => {
          const v = s.values[this.hoverIndex];
          if (typeof v !== "number" || Number.isNaN(v)) return;
          const color = s.color || PALETTE[sIdx % PALETTE.length];
          const hy = yFor(v);
          ctx.beginPath();
          ctx.arc(hx, hy, 4, 0, Math.PI * 2);
          ctx.fillStyle = color;
          ctx.fill();
          ctx.lineWidth = 1.5;
          ctx.strokeStyle = colors.dotStroke;
          ctx.stroke();
        });
      }

      ctx.restore();
    }

    _renderTooltip(mouseX, mouseY, canvasW, idx) {
      if (!this.tooltipEl || !this.config) return;
      const { timestamps, series, unit = "" } = this.config;
      if (idx < 0 || idx >= timestamps.length) return;

      let html = `<div class="chart-tooltip-time">${formatTimeLabel(timestamps[idx])}</div>`;
      series.forEach((s, sIdx) => {
        const val = s.values[idx];
        const color = s.color || PALETTE[sIdx % PALETTE.length];
        const valStr = typeof val === "number" ? `${val.toFixed(s.decimals ?? 1)}${s.unit ?? unit}` : "-";
        html += `<div class="chart-tooltip-row">
          <span><i class="chart-tooltip-dot" style="background:${color}"></i>${s.label}</span>
          <strong class="tabular">${valStr}</strong>
        </div>`;
      });

      this.tooltipEl.innerHTML = html;
      this.tooltipEl.classList.remove("hidden");

      const tipW = this.tooltipEl.offsetWidth || 150;
      const left = mouseX + tipW + 18 > canvasW ? Math.max(8, mouseX - tipW - 14) : mouseX + 14;
      const top = Math.max(8, Math.min(mouseY - 12, 110));
      this.tooltipEl.style.left = `${left}px`;
      this.tooltipEl.style.top = `${top}px`;
    }
  }

  function renderSparklineSVG(values, color) {
    const w = 72;
    const h = 24;
    if (!values || values.length < 2) {
      return `<svg class="gpu-spark" viewBox="0 0 ${w} ${h}"><line x1="0" y1="${h - 2}" x2="${w}" y2="${h - 2}" stroke="${color}" stroke-opacity="0.35" stroke-width="1.5"/></svg>`;
    }
    const pts = values.map((v, i) => {
      const x = ((i / (values.length - 1)) * (w - 2) + 1).toFixed(1);
      const clamped = Math.max(0, Math.min(100, Number(v) || 0));
      const y = (h - 2 - (clamped / 100) * (h - 4)).toFixed(1);
      return `${x},${y}`;
    });
    const areaPts = `1,${h - 1} ${pts.join(" ")} ${w - 1},${h - 1}`;
    return `<svg class="gpu-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
      <polygon points="${areaPts}" fill="${color}" fill-opacity="0.16"></polygon>
      <polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"></polyline>
    </svg>`;
  }

  global.GPUPulseCharts = {
    LineChart,
    PALETTE,
    renderSparklineSVG,
    formatTimeLabel,
  };
})(window);
