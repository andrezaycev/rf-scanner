"use strict";

const $ = (id) => document.getElementById(id);
const value = (id) => $(id).value;
const number = (id) => Number(value(id));
const checked = (id) => $(id).checked;
const SERIES = {
  current: { name: "Current", color: "#63dce9" },
  peak: { name: "Peak Hold", color: "#ffbf78" },
  average: { name: "Average", color: "#c2a8ff" },
  noise: { name: "Noise Floor", color: "#67d5a5" },
};
const OVERLAY = {
  exclude: { label: "Исключение", color: "#f18289" },
  mic: { label: "Микрофон", color: "#63dce9" },
  iem: { label: "IEM", color: "#c2a8ff" },
};
const STATUS = {
  running: "Сканирование", stopping: "Остановка…", completed: "Завершён", stopped: "Остановлен",
  interrupted: "Прерван", error: "Ошибка",
};
const CONFIG = {
  displaylogo: false, displayModeBar: true, responsive: true, scrollZoom: true,
  modeBarButtonsToRemove: ["lasso2d", "select2d", "autoScale2d"],
};
const MAX_SIGNALS = 300;

let hardware = null;
let live = null;
let displayed = null;
let spectrum = null;
let comparison = null;
let followLive = true;
let plottedRevision = -1;
let renderedStatus;
let draftOverlays = [];
let toastTimer;
let thresholdTimer;
let navigation = 0;
let plotSequence = 0;
let linked = false;

async function request(path, method = "GET", data = null) {
  const options = { method, cache: "no-store" };
  if (data !== null) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let details;
    try {
      ({ detail: details } = await response.json());
    } catch {
      details = "Сервер не ответил.";
    }
    if (Array.isArray(details)) details = details.map((issue) => issue.msg.replace(/^Value error, /, "")).join(" ");
    throw new Error(details || `HTTP ${response.status}`);
  }
  return response;
}

async function json(path, method, data) {
  return (await request(path, method, data)).json();
}

function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
  $("notice").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("notice").hidden = true; }, 6500);
}

function report(error) {
  notice(error.message, true);
}

function make(tag, text, className = "") {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(label, handler) {
  const element = make("button", label);
  element.type = "button";
  element.addEventListener("click", () => Promise.resolve().then(handler).catch(report));
  return element;
}

function nowRunning() {
  return live && ["running", "stopping"].includes(live.status);
}

function syncControls() {
  const running = nowRunning();
  const data = Boolean(displayed?.has_peak || displayed?.has_current || displayed?.has_average);
  $("start").disabled = Boolean(running) || !hardware?.connected;
  $("stop").disabled = live?.status !== "running";
  $("retry").disabled = Boolean(running) || !displayed || !hardware?.connected;
  $("reset-peak").disabled = !displayed?.has_peak;
  $("show-export").disabled = !data;
  $("export").disabled = !displayed?.[`has_${value("export-variant")}`];
  $("clear-compare").disabled = !comparison;
  $("back-live").disabled = !live || followLive;
}

async function refreshDevice() {
  hardware = await json("/api/device");
  $("device-light").className = `led ${hardware.busy ? "busy" : hardware.connected ? "connected" : "error"}`;
  $("device-status").textContent = hardware.connected
    ? `${hardware.model} · ${hardware.tuner}`
    : hardware.error;
  $("device-status").title = hardware.connected ? `USB ${hardware.serial || ""}` : hardware.error;
  syncControls();
}

function bandRow(start = "", end = "") {
  const row = make("div", undefined, "band-row");
  for (const [label, val, name] of [["От, МГц", start, "start"], ["До, МГц", end, "end"]]) {
    const field = make("label", label);
    const input = document.createElement("input");
    Object.assign(input, { type: "number", min: "0.1", max: "2200", step: "any", required: true, value: val, name });
    input.addEventListener("input", () => { $("preset").value = "custom"; });
    field.append(input);
    row.append(field);
  }
  const remove = button("×", () => {
    row.remove();
    $("preset").value = "custom";
    syncBandButtons();
  });
  remove.setAttribute("aria-label", "Удалить диапазон");
  row.append(remove);
  return row;
}

function syncBandButtons() {
  const rows = [...$("bands").children];
  for (const row of rows) row.querySelector("button").disabled = rows.length === 1;
  $("add-band").disabled = rows.length >= 12;
}

function replaceBands(bands) {
  $("bands").replaceChildren(...bands.map(({ start, end }) => bandRow(start, end)));
  syncBandButtons();
}

function setPreset() {
  const preset = value("preset");
  if (preset === "full") {
    if (!hardware?.ranges?.length) {
      $("preset").value = "custom";
      notice("Полный диапазон появится после определения тюнера.", true);
      return;
    }
    replaceBands(hardware.ranges.map(([start, end]) => ({ start: start / 1e6, end: end / 1e6 })));
  } else if (preset !== "custom") {
    const [start, end] = preset.split(",").map(Number);
    replaceBands([{ start, end }]);
  }
}

function scanSettings() {
  return {
    bands: [...$("bands").children].map((row) => ({
      start: row.querySelector("[name=start]").valueAsNumber,
      end: row.querySelector("[name=end]").valueAsNumber,
    })),
    step_khz: number("step"), gain: number("gain"), interval: number("interval"),
    duration: value("mode") === "continuous" ? null : number("duration"),
    agc: checked("agc"), correction: number("correction"), calibrated: checked("calibrated"),
    venue: value("venue"), comment: value("comment"), scan_type: value("scan-type"),
    threshold: number("threshold"), overlays: overlays(),
  };
}

function copySettings(settings) {
  const fields = {
    venue: settings.venue, "scan-type": settings.scan_type, step: settings.step_khz,
    interval: settings.interval, duration: settings.duration ?? 600, gain: settings.gain,
    correction: settings.correction, comment: settings.comment, mode: settings.duration === null ? "continuous" : "manual",
  };
  Object.entries(fields).forEach(([id, field]) => { $(id).value = field; });
  $("agc").checked = settings.agc;
  $("calibrated").checked = settings.calibrated;
  $("gain").disabled = settings.agc;
  $("duration").disabled = settings.duration === null;
  $("preset").value = "custom";
  replaceBands(settings.bands);
}

async function startScan(settings) {
  $("start").disabled = true;
  try {
    live = await json("/api/scans", "POST", settings);
    followLive = true;
    selectSession(live);
    await refreshDevice();
    await loadHistory();
  } finally {
    syncControls();
  }
}

function timeLabel(seconds) {
  const total = Math.max(0, Math.floor(seconds || 0));
  const parts = [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60];
  return (parts[0] ? parts : parts.slice(1)).map((part) => String(part).padStart(2, "0")).join(":");
}

function gainLabel(run) {
  if (run.settings.agc) return "AGC";
  return run.effective_gain == null ? `${run.settings.gain} дБ запрошено` : `${run.effective_gain} дБ`;
}

function units() {
  return displayed?.settings.calibrated ? "dBm (оценка)" : "дБ (отн.)";
}

function renderRun() {
  const run = displayed;
  const settings = run?.settings;
  $("scan-description").textContent = run
    ? `${settings.venue || "Без названия"} · ${settings.scan_type} · ${gainLabel(run)} · поправка ${settings.correction} дБ`
    : "RTL-SDR · уровни в относительных дБ";
  $("run-status").textContent = STATUS[run?.status] || "Ожидание";
  $("elapsed").textContent = timeLabel(run?.elapsed);
  $("cycles").textContent = run?.complete_cycles ?? 0;
  $("bin-width").textContent = spectrum?.steps_khz.length
    ? spectrum.steps_khz.slice(0, 3).map((step) => step.toFixed(3)).join(" / ") + " кГц" : "—";
  $("threshold-unit").textContent = settings?.calibrated ? "dBm" : "дБ";
  $("signal-unit").textContent = `Уровень, ${units()}`;
  const duration = settings?.duration;
  const full = run?.status === "completed" ? 100 : 0;
  const progress = duration ? Math.min(100, 100 * run.elapsed / duration) : full;
  $("progress").classList.toggle("indeterminate", run?.status === "running" && duration === null);
  $("progress").setAttribute("aria-valuenow", progress.toFixed(0));
  $("progress-fill").style.width = `${progress}%`;
  const details = run ? [
    `${dateLabel(run.started_at)} · ${run.device.model} · ${run.device.tuner}`,
    settings.bands.map(({ start, end }) => `${start}–${end} МГц`).join(", ") +
      ` · шаг до ${settings.step_khz} кГц · интеграция ${settings.interval} с · ${units()}`,
    settings.comment,
  ].filter(Boolean).join("\n") : "Выберите замер.";
  $("scan-details").textContent = details;
  const messages = [
    run?.error, ...(run?.warnings || []), ...(spectrum?.warnings || []), ...(comparison?.warnings || []),
  ].filter(Boolean);
  $("diagnostics").textContent = messages.join("\n");
  $("diagnostics").hidden = !messages.length;
  syncControls();
}

function selectSession(run) {
  navigation += 1;
  displayed = run;
  spectrum = null;
  comparison = null;
  plottedRevision = -1;
  if (run) $("threshold").value = run.threshold ?? run.settings.threshold;
  renderRun();
  renderOverlays();
  renderExports();
  renderSignals();
  drawing();
  if (run) loadSpectrum().catch(report);
}

async function loadSpectrum() {
  if (!displayed) return;
  const id = displayed.id;
  const generation = navigation;
  const revision = displayed.revision;
  const threshold = number("threshold");
  const result = await json(`/api/scans/${id}/spectrum?threshold=${encodeURIComponent(threshold)}`);
  if (generation !== navigation || id !== displayed?.id || threshold !== number("threshold")) return;
  spectrum = result;
  plottedRevision = revision;
  renderRun();
  renderSignals();
  drawing();
}

async function pollLive() {
  try {
    const previous = live;
    live = await json("/api/live");
    if (followLive && live) {
      if (displayed?.id !== live.id) {
        selectSession(live);
      } else {
        displayed = live;
        if (plottedRevision !== live.revision || renderedStatus !== live.status) await loadSpectrum();
        renderRun();
      }
    }
    if (!hardware || renderedStatus !== live?.status || live?.id !== previous?.id) {
      renderedStatus = live?.status;
      await Promise.all([loadHistory(), refreshDevice()]);
    }
    syncControls();
  } catch (error) {
    if (hardware?.connected) {
      renderedStatus = undefined;
      hardware = null;
      $("device-light").className = "led error";
      $("device-status").textContent = "Локальный сервер недоступен";
      syncControls();
    }
  } finally {
    setTimeout(pollLive, 1400);
  }
}

function plotSeries(rows, name, color, type = "scattergl") {
  const x = [];
  const y = [];
  const steps = [];
  let previous;
  for (const row of rows) {
    if (previous && row[0] - previous[0] > 1.15 * Math.max(row[2], previous[2]) / 1000) {
      x.push(null);
      y.push(null);
      steps.push(null);
    }
    x.push(row[0]);
    y.push(row[1]);
    steps.push(row[2]);
    previous = row;
  }
  return {
    x, y, customdata: steps, type, name, mode: "lines", line: { color, width: 1.3 },
    hovertemplate: "%{x:.6f} МГц · %{y:.2f} " + units() + "<br>Бин %{customdata:.3f} кГц<extra>%{fullData.name}</extra>",
  };
}

function axis(title) {
  return { title: { text: title, standoff: 9 }, gridcolor: "#283548", zeroline: false, tickfont: { size: 11 },
    tickcolor: "#36465a", linecolor: "#36465a", ticks: "outside", automargin: true };
}

function bounds() {
  const bands = displayed?.settings.bands || scanSettings().bands;
  const min = Math.min(...bands.map(({ start }) => start));
  const max = Math.max(...bands.map(({ end }) => end));
  if (Number.isFinite(min) && Number.isFinite(max) && min < max) return [min, max];
  return [470, 870];
}

function baseLayout() {
  return {
    paper_bgcolor: "#131925", plot_bgcolor: "#131925", margin: { t: 12, b: 45, l: 68, r: 24 },
    font: { family: "system-ui, sans-serif", color: "#aab9cf", size: 11 },
    xaxis: { ...axis("Частота, МГц"), range: bounds(), tickformat: ",.6~f", separatethousands: false },
    showlegend: false, uirevision: displayed?.id || "empty",
    hoverlabel: { bgcolor: "#1d2b3d", bordercolor: "#506981", font: { color: "#edf5fd" } },
  };
}

function overlays() {
  return displayed ? displayed.overlays ?? displayed.settings.overlays : draftOverlays;
}

function spectrumShapes() {
  const shapes = overlays().map(({ kind, start, end }) => ({
    type: "rect", xref: "x", yref: "paper", x0: start, x1: end, y0: 0, y1: 1,
    fillcolor: OVERLAY[kind].color, opacity: .16, line: { width: 1, color: OVERLAY[kind].color }, layer: "below",
  }));
  if ($("threshold").checkValidity() && value("threshold") !== "") {
    shapes.push({
      type: "line", xref: "paper", yref: "y", x0: 0, x1: 1, y0: number("threshold"), y1: number("threshold"),
      line: { color: "#ef8188", width: 1, dash: "dot" },
    });
  }
  return shapes;
}

async function drawCharts() {
  if (!window.Plotly) return;
  const sequence = ++plotSequence;
  const traces = [];
  for (const [key, { name, color }] of Object.entries(SERIES)) {
    if (checked(`trace-${key}`) && spectrum?.traces[key].length) {
      traces.push(plotSeries(spectrum.traces[key], name, color));
    }
  }
  if (comparison) {
    traces.push(plotSeries(comparison.trace, comparison.venue || "Сравнение", "#81a5ff"));
  }
  if (checked("trace-markers") && spectrum?.signals.length) {
    const signals = spectrum.signals.slice(0, MAX_SIGNALS);
    traces.push({
      type: "scattergl", mode: "markers", name: "Сигнал",
      x: signals.map((signal) => signal.center), y: signals.map((signal) => signal.level),
      customdata: signals.map((signal) => signal.width),
      marker: { symbol: "triangle-down", size: 8, color: "#f18289" },
      hovertemplate: "%{x:.6f} МГц · %{y:.2f} " + units() + "<br>Ширина %{customdata:.2f} кГц<extra>Сигнал</extra>",
    });
  }
  const hasData = Boolean(spectrum && Object.values(spectrum.traces).some((rows) => rows.length));
  $("spectrum-empty").textContent = displayed
    ? (hasData ? "Включите кривые спектра" : displayed.status === "running" ? "Ожидание первого прохода" : "Нет сохранённых отсчётов")
    : "Запустите сканирование или откройте замер из истории";
  $("spectrum-empty").hidden = traces.length > 0;
  const layout = {
    ...baseLayout(), yaxis: { ...axis(`Уровень, ${units()}`), ...(!hasData ? { range: [-80, -10] } : {}) },
    hovermode: "closest", dragmode: "pan", shapes: spectrumShapes(),
    showlegend: Boolean(comparison),
    legend: { orientation: "h", y: 1, x: 0, xanchor: "left", yanchor: "bottom", bgcolor: "transparent" },
  };
  await Plotly.react($("spectrum"), traces, layout, CONFIG);
  if (sequence !== plotSequence) return;
  if (!linked) {
    $("spectrum").on("plotly_relayout", (event) => {
      if ($("waterfall")._fullLayout && (event["xaxis.range[0]"] !== undefined || event["xaxis.autorange"])) {
        const range = event["xaxis.autorange"] ? bounds() : [event["xaxis.range[0]"], event["xaxis.range[1]"]];
        Plotly.relayout($("waterfall"), { "xaxis.range": range });
      }
    });
    linked = true;
  }
  $("waterfall-panel").hidden = !checked("show-waterfall");
  if (checked("show-waterfall")) {
    const wf = spectrum?.waterfall;
    $("waterfall-empty").hidden = Boolean(wf?.z.length);
    const heatmap = wf?.z.length ? [{
      ...wf, type: "heatmap", hoverongaps: false, colorscale: [
        [0, "#11182e"], [.3, "#223d6e"], [.55, "#167f8a"], [.78, "#60dbac"], [1, "#ffe28a"],
      ],
      colorbar: { thickness: 8, x: 1, y: .5, len: .82, tickfont: { size: 10 } },
      hovertemplate: "%{x:.4f} МГц · %{y}<br>Макс. %{z:.2f} " + units() + "<extra></extra>",
    }] : [];
    const lower = baseLayout();
    lower.yaxis = { ...axis("Проход"), type: "category", gridcolor: "#131925", nticks: 8 };
    await Plotly.react($("waterfall"), heatmap, lower, CONFIG);
  }
  drawOccupancy();
}

function drawing() {
  drawCharts().catch(report);
}

function drawOccupancy() {
  $("occupancy").hidden = !spectrum?.bands.some((band) => band.coverage > 0);
  if ($("occupancy").hidden) return;
  const canvas = $("occupancy-bar");
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(canvas.clientWidth * ratio));
  canvas.height = Math.round(8 * ratio);
  const context = canvas.getContext("2d");
  const [low, high] = bounds();
  const scale = canvas.width / (high - low);
  context.fillStyle = "#263344";
  context.fillRect(0, 0, canvas.width, canvas.height);
  for (const [start, end, busy] of spectrum.mask) {
    context.fillStyle = busy ? "#f18289" : "#388477";
    context.fillRect((start - low) * scale, 0, (end - start) * scale, canvas.height);
  }
  $("band-stats").replaceChildren(...spectrum.bands.map(({ start, end, occupancy, coverage }) =>
    make("span", `${start}–${end} МГц · занято ${occupancy == null ? "—" : occupancy + "%"} · покрытие ${coverage}%`)));
}

function renderSignals() {
  const signals = spectrum?.signals || [];
  $("signal-count").textContent = String(signals.length);
  const rows = signals.slice(0, MAX_SIGNALS).map((signal) => {
    const row = document.createElement("tr");
    for (const item of [signal.center.toFixed(6), `${signal.start.toFixed(6)}–${signal.end.toFixed(6)}`,
      signal.width.toFixed(2), signal.level.toFixed(2)]) row.append(make("td", item));
    return row;
  });
  $("signal-rows").replaceChildren(...rows);
  $("no-signals").hidden = signals.length > 0 && signals.length <= MAX_SIGNALS;
  $("no-signals").textContent = signals.length > MAX_SIGNALS
    ? `Показано ${MAX_SIGNALS} самых мощных сигналов из ${signals.length}.`
    : spectrum?.mask.length ? "Порог занятости не превышен." : "Сигналы появятся после замера.";
}

function renderOverlays() {
  const entries = overlays().map(({ name, kind, start, end }, index) => {
    const entry = make("li");
    entry.append(make("span", `${name} · ${OVERLAY[kind].label} · ${start}–${end} МГц`),
      button("Удалить", () => saveAnnotations(overlays().filter((_, i) => i !== index))));
    return entry;
  });
  $("overlay-list").replaceChildren(...entries);
}

async function saveAnnotations(items) {
  if (displayed) {
    const id = displayed.id;
    const updated = await json(`/api/scans/${id}/annotations`, "PUT", { threshold: number("threshold"), overlays: items });
    if (displayed?.id !== id) return;
    displayed = updated;
  } else {
    draftOverlays = items;
  }
  renderOverlays();
  await loadSpectrum();
  if (!displayed) drawing();
}

function dateLabel(date) {
  return new Date(date).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

async function loadHistory() {
  const scans = await json("/api/history");
  const entries = scans.map((run) => {
    const entry = make("li");
    const title = make("span", run.settings.venue || "Без названия");
    title.append(make("span", `${dateLabel(run.started_at)} · ${run.settings.scan_type} · ${STATUS[run.status]}`, "muted"));
    const open = button("Открыть", async () => {
      followLive = false;
      selectSession(await json(`/api/scans/${run.id}`));
    });
    const add = button("Сравнить", async () => {
      if (!displayed) throw new Error("Сначала откройте основной замер.");
      const base = displayed.id;
      if (base === run.id) throw new Error("Выберите другой замер.");
      const result = await json(`/api/scans/${base}/compare/${run.id}`);
      if (displayed?.id !== base) return;
      comparison = result;
      renderRun();
      drawing();
    });
    entry.append(title, open, add);
    return entry;
  });
  $("history-list").replaceChildren(...(entries.length ? entries : [make("li", "Сохранённых замеров пока нет.", "panel-note")]));
  return scans;
}

function renderExports() {
  const items = Object.entries(displayed?.exports || {}).reverse();
  $("export-list").replaceChildren(...items.map(([name, meta]) => {
    const item = make("li");
    const link = make("a", name);
    link.href = `/api/scans/${displayed.id}/exports/${encodeURIComponent(name)}`;
    const title = make("span");
    title.append(link, make("span", `${meta.points} отсчётов · ${meta.units === "relative" ? "относительные уровни" : "оценка dBm"}`, "muted"));
    item.append(title);
    return item;
  }));
}

async function exportScan() {
  const run = displayed;
  const variant = value("export-variant");
  const relative = !run.settings.calibrated;
  if (relative) {
    const dialog = $("relative-dialog");
    dialog.returnValue = "";
    dialog.showModal();
    await new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
    if (dialog.returnValue !== "confirm") return;
  }
  const response = await request(`/api/scans/${run.id}/export`, "POST", { variant, acknowledge_relative: relative });
  const disposition = response.headers.get("Content-Disposition") || "";
  const name = disposition.match(/filename="([^"]+)"/)?.[1] || "RF-Scanner.csv";
  const download = document.createElement("a");
  download.href = URL.createObjectURL(await response.blob());
  download.download = name;
  document.body.append(download);
  download.click();
  download.remove();
  setTimeout(() => URL.revokeObjectURL(download.href), 15000);
  if (displayed?.id === run.id) {
    const updated = await json(`/api/scans/${run.id}`);
    if (displayed?.id === run.id) {
      displayed = updated;
      renderExports();
    }
  }
  notice(`Сохранено ${response.headers.get("X-Scan-Points")} отсчётов · ${name}`);
}

function tab(panel) {
  for (const element of document.querySelectorAll(".tab")) {
    const selected = element.dataset.panel === panel;
    element.classList.toggle("selected", selected);
    element.setAttribute("aria-expanded", String(selected));
    $(element.dataset.panel).hidden = !selected;
  }
  if (panel === "history-panel") loadHistory().catch(report);
}

replaceBands([{ start: 470, end: 870 }]);
$("preset").addEventListener("change", () => { setPreset(); if (!displayed) drawing(); });
$("add-band").addEventListener("click", () => {
  $("bands").append(bandRow());
  $("preset").value = "custom";
  syncBandButtons();
});
$("refresh-device").addEventListener("click", () => refreshDevice().catch(report));
$("agc").addEventListener("change", () => { $("gain").disabled = checked("agc"); });
$("mode").addEventListener("change", () => {
  const mode = value("mode");
  $("duration").disabled = mode === "continuous";
  if (mode !== "continuous" && mode !== "manual") $("duration").value = mode;
});
$("duration").addEventListener("input", () => { $("mode").value = "manual"; });
$("scan-form").addEventListener("submit", (event) => {
  event.preventDefault();
  startScan(scanSettings()).catch(report);
});
$("stop").addEventListener("click", async () => {
  try {
    live = await json("/api/stop", "POST", {});
    if (followLive) displayed = live;
    renderRun();
  } catch (error) { report(error); }
});
$("retry").addEventListener("click", () => {
  const current = displayed.effective_gain ?? displayed.settings.gain;
  const gains = hardware.gains || [];
  const lower = gains.filter((gain) => gain <= current - 5).at(-1) ?? gains.filter((gain) => gain < current).at(-1);
  if (lower === undefined) {
    notice("У тюнера нет доступной ступени усиления ниже текущей.", true);
    return;
  }
  const settings = {
    ...displayed.settings, gain: lower, agc: false, calibrated: false, correction: 0,
    overlays: overlays(), threshold: -35,
  };
  copySettings(settings);
  startScan(settings).catch(report);
});
$("reset-peak").addEventListener("click", async () => {
  try {
    const id = displayed.id;
    const updated = await json(`/api/scans/${id}/reset`, "POST", {});
    if (displayed?.id === id) {
      displayed = updated;
      await loadSpectrum();
    }
  } catch (error) { report(error); }
});
const scanCard = $("spectrum").closest(".card");
function layoutFullscreen() {
  const enabled = document.fullscreenElement === scanCard || scanCard.classList.contains("full-viewport");
  $("fullscreen").setAttribute("aria-pressed", String(enabled));
  drawing();
}
function viewportFullscreen(enabled) {
  scanCard.classList.toggle("full-viewport", enabled);
  document.body.classList.toggle("plot-fullscreen", enabled);
  layoutFullscreen();
}

$("fullscreen").addEventListener("click", async () => {
  if (scanCard.classList.contains("full-viewport")) {
    viewportFullscreen(false);
  } else if (document.fullscreenElement) {
    await document.exitFullscreen();
  } else {
    try {
      await scanCard.requestFullscreen();
    } catch {
      viewportFullscreen(true);
    }
  }
});
document.addEventListener("fullscreenchange", layoutFullscreen);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && scanCard.classList.contains("full-viewport")) viewportFullscreen(false);
});
$("trace-options").addEventListener("change", drawing);
$("show-waterfall").addEventListener("change", drawing);
$("threshold").addEventListener("input", () => {
  if (!$("threshold").checkValidity() || value("threshold") === "") return;
  clearTimeout(thresholdTimer);
  const current = displayed?.id;
  thresholdTimer = setTimeout(() => {
    if (current === displayed?.id) saveAnnotations(overlays()).catch(report);
  }, 300);
});
$("overlay-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const shape = { name: value("overlay-name").trim(), kind: value("overlay-kind"),
    start: number("overlay-start"), end: number("overlay-end") };
  if (!shape.name || shape.start >= shape.end) {
    notice("Укажите название и диапазон с возрастающими частотами.", true);
    return;
  }
  saveAnnotations([...overlays(), shape]).then(() => event.target.reset()).catch(report);
});
$("export-variant").addEventListener("change", syncControls);
$("export").addEventListener("click", () => exportScan().catch(report));
$("show-export").addEventListener("click", () => {
  tab("export-panel");
  $("export-panel").scrollIntoView({ block: "nearest", behavior: "smooth" });
});
$("clear-compare").addEventListener("click", () => { comparison = null; renderRun(); drawing(); });
$("back-live").addEventListener("click", () => { followLive = true; selectSession(live); });
for (const element of document.querySelectorAll(".tab")) {
  element.addEventListener("click", () => tab(element.dataset.panel));
}
new ResizeObserver(drawOccupancy).observe($("spectrum"));
async function initialize() {
  try {
    const [scans, latest] = await Promise.all([loadHistory(), json("/api/live"), refreshDevice()]);
    live = latest;
    if (navigation === 0 && live) {
      selectSession(live);
    } else if (navigation === 0 && scans.length) {
      const first = await json(`/api/scans/${scans[0].id}`);
      if (navigation === 0) {
        followLive = false;
        selectSession(first);
      }
    }
  } catch (error) {
    report(error);
  }
  pollLive();
}
drawing();
initialize();
setInterval(() => { if (!nowRunning()) refreshDevice().catch(() => {}); }, 10000);
