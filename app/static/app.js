"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const colors = ["#2584d1", "#e08b36", "#8e66d5", "#24a399"];
  const channelNames = ["制冷", "制热", "干燥", "加湿"];
  const app = { state: null, busy: 0, fetching: false, emergencyBusy: false, enableConfirmation: false, online: false, historyKey: "", eventsKey: "", parametersKey: "", stopKey: "", toastTimer: null, lastReceived: null };
  const setpoints = [1, 2, 3, 4].map((id) => $("sp" + id));

  function number(value) { return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? Number(value) : null; }
  function display(value, digits = 1) { const n = number(value); return n === null ? "—" : n.toFixed(Math.max(0, Math.min(3, digits))); }
  function date(value) { if (!value) return null; const d = new Date(value); return Number.isNaN(d.getTime()) ? null : d; }
  function time(value, includeDate = false) { const d = date(value); return d ? new Intl.DateTimeFormat("zh-CN", includeDate ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false } : { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(d) : "—"; }
  function duration(seconds) { const t = Math.max(0, Math.floor(number(seconds) || 0)); return [Math.floor(t / 3600), Math.floor(t / 60) % 60, t % 60].map((n) => String(n).padStart(2, "0")).join(":"); }
  function error(message) { $("error-text").textContent = message; $("error-banner").hidden = false; }
  function toast(message) { clearTimeout(app.toastTimer); $("toast").textContent = message; $("toast").hidden = false; app.toastTimer = setTimeout(() => { $("toast").hidden = true; }, 5000); }
  function element(tag, className, text) { const el = document.createElement(tag); if (className) el.className = className; if (text !== undefined) el.textContent = text; return el; }

  async function request(path, body, timeout = 30000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetch(path, { method: body === undefined ? "GET" : "POST", headers: body === undefined ? {} : { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal, cache: "no-store" });
      let data;
      try { data = await response.json(); } catch { throw new Error("控制台服务返回了无法解析的响应。"); }
      if (!response.ok) throw new Error(data.error || data.message || `请求失败（${response.status}）`);
      return data;
    } catch (e) {
      if (e.name === "AbortError") throw new Error("请求超时。设备状态尚未确认，请检查连接；需要停机时请使用实体停机装置。");
      if (e instanceof TypeError) throw new Error("无法连接本地控制台服务。设备可能继续按原设定运行，请检查服务状态。");
      throw e;
    } finally { clearTimeout(timer); }
  }

  function syncBindings() {
    const tempBound = $("bind-temperature").checked;
    const humidityBound = $("bind-humidity").checked;
    if (tempBound) setpoints[1].value = setpoints[0].value;
    if (humidityBound) setpoints[3].value = setpoints[2].value;
    $("temp-linked").hidden = !tempBound;
    $("humidity-linked").hidden = !humidityBound;
    updateControls();
  }

  function updateControls() {
    const state = app.state || {};
    const safe = state.safety || {};
    const busy = app.busy > 0;
    const connected = app.online && Boolean(state.connected);
    const recording = Boolean(state.recording);
    const latched = Boolean(safe.emergency_latched);
    const disabledOutput = (state.channels || []).some((c) => c.output_disabled === true);
    $("start-button").disabled = !connected || busy || recording || latched || disabledOutput || (state.mode === "serial" && !safe.stop_supported);
    $("start-button").textContent = recording ? "● 正在控制并记录" : disabledOutput ? "输出已禁用 · 请先恢复自动输出" : "▶ Start · 开始控制并记录";
    $("stop-control").disabled = !connected || busy || !safe.stop_supported;
    $("stop-recording").disabled = !app.online || !recording || busy;
    $("export-png").disabled = !(state.samples || []).length;
    $("disconnect").disabled = !connected || recording || busy;
    $("connect").disabled = busy || connected || !app.online;
    $("mode").disabled = connected || busy || recording;
    for (const id of ["port", "baudrate", "address", "refresh-ports"]) $(id).disabled = connected || busy || recording;
    $("connect").textContent = $("mode").value === "serial" ? "连接并读取设备" : "连接模拟设备";
    const locked = recording || busy;
    $("bind-temperature").disabled = locked;
    $("bind-humidity").disabled = locked;
    setpoints.forEach((input, i) => { input.disabled = locked || (i === 1 && $("bind-temperature").checked) || (i === 3 && $("bind-humidity").checked); });
    $("emergency-stop").disabled = app.emergencyBusy;
    $("emergency-stop").textContent = app.emergencyBusy ? "正在逐路停机…" : "■ 紧急四路软件停机";
    $("reset-emergency").hidden = !latched;
    $("reset-emergency").disabled = busy || !app.online;
    $("enable-outputs").hidden = !disabledOutput;
    $("enable-outputs").disabled = !connected || busy || recording || latched;
    if (!connected || recording || latched || !disabledOutput) app.enableConfirmation = false;
    $("output-confirm").hidden = !app.enableConfirmation;
    $("confirm-enable").disabled = !connected || busy || recording || latched;
    $("output-confirm-targets").textContent = `${state.mode === "simulation" ? "模拟设备" : "真实控制器"} · ` + (state.channels || []).map((c) => `CH${c.id} ${display(c.sp)} ${Number(c.id) < 3 ? "°C" : "%RH"}`).join(" / ");
    $("serial-options").hidden = $("mode").value !== "serial";
    document.body.classList.toggle("emergency-latched", latched);
  }

  function renderSafety(state) {
    const safe = state.safety || {};
    const banner = $("safety-banner");
    let title, message, kind;
    if (!app.online) {
      title = "控制台连接中断 · 无法确认设备状态";
      message = "读数暂不可用。软件失联不会使控制器停机；如需立即停止，请使用实体停机或断电装置。";
      kind = "danger";
    } else if (safe.emergency_latched && safe.stop_confirmed) {
      title = state.mode === "simulation" ? "模拟四路停机已确认 · 启动已锁定" : "四路输出禁用状态已读回 · 启动已锁定";
      message = "已结束记录并保存。解除锁定不会恢复输出；恢复自动输出需单独操作。软件停机逐路执行，不是物理同步急停。";
      kind = "danger";
    } else if (safe.emergency_latched) {
      title = "停机尚未全部确认 · 请检查实体设备";
      message = "已请求四路软件停机，部分通道未能确认禁用。请立即使用设备的实体停机或断电装置；不要把按钮状态视为停机成功。";
      kind = "danger";
    } else if (state.mode === "simulation") {
      title = "模拟模式 · 当前数据来自模拟设备";
      message = "可以体验设定、绑定、曲线和导出。所有操作仅作用于模拟器，不会连接或改变真实控制器。";
      kind = "";
    } else if (!safe.stop_supported) {
      title = "真实控制器 · 软件停机能力未确认";
      message = safe.message || "当前仅供读取。未确认停机能力之前，不可开始控制。紧急情况下请使用实体停机装置。";
      kind = "warning";
    } else {
      title = safe.hardware_verified ? "真实控制器 · RS485 连接" : "真实控制器 · 尚未完成现场停机验证";
      message = "Start 只写入四路 SP，保留其他参数。软件停机依次禁用四路并读回确认，依赖通信；实体急停或断电装置始终优先。";
      kind = "warning";
    }
    banner.className = "notice" + (kind ? " " + kind : "");
    $("safety-title").textContent = title;
    $("safety-message").textContent = message;
    const results = Array.isArray(safe.stop_results) ? safe.stop_results : [];
    const key = JSON.stringify(results);
    if (key !== app.stopKey) {
      app.stopKey = key;
      const root = $("stop-results"); root.replaceChildren(); root.hidden = !results.length;
      for (const result of results) {
        const ch = result.channel ?? result.id;
        const row = element("div", result.confirmed ? "confirmed" : "unconfirmed");
        row.append(element("strong", "", `CH${ch}`), element("span", "", result.confirmed ? "已读回：输出禁用" : "未确认停机"));
        if (result.error) row.title = String(result.error);
        root.append(row);
      }
    }
  }

  function renderChannels(state) {
    const connected = state.connected && app.online;
    for (let id = 1; id <= 4; id++) {
      const c = (state.channels || []).find((c) => Number(c.id) === id) || {};
      const stamp = date(c.updated_at);
      const stale = !connected || (stamp && Date.now() - stamp.getTime() > 10000) || c.sensor_error;
      const value = !stale ? c.pv : null;
      $("pv" + id).textContent = display(value, c.decimals ?? 1);
      $("current-sp" + id).textContent = display(c.sp, c.decimals ?? 1);
      const out = $("output" + id);
      out.textContent = stale ? "状态未确认" : c.output_disabled === true ? "输出已禁用" : number(c.output) !== null ? `输出 ${display(c.output, 0)}%` : c.output_disabled === false ? "自动输出" : "输出 —";
      out.className = c.output_disabled === true ? "output-disabled" : "";
      const alarm = $("alarm" + id);
      alarm.hidden = number(c.alarm) === null || Number(c.alarm) === 0;
      alarm.textContent = `${stale ? "上次" : ""}报警位：${c.alarm ?? "—"}`;
      alarm.title = "控制器返回的原始报警位；未解释其具体含义，请核对设备说明。";
      $("pv" + id).closest(".sensor-card").classList.toggle("stale", Boolean(stale));
    }
    const key = JSON.stringify((state.channels || []).map((c) => ({ id: c.id, parameters: c.parameters })));
    if (key !== app.parametersKey) {
      app.parametersKey = key;
      const root = $("parameters"); root.replaceChildren();
      for (let id = 1; id <= 4; id++) {
        const c = (state.channels || []).find((c) => Number(c.id) === id) || {};
        const section = element("section", "parameter-channel");
        section.append(element("h3", "", `CH${id} · ${channelNames[id - 1]}`));
        const entries = Object.entries(c.parameters || {});
        if (!entries.length) section.append(element("p", "", "连接后读取原始参数"));
        else {
          const dl = element("dl");
          for (const [label, value] of entries) {
            const row = element("div");
            row.append(element("dt", "", label), element("dd", "", value === null ? "—" : typeof value === "object" ? JSON.stringify(value) : String(value)));
            dl.append(row);
          }
          section.append(dl);
        }
        root.append(section);
      }
    }
  }

  function downloadLink(id, format, className = "") {
    const a = element("a", className, format.toUpperCase());
    a.href = `/api/runs/${encodeURIComponent(String(id))}/${format}`;
    a.setAttribute("download", "");
    a.title = `下载 ${format.toUpperCase()} 数据`;
    return a;
  }

  function renderLists(state) {
    const runs = [...(state.runs || [])].sort((a, b) => (date(b.started_at)?.getTime() || 0) - (date(a.started_at)?.getTime() || 0));
    const historyKey = JSON.stringify(runs);
    if (historyKey !== app.historyKey) {
      app.historyKey = historyKey;
      $("history-count").textContent = `${runs.length} 次`;
      const root = $("run-history"); root.replaceChildren();
      if (!runs.length) root.append(element("p", "empty-list", "开始一次记录后，导出文件将在这里显示。"));
      const statuses = { running: "记录中", preparing: "准备中", recording: "记录中", stopped: "已停止", stopped_unconfirmed: "停止未确认", completed: "已保存", emergency: "紧急停机", emergency_stopped: "紧急停机", emergency_stopped_unconfirmed: "紧急停机未确认", recording_stopped_outputs_unchanged: "仅停止记录", fault_stopped: "故障停机", fault_stopped_unconfirmed: "故障停机未确认", enable_failed: "恢复输出失败", enable_failed_unconfirmed: "恢复失败 · 停机未确认", start_failed: "启动失败", interrupted: "意外中断", error: "发生错误" };
      for (const run of runs.slice(0, 30)) {
        const row = element("div", "history-row"); const info = element("div", "history-info");
        info.append(element("strong", "", time(run.started_at, true)), element("span", "", `${run.mode === "simulation" ? "模拟 · " : run.mode === "serial" ? "真实设备 · " : ""}${statuses[run.status] || run.status || "已记录"} · ${run.samples ?? run.sample_count ?? 0} 个采样`));
        const links = element("div", "history-links"); links.append(downloadLink(run.id, "csv"), downloadLink(run.id, "json"));
        row.append(info, links); root.append(row);
      }
    }
    const events = [...(state.events || [])].sort((a, b) => (date(b.timestamp)?.getTime() || 0) - (date(a.timestamp)?.getTime() || 0)).slice(0, 30);
    const eventsKey = JSON.stringify(events);
    if (eventsKey !== app.eventsKey) {
      app.eventsKey = eventsKey;
      const root = $("event-list"); root.replaceChildren();
      if (!events.length) root.append(element("li", "empty-list", "尚无事件。"));
      for (const event of events) {
        const li = element("li", event.level === "error" ? "error" : event.level === "warning" ? "warning" : "");
        const stamp = element("time", "", time(event.timestamp).slice(0, 5)); if (event.timestamp) stamp.dateTime = String(event.timestamp);
        li.append(stamp, element("span", "", event.message || "")); root.append(li);
      }
    }
  }

  function renderSession(state) {
    const samples = state.samples || [];
    const run = state.run;
    const latestRun = run || [...(state.runs || [])].sort((a, b) => (date(b.started_at)?.getTime() || 0) - (date(a.started_at)?.getTime() || 0))[0];
    const active = Boolean(state.recording);
    $("recording-badge").textContent = active ? "记录中" : (state.safety || {}).emergency_latched ? "停机锁定" : "待机";
    $("recording-badge").className = "pill " + (active ? "recording" : (state.safety || {}).emergency_latched ? "danger" : "neutral");
    $("run-status").textContent = active ? "正在记录四路数据" : samples.length ? "记录已保存" : "尚未开始记录";
    $("run-dot").className = "status-dot" + (active ? " active" : "");
    const started = date(run?.started_at);
    const elapsed = active && started ? (Date.now() - started.getTime()) / 1000 : samples.at(-1)?.elapsed_s || 0;
    $("elapsed").textContent = duration(elapsed);
    $("sample-count").textContent = String(run?.samples ?? run?.sample_count ?? samples.length);
    $("last-update").textContent = app.lastReceived ? `更新 ${time(app.lastReceived)}` : "等待数据";
    for (const format of ["csv", "json"]) {
      const link = $("export-" + format);
      const enabled = Boolean(latestRun?.id);
      link.classList.toggle("disabled", !enabled);
      link.setAttribute("aria-disabled", String(!enabled));
      if (enabled) { link.href = `/api/runs/${encodeURIComponent(String(latestRun.id))}/${format}`; link.setAttribute("download", ""); }
      else link.removeAttribute("href");
    }
  }

  function render(state) {
    app.state = state;
    const connected = app.online && state.connected;
    const modeBadge = $("mode-badge");
    modeBadge.textContent = !app.online ? "服务失联" : state.mode === "simulation" ? "模拟模式" : connected ? "真实设备已连接" : "真实设备未连接";
    modeBadge.className = "pill " + (!app.online ? "danger" : state.mode === "simulation" ? "simulation" : connected ? "connected" : "neutral");
    $("connection-status").className = "status-text" + (connected ? " connected" : "");
    $("connection-status").replaceChildren(element("span", "status-dot"), document.createTextNode(connected ? "已连接" : "未连接"));
    if (state.connected) {
      $("mode").value = state.mode === "serial" ? "serial" : "simulation";
      if (state.port) ensurePort(state.port, state.port);
      if (state.baudrate) $("baudrate").value = String(state.baudrate);
      if (state.address) $("address").value = String(state.address);
    }
    $("connection-detail").textContent = connected ? state.mode === "serial" ? `${state.port || "RS485"} · ${state.baudrate || "—"} bps · 地址 ${state.address || "—"}` : "模拟器已就绪。切换真实设备前，请先点击断开。" : "真实设备不会自动连接；请选择模式后连接。";
    $("footer-status").textContent = state.mode === "simulation" ? "本地模拟设备 · 未连接真实硬件" : connected ? "本地串口连接 · 四路独立传感器" : "本地控制台 · 真实设备未连接";
    renderSafety(state); renderChannels(state); renderSession(state); renderLists(state); updateControls(); drawCharts();
  }

  async function refreshState() {
    if (app.fetching) return;
    app.fetching = true;
    try {
      const state = await request("/api/state", undefined, 8000);
      app.online = true; app.lastReceived = new Date().toISOString();
      render(state);
      if (state.error) error(String(state.error));
    } catch (e) {
      app.online = false;
      if (app.state) render(app.state);
      else { renderSafety({}); updateControls(); $("mode-badge").textContent = "服务未连接"; $("mode-badge").className = "pill danger"; }
      error(e.message);
    } finally { app.fetching = false; }
  }

  async function action(path, body, successMessage) {
    app.busy++; updateControls();
    try {
      const result = await request(path, body);
      $("error-banner").hidden = true;
      if (result && Array.isArray(result.channels)) { app.online = true; app.lastReceived = new Date().toISOString(); render(result); }
      if (successMessage) toast(successMessage);
      return result;
    } catch (e) { error(e.message); return null; }
    finally { app.busy--; await refreshState(); updateControls(); }
  }

  function ensurePort(device, description) {
    if (![...$("port").options].some((option) => option.value === device)) {
      const option = element("option", "", description && description !== device ? `${device} · ${description}` : device); option.value = device; $("port").append(option);
    }
    if (app.state?.connected && app.state.port === device) $("port").value = device;
  }

  async function refreshPorts() {
    try {
      const selected = $("port").value;
      const result = await request("/api/ports", undefined, 8000);
      $("port").replaceChildren(element("option", "", "请选择串口")); $("port").options[0].value = "";
      for (const port of result.ports || []) ensurePort(port.device, port.description);
      if (selected) { ensurePort(selected, selected); $("port").value = selected; }
    } catch (e) { error(e.message); }
  }

  function chartSamples() {
    const all = (app.state?.samples || []).filter((s) => number(s.elapsed_s) !== null);
    if (!all.length) return [];
    const window = $("chart-window").value;
    const end = Number(all.at(-1).elapsed_s);
    return window === "all" ? all : all.filter((s) => Number(s.elapsed_s) >= end - Number(window) * 60);
  }

  function drawChart(canvasId, emptyId, ids, fallback, options = {}) {
    const canvas = options.canvas || $(canvasId);
    const rect = options.width ? {width: options.width, height: options.height} : canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const dpr = options.scale || Math.min(window.devicePixelRatio || 1, 2);
    const width = rect.width, height = rect.height;
    canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr);
    const samples = options.samples || chartSamples();
    if (emptyId) $(emptyId).hidden = samples.length > 0;
    const pad = { left: 40, right: 14, top: 9, bottom: 28 };
    const w = width - pad.left - pad.right, h = height - pad.top - pad.bottom;
    const values = samples.flatMap((s) => ids.flatMap((id) => [number(s["pv" + id]), number(s["sp" + id])])).filter((v) => v !== null);
    let min = values.length ? values.reduce((a, b) => Math.min(a, b), Infinity) : fallback[0];
    let max = values.length ? values.reduce((a, b) => Math.max(a, b), -Infinity) : fallback[1];
    const spread = Math.max(max - min, ids[0] > 2 ? 4 : 2);
    min -= spread * .18; max += spread * .18;
    const ySpan = max - min;
    const first = samples.length ? Number(samples[0].elapsed_s) : 0;
    const last = samples.length ? Number(samples.at(-1).elapsed_s) : 60;
    const xSpan = Math.max(last - first, 10);
    const x = (s) => pad.left + ((Number(s.elapsed_s) - first) / xSpan) * w;
    const y = (value) => pad.top + (max - value) / ySpan * h;
    ctx.font = '9px "Segoe UI", "Microsoft YaHei", sans-serif'; ctx.textBaseline = "middle";
    for (let i = 0; i <= 4; i++) {
      const yy = pad.top + h * i / 4;
      ctx.strokeStyle = "#edf1f6"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(pad.left, yy); ctx.lineTo(width - pad.right, yy); ctx.stroke();
      ctx.fillStyle = "#a1adbd"; ctx.textAlign = "right"; ctx.fillText((max - ySpan * i / 4).toFixed(1), pad.left - 9, yy);
    }
    for (let i = 0; i <= 4; i++) {
      const xx = pad.left + w * i / 4;
      ctx.textAlign = i === 0 ? "left" : i === 4 ? "right" : "center"; ctx.fillStyle = "#a1adbd";
      const seconds = first + xSpan * i / 4;
      ctx.fillText(last < 120 ? `${Math.round(seconds)} s` : seconds >= 3600 ? `${(seconds / 3600).toFixed(1)} h` : `${(seconds / 60).toFixed(seconds < 60 ? 1 : 0)} min`, xx, height - 9);
    }
    ctx.save(); ctx.beginPath(); ctx.rect(pad.left - 2, pad.top - 2, w + 4, h + 4); ctx.clip();
    for (const field of ["sp", "pv"]) {
      for (const id of ids) {
        ctx.strokeStyle = colors[id - 1]; ctx.globalAlpha = field === "sp" ? .5 : 1; ctx.lineWidth = field === "sp" ? 1.1 : 1.8; ctx.setLineDash(field === "sp" ? [4, 4] : []); ctx.lineJoin = "round";
        ctx.beginPath(); let started = false;
        for (const sample of samples) {
          const value = number(sample[field + id]);
          if (value === null) { started = false; continue; }
          if (!started) { ctx.moveTo(x(sample), y(value)); started = true; } else ctx.lineTo(x(sample), y(value));
        }
        ctx.stroke(); ctx.setLineDash([]);
        if (samples.length === 1 && number(samples[0][field + id]) !== null) { ctx.fillStyle = colors[id - 1]; ctx.beginPath(); ctx.arc(x(samples[0]), y(Number(samples[0][field + id])), field === "pv" ? 3 : 2, 0, Math.PI * 2); ctx.fill(); }
      }
    }
    ctx.restore();
    const latest = samples.at(-1);
    canvas.setAttribute("aria-label", `${ids[0] > 2 ? "湿度" : "温度"}记录曲线，${samples.length} 个显示采样。${latest ? ids.map((id) => `CH${id} 最新读数 ${display(latest["pv" + id])}，目标 ${display(latest["sp" + id])}`).join("；") : "尚无记录"}`);
  }

  function drawCharts() { drawChart("temperature-chart", "temperature-empty", [1, 2], [20, 30]); drawChart("humidity-chart", "humidity-empty", [3, 4], [40, 60]); }

  function exportPng() {
    const state = app.state;
    const samples = chartSamples();
    if (!state || !samples.length) { error("尚无曲线记录，请先开始一次记录。"); return; }
    const canvas = document.createElement("canvas");
    canvas.width = 1600; canvas.height = 1080;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#ffffff"; ctx.fillRect(0, 0, canvas.width, canvas.height);
    const font = '"Segoe UI", "Microsoft YaHei", sans-serif';
    ctx.fillStyle = "#142437"; ctx.font = `600 30px ${font}`; ctx.fillText("KCM-XJ4 · 温湿度曲线", 55, 65);
    const mode = state.mode === "simulation" ? "模拟设备（非真实硬件数据）" : "真实控制器 · RS485";
    ctx.fillStyle = "#637b96"; ctx.font = `18px ${font}`; ctx.fillText(`${mode}  |  ${state.recording ? "记录中快照" : "记录快照"}  |  ${samples.length} 个显示采样`, 55, 102);
    const range = `${time(samples[0].timestamp, true)} — ${time(samples.at(-1).timestamp, true)}`;
    ctx.font = `16px ${font}`; ctx.fillText(`时间范围：${range}  |  运行 ID：${state.run?.id || "—"}`, 55, 133);
    [["温度 / °C", [1, 2], [20, 30], 178], ["湿度 / %RH", [3, 4], [40, 60], 600]].forEach(([title, ids, fallback, top]) => {
      ctx.fillStyle = "#233e5d"; ctx.font = `600 20px ${font}`; ctx.fillText(title, 55, top);
      let legendX = 1040;
      for (const id of ids) {
        ctx.strokeStyle = colors[id - 1]; ctx.lineWidth = 3; ctx.beginPath(); ctx.moveTo(legendX, top - 6); ctx.lineTo(legendX + 23, top - 6); ctx.stroke();
        ctx.fillStyle = "#6b7f97"; ctx.font = `15px ${font}`; ctx.fillText(`CH${id} ${channelNames[id - 1]}`, legendX + 31, top);
        legendX += 145;
      }
      ctx.strokeStyle = "#9aaabd"; ctx.setLineDash([5, 4]); ctx.beginPath(); ctx.moveTo(legendX, top - 6); ctx.lineTo(legendX + 23, top - 6); ctx.stroke(); ctx.setLineDash([]); ctx.fillText("目标 SP", legendX + 31, top);
      const chart = document.createElement("canvas");
      drawChart(null, null, ids, fallback, { canvas: chart, width: 980, height: 246, scale: 2, samples });
      ctx.drawImage(chart, 40, top + 20, 1520, 380);
    });
    ctx.strokeStyle = "#e4eaf1"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(55, 1030); ctx.lineTo(1545, 1030); ctx.stroke();
    ctx.fillStyle = "#8b9aab"; ctx.font = `14px ${font}`; ctx.fillText("四路独立传感器 · PNG 仅导出当前显示范围；完整原始数据请使用 CSV / JSON。", 55, 1060);
    canvas.toBlob((blob) => {
      if (!blob) { error("曲线图片生成失败，请重试。"); return; }
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a"); link.href = url; link.download = `KCM-${state.mode}-${state.run?.id || new Date().toISOString().replace(/[:.]/g, "-")}-curves.png`;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast("温湿度曲线 PNG 已导出。");
    }, "image/png");
  }

  $("mode").addEventListener("change", updateControls);
  $("bind-temperature").addEventListener("change", syncBindings);
  $("bind-humidity").addEventListener("change", syncBindings);
  setpoints[0].addEventListener("input", syncBindings);
  setpoints[2].addEventListener("input", syncBindings);
  $("dismiss-error").addEventListener("click", () => { $("error-banner").hidden = true; });
  $("refresh-ports").addEventListener("click", refreshPorts);
  $("chart-window").addEventListener("change", drawCharts);
  $("export-png").addEventListener("click", exportPng);
  $("connect").addEventListener("click", async () => {
    const mode = $("mode").value;
    if (mode === "serial" && !$("port").value) { error("请选择控制器使用的串口。"); $("port").focus(); return; }
    if (mode === "serial" && (!Number.isInteger(Number($("address").value)) || Number($("address").value) < 1 || Number($("address").value) > 247)) { error("设备地址必须为 1–247 的整数，请使用原驱动中的地址。"); return; }
    const body = { mode, baudrate: Number($("baudrate").value), address: Number($("address").value) };
    if (mode === "serial" || $("port").value) body.port = $("port").value;
    await action("/api/connect", body, mode === "serial" ? "已连接，正在读取四路状态。" : "模拟设备已连接。");
  });
  $("disconnect").addEventListener("click", () => action("/api/disconnect", {}, "连接已断开。断开通信不会停止设备输出。"));
  $("start-form").addEventListener("submit", async (e) => {
    e.preventDefault(); syncBindings();
    if ($("start-button").disabled) return;
    const values = setpoints.map((input) => input.value.trim() === "" ? NaN : Number(input.value));
    if (values.some((value) => !Number.isFinite(value))) { error("请填写有效的温度与湿度目标。"); return; }
    if (values[2] < 0 || values[2] > 100 || values[3] < 0 || values[3] > 100) { error("湿度目标应在 0–100 %RH 之间。"); return; }
    await action("/api/start", { setpoints: values, bindings: { temperature: $("bind-temperature").checked, humidity: $("bind-humidity").checked } }, "目标已提交，四路数据开始记录。");
  });
  $("stop-control").addEventListener("click", () => action("/api/stop", {}, "已请求四路停机并结束记录，请查看逐路确认结果。"));
  $("stop-recording").addEventListener("click", () => action("/api/stop-recording", {}, "记录已保存。控制器仍按当前设定运行。"));
  $("emergency-stop").addEventListener("click", async () => {
    if (app.emergencyBusy) return;
    app.emergencyBusy = true; app.enableConfirmation = false; updateControls();
    try { await action("/api/emergency-stop", {}, "四路停机请求已发送，请检查每路确认结果。若未确认，请使用实体停机装置。"); }
    finally { app.emergencyBusy = false; updateControls(); }
  });
  $("reset-emergency").addEventListener("click", () => action("/api/reset-emergency", {}, "软件停机锁定已解除，四路输出保持禁用。"));
  $("enable-outputs").addEventListener("click", () => { app.enableConfirmation = true; updateControls(); $("confirm-enable").focus(); });
  $("cancel-enable").addEventListener("click", () => { app.enableConfirmation = false; updateControls(); $("enable-outputs").focus(); });
  $("confirm-enable").addEventListener("click", async () => {
    app.enableConfirmation = false; updateControls();
    await action("/api/enable-outputs", {}, "已请求恢复自动输出，请检查四路状态。");
  });
  new ResizeObserver(drawCharts).observe($("temperature-chart").parentElement);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshState(); });
  updateControls(); drawCharts(); refreshPorts(); refreshState();
  setInterval(refreshState, 1000);
})();
