const panel = document.querySelector("[data-hpa-trends]");
const historyDuration = 10 * 60 * 1000;
const clock = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const compactNumber = new Intl.NumberFormat("zh-CN", { notation: "compact", maximumFractionDigits: 1 });
const cpuSeries = [
  { field: "target", color: "#9c5000", width: 1.5, dash: [6, 5], stepped: true },
  { field: "cpu", color: "#155acb", width: 2.5, point: true, stepped: true },
];
const replicaSeries = [
  { field: "current", color: "#6377a0", width: 4, stepped: true },
  { field: "ready", color: "#08785e", width: 2.5, stepped: true },
  { field: "desired", color: "#9c5000", width: 1.5, dash: [5, 4], stepped: true },
];
let storageKey;
let samples = [];
let scheduled = false;

function drawSeries(context, points, series, x, y) {
  let previous = null;
  context.strokeStyle = series.color;
  context.lineWidth = series.width;
  context.setLineDash(series.dash || []);
  context.beginPath();
  for (const point of points) {
    const value = point[series.field];
    if (!Number.isFinite(value)) {
      previous = null;
      continue;
    }
    const left = x(point.time);
    const top = y(value);
    if (!previous || point.time - previous.time > 90000) {
      context.moveTo(left, top);
    } else {
      if (series.stepped) context.lineTo(left, y(previous[series.field]));
      context.lineTo(left, top);
    }
    previous = point;
  }
  context.stroke();
  context.setLineDash([]);
  const last = points.at(-1);
  if ((series.point || points.length === 1) && Number.isFinite(last?.[series.field])) {
    context.beginPath();
    context.fillStyle = series.color;
    context.arc(x(last.time), y(last[series.field]), series.width + 1, 0, 2 * Math.PI);
    context.fill();
  }
}

function drawChart(kind, series, lowerScale, end, start) {
  const canvas = panel.querySelector(`[data-hpa-chart="${kind}"]`);
  const empty = panel.querySelector(`[data-chart-empty="${kind}"]`);
  const context = canvas.getContext("2d");
  if (!context) return;
  const { width, height } = canvas.getBoundingClientRect();
  if (width < 100 || height < 60) return;

  const pixelRatio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * pixelRatio);
  canvas.height = Math.round(height * pixelRatio);
  context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
  const haveValues = samples.some((point) => Number.isFinite(point[kind === "cpu" ? "cpu" : "current"]));
  empty.hidden = haveValues;
  if (!haveValues) return;

  const max = Math.max(lowerScale, ...samples.flatMap((point) => series.map(({ field }) => point[field] ?? 0)));
  const magnitude = 10 ** Math.floor(Math.log10(max / 4));
  const step = magnitude * [1, 2, 2.5, 5, 10].find((value) => value * magnitude >= max / 4);
  const ticks = Math.ceil(max / step);
  const left = 42;
  const right = width - 12;
  const top = 14;
  const bottom = height - 28;
  const x = (time) => left + ((time - start) / (end - start)) * (right - left);
  const y = (value) => bottom - (value / (step * ticks)) * (bottom - top);

  context.font = "12px system-ui, sans-serif";
  context.fillStyle = "#52627a";
  context.textAlign = "right";
  context.textBaseline = "middle";
  context.strokeStyle = "#dce4ef";
  for (let tick = 0; tick <= ticks; tick += 1) {
    const value = tick * step;
    const line = y(value);
    context.fillText(compactNumber.format(value), left - 7, line);
    context.beginPath();
    context.moveTo(left, line);
    context.lineTo(right, line);
    context.stroke();
  }

  context.textBaseline = "top";
  const offsets = width >= 270 ? [0, 0.5, 1] : [0, 1];
  for (const offset of offsets) {
    const time = start + offset * (end - start);
    context.textAlign = offset === 0 ? "left" : offset === 1 ? "right" : "center";
    context.fillText(clock.format(time), x(time), bottom + 8);
  }

  for (const item of series) {
    const points = item.field === "target" && start < samples[0].time
      ? [{ ...samples[0], time: start }, ...samples]
      : samples;
    drawSeries(context, points, item, x, y);
  }
}

function drawHistory() {
  const list = panel.querySelector("[data-hpa-history]");
  const changes = samples.filter((point, index) => point.state !== samples[index - 1]?.state);
  panel.querySelector("[data-hpa-history-empty]").hidden = changes.length > 0;
  list.replaceChildren(...changes.slice(-6).map((point) => {
    const item = document.createElement("li");
    const time = document.createElement("time");
    time.dateTime = new Date(point.time).toISOString();
    time.textContent = clock.format(point.time);
    const label = document.createElement("span");
    label.textContent = point.state;
    item.append(time, label);
    return item;
  }));
}

function scheduleDraw() {
  if (scheduled) return;
  scheduled = true;
  requestAnimationFrame(() => {
    scheduled = false;
    const end = samples.at(-1)?.time ?? Date.now();
    const start = Math.min(samples[0]?.time ?? end, end - 30000);
    drawChart("cpu", cpuSeries, 100, end, start);
    drawChart("replicas", replicaSeries, 4, end, start);
    drawHistory();
  });
}

function recordStatus() {
  const element = document.querySelector("[data-hpa-reading]");
  if (!element) return;
  const { deployment, ...reading } = JSON.parse(element.dataset.hpaReading);
  const key = `kubelab-hpa:${location.pathname}:${deployment}`;
  if (key !== storageKey) {
    storageKey = key;
    try {
      const saved = JSON.parse(sessionStorage.getItem(key));
      samples = Array.isArray(saved) ? saved.filter((point) => point && Number.isFinite(point.time)) : [];
    } catch {
      samples = [];
    }
  }
  const time = Date.now();
  samples = samples.filter((point) => point.time >= time - historyDuration && point.time <= time);
  const previous = samples.at(-1);
  if (!previous || time - previous.time >= 1000 || Object.keys(reading).some((field) => previous[field] !== reading[field])) {
    samples.push({ ...reading, time });
  }
  samples = samples.slice(-600);
  try {
    sessionStorage.setItem(key, JSON.stringify(samples));
  } catch {
    // The in-memory chart still works when browser storage is unavailable.
  }
  scheduleDraw();
}

if (panel) {
  panel.hidden = false;
  const resize = new ResizeObserver(scheduleDraw);
  for (const plot of panel.querySelectorAll(".hpa-plot")) resize.observe(plot);
  document.addEventListener("kubelab-status-updated", recordStatus);
  recordStatus();
  scheduleDraw();
}
