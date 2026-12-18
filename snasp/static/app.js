"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
const TRACK_COLORS = ["#7396df", "#66a89a", "#aa8ac4", "#d19a67", "#6d9fbe", "#c48591", "#8e9b68"];
const app = {
  defaults: {},
  catalogs: [],
  session: null,
  pollTimer: null,
  refreshing: false,
  gesture: null,
  zoomGesture: null,
  toastTimer: null,
  view: { sessionId: null, relative: true, scale: "linear", xmin: 0, xmax: 1, ymin: 0, ymax: 1, custom: false },
  geometry: null,
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const request = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, request);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `请求失败 (${response.status})`);
  return data;
}

function toast(message, error = false, duration = 4200) {
  clearTimeout(app.toastTimer);
  const element = $("toast");
  element.textContent = message;
  element.classList.toggle("error", error);
  element.classList.remove("hidden");
  app.toastTimer = setTimeout(() => element.classList.add("hidden"), duration);
}

function svgElement(tag, attributes = {}, text = null) {
  const element = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value !== null && value !== undefined) element.setAttribute(key, String(value));
  }
  if (text !== null) element.textContent = text;
  return element;
}

function attachTooltip(element, text) {
  element.addEventListener("mouseenter", (event) => {
    if (app.gesture) return;
    const tooltip = $("tooltip");
    tooltip.textContent = typeof text === "function" ? text() : text;
    tooltip.classList.remove("hidden");
    positionTooltip(event);
  });
  element.addEventListener("mousemove", positionTooltip);
  element.addEventListener("mouseleave", () => $("tooltip").classList.add("hidden"));
}

function positionTooltip(event) {
  const tooltip = $("tooltip");
  if (tooltip.classList.contains("hidden")) return;
  const padding = 14;
  const rect = tooltip.getBoundingClientRect();
  let left = event.clientX + padding;
  let top = event.clientY + padding;
  if (left + rect.width > window.innerWidth - 8) left = event.clientX - rect.width - padding;
  if (top + rect.height > window.innerHeight - 8) top = event.clientY - rect.height - padding;
  tooltip.style.left = `${Math.max(8, left)}px`;
  tooltip.style.top = `${Math.max(8, top)}px`;
}

async function initialize() {
  try {
    const data = await api("/api/defaults");
    app.defaults = data.values;
    app.catalogs = data.catalogs;
    populateCatalogs();
    populateForm();
  } catch (error) {
    toast(`无法读取默认配置：${error.message}`, true, 8000);
  }

  $("configForm").addEventListener("submit", startSession);
  $("addTrackButton").addEventListener("click", addTrack);
  $("uniformGroupButton").addEventListener("click", uniformGrouping);
  $("relativeTime").addEventListener("change", changeTimeMode);
  $("timeScale").addEventListener("change", () => {
    app.view.scale = $("timeScale").value;
    resetView();
    renderCharts();
  });
  $("applyRange").addEventListener("click", applyRange);
  $("resetRange").addEventListener("click", () => { resetView(); renderCharts(); });
  $("stackButton").addEventListener("click", generateStacks);
  $("exportButton").addEventListener("click", exportTables);
  for (const id of ["xMin", "xMax", "yMin", "yMax"]) {
    $(id).addEventListener("keydown", (event) => { if (event.key === "Enter") applyRange(); });
  }
  const tracks = $("deviceTracks");
  tracks.addEventListener("pointerdown", beginZoomGesture);
  tracks.addEventListener("pointermove", moveGesture);
  tracks.addEventListener("pointermove", moveZoomGesture);
  tracks.addEventListener("pointerup", endGesture);
  tracks.addEventListener("pointerup", endZoomGesture);
  tracks.addEventListener("pointercancel", cancelGesture);
  tracks.addEventListener("pointercancel", cancelZoomGesture);
  tracks.addEventListener("contextmenu", (event) => event.preventDefault());
  window.addEventListener("resize", debounce(renderCharts, 120));
}

function populateCatalogs() {
  const select = $("catalogSelect");
  select.replaceChildren();
  for (const catalog of app.catalogs) {
    const option = document.createElement("option");
    option.value = catalog;
    option.textContent = catalog === "FILE" ? "本地星表（FILE）" : catalog;
    select.append(option);
  }
}

function populateForm() {
  document.querySelectorAll("[data-config]").forEach((element) => {
    const value = app.defaults[element.dataset.config];
    if (value !== undefined && value !== null) element.value = value;
  });
  if (!$("catalogSelect").value && app.catalogs.length) $("catalogSelect").value = "PS1-DR2";
}

function collectConfiguration() {
  const values = { ...app.defaults };
  document.querySelectorAll("[data-config]").forEach((element) => {
    values[element.dataset.config] = element.value;
  });
  return values;
}

async function startSession(event) {
  event.preventDefault();
  stopPolling();
  app.session = null;
  app.view.sessionId = null;
  $("workspace").classList.add("hidden");
  $("emptyState").classList.add("hidden");
  $("progressPanel").classList.remove("hidden");
  setFormBusy(true);
  $("progressPhase").textContent = "正在创建处理会话";
  $("progressCount").textContent = "";
  $("progressBar").style.width = "0%";
  $("progressError").classList.add("hidden");
  try {
    app.session = await api("/api/sessions", { method: "POST", body: { values: collectConfiguration() } });
    renderState();
    startPolling();
  } catch (error) {
    setFormBusy(false);
    $("progressPhase").textContent = "无法启动处理";
    $("progressError").textContent = error.message;
    $("progressError").classList.remove("hidden");
    toast(error.message, true);
  }
}

function setFormBusy(busy) {
  $("startButton").disabled = busy;
  $("startButton").querySelector(".button-label").textContent = busy ? "正在处理" : "加载图像并开始测光";
  $("startButton").querySelector(".spinner").classList.toggle("hidden", !busy);
  document.querySelectorAll("#configForm input, #configForm select").forEach((element) => { element.disabled = busy; });
}

function startPolling() {
  stopPolling();
  app.pollTimer = setInterval(refreshState, 900);
}

function stopPolling() {
  if (app.pollTimer) clearInterval(app.pollTimer);
  app.pollTimer = null;
}

async function refreshState() {
  if (!app.session || app.refreshing) return;
  app.refreshing = true;
  try {
    const state = await api(`/api/sessions/${app.session.id}`);
    const previousStatus = app.session.status;
    app.session = state;
    renderState(previousStatus);
    const busy = state.status === "queued" || state.status === "running" || state.stack.status === "running";
    if (!busy) stopPolling();
  } catch (error) {
    stopPolling();
    toast(error.message, true);
  } finally {
    app.refreshing = false;
  }
}

function renderState(previousStatus = null) {
  const state = app.session;
  if (!state) return;
  const initialBusy = state.status === "queued" || state.status === "running";
  const stackBusy = state.stack.status === "running";
  setFormBusy(initialBusy || stackBusy);

  const badge = $("sessionBadge");
  badge.className = "session-badge";
  if (state.status === "ready") {
    badge.textContent = stackBusy ? "正在生成 stack-phot" : `${state.images.length} 张图像 · ${state.config.BAND || state.images[0]?.band || ""} 波段`;
    badge.classList.add(stackBusy ? "running" : "ready");
  } else if (state.status === "error") {
    badge.textContent = "处理失败";
    badge.classList.add("error");
  } else {
    badge.textContent = "逐帧测光中";
    badge.classList.add("running");
  }

  const showProgress = state.status !== "ready" || stackBusy || state.stack.status === "error";
  $("progressPanel").classList.toggle("hidden", !showProgress);
  $("progressPhase").textContent = state.phase;
  const progress = stackBusy ? state.stack.progress : state.progress;
  $("progressCount").textContent = progress.total ? `${progress.current} / ${progress.total}` : "";
  const fraction = progress.total ? progress.current / progress.total : 0;
  $("progressBar").style.width = `${Math.max(2, fraction * 100)}%`;
  const error = state.error || state.stack.error;
  $("progressError").textContent = error;
  $("progressError").classList.toggle("hidden", !error);

  const ready = state.status === "ready";
  $("workspace").classList.toggle("hidden", !ready);
  $("emptyState").classList.toggle("hidden", ready || state.status !== "queued" && state.status !== "running" && !state.error);
  if (ready) {
    if (app.view.sessionId !== state.id || previousStatus && previousStatus !== "ready" || !app.view.custom) resetView();
    renderCharts();
    updateActionBar();
  }
}

function updateActionBar() {
  const state = app.session;
  const groupCount = state.groups.length;
  const groupedImages = new Set(state.groups.flatMap((group) => group.image_ids)).size;
  $("groupSummary").textContent = groupCount ? `${groupCount} 个叠加组 · ${groupedImages} 张图像参与叠加` : "尚未建立叠加组";
  const stack = state.stack;
  const summaries = {
    idle: groupCount ? "分组已更新，请生成新的 stack-phot 结果" : "蓝色点会随手动分组实时更新",
    running: `正在处理 ${stack.progress.current} / ${stack.progress.total} 个组`,
    ready: `Stack-phot 已完成 · ${Object.keys(stack.rows).length} 个绿色叠加点`,
    error: `Stack-phot 失败：${stack.error}`,
  };
  $("stackSummary").textContent = summaries[stack.status] || "";
  $("stackButton").disabled = !groupCount || stack.status === "running";
  $("stackButton").textContent = stack.status === "running" ? "正在生成 stack-phot…" : stack.status === "ready" ? "重新生成 stack-phot" : "生成 stack-phot 测光数据";
  $("exportButton").disabled = stack.status === "running";
  $("addTrackButton").disabled = stack.status === "running";
  $("uniformGroupButton").disabled = stack.status === "running";
  $("uniformGroupSize").disabled = stack.status === "running";
}

function imageStart(image) { return app.view.relative ? image.start_rel : image.start_mjd; }
function imageEnd(image) { return app.view.relative ? image.end_rel : image.end_mjd; }
function rowStart(row) { return app.view.relative ? row.time - row.time_err : row.mjd - row.time_err / 86400; }
function rowEnd(row) { return app.view.relative ? row.time + row.time_err : row.mjd + row.time_err / 86400; }
function rowMiddle(row) { return app.view.relative ? row.time : row.mjd; }

function resetView() {
  const state = app.session;
  if (!state || !state.images.length) return;
  app.view.sessionId = state.id;
  app.view.relative = $("relativeTime").checked;
  app.view.scale = app.view.relative ? $("timeScale").value : "linear";
  let values = [];
  for (const image of state.images) values.push(imageStart(image), imageEnd(image));
  values = values.filter(Number.isFinite);
  if (app.view.scale === "log") values = values.filter((value) => value > 0);
  if (!values.length) values = [1, 10];
  let xmin = Math.min(...values);
  let xmax = Math.max(...values);
  if (xmin === xmax) { xmin -= 1; xmax += 1; }
  if (app.view.scale === "log") {
    xmin = Math.max(xmin * 0.98, Number.MIN_VALUE);
    xmax *= 1.02;
  } else {
    const padding = (xmax - xmin) * 0.025;
    xmin -= padding;
    xmax += padding;
  }

  const rows = [
    ...state.images.map((image) => image.row),
    ...state.groups.map((group) => group.row),
    ...Object.values(state.stack.rows || {}),
  ].filter(Boolean);
  let magnitudes = [];
  for (const row of rows) {
    const value = Number(row.flux_density);
    if (!Number.isFinite(value)) continue;
    const error = Number(row.flux_density_err);
    magnitudes.push(value);
    if (Number.isFinite(error)) magnitudes.push(value - error, value + error);
  }
  let ymin = magnitudes.length ? Math.min(...magnitudes) : 15;
  let ymax = magnitudes.length ? Math.max(...magnitudes) : 25;
  const padding = Math.max(0.3, (ymax - ymin) * 0.07);
  ymin -= padding;
  ymax += padding;
  Object.assign(app.view, { xmin, xmax, ymin, ymax, custom: false });
  syncAxisControls();
}

function syncAxisControls() {
  $("relativeTime").checked = app.view.relative;
  $("timeScale").value = app.view.scale;
  $("timeScale").querySelector('option[value="log"]').disabled = !app.view.relative;
  $("timeScale").disabled = !app.view.relative;
  for (const id of ["xMin", "xMax", "yMin", "yMax"]) {
    const key = id.toLowerCase();
    $(id).value = Number(app.view[key]).toPrecision(10).replace(/\.?0+$/, "");
  }
}

function changeTimeMode() {
  app.view.relative = $("relativeTime").checked;
  if (!app.view.relative) {
    app.view.scale = "linear";
    $("timeScale").value = "linear";
  }
  resetView();
  renderCharts();
}

function applyRange() {
  const values = {
    xmin: Number($("xMin").value), xmax: Number($("xMax").value),
    ymin: Number($("yMin").value), ymax: Number($("yMax").value),
  };
  if (!Object.values(values).every(Number.isFinite)) return toast("坐标范围必须为有效数值", true);
  if (values.xmin >= values.xmax || values.ymin >= values.ymax) return toast("坐标最小值必须小于最大值；星等轴会自动反向显示", true);
  if (app.view.scale === "log" && values.xmin <= 0) return toast("对数时间轴的范围必须大于 0", true);
  Object.assign(app.view, values, { custom: true });
  renderCharts();
}

function createXScale(width) {
  const left = 190;
  const right = width - 25;
  const { xmin, xmax, scale } = app.view;
  const transform = (value) => scale === "log" ? Math.log(value) : value;
  const low = transform(xmin);
  const span = transform(xmax) - low;
  const x = (value) => left + (transform(value) - low) / span * (right - left);
  return { left, right, x, width };
}

function niceTicks(min, max, count = 6) {
  if (app.view.scale === "log") {
    const ticks = [];
    const first = Math.floor(Math.log10(min));
    const last = Math.ceil(Math.log10(max));
    for (let power = first; power <= last; power++) {
      for (const factor of [1, 2, 5]) {
        const value = factor * 10 ** power;
        if (value >= min && value <= max) ticks.push(value);
      }
    }
    return ticks.length > 10 ? ticks.filter((_, index) => index % 2 === 0) : ticks;
  }
  const rough = (max - min) / count;
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  const normalized = rough / magnitude;
  const step = (normalized <= 1 ? 1 : normalized <= 2 ? 2 : normalized <= 5 ? 5 : 10) * magnitude;
  const ticks = [];
  for (let value = Math.ceil(min / step) * step; value <= max + step * 1e-8; value += step) ticks.push(value);
  return ticks;
}

function formatTime(value) {
  if (!app.view.relative) return value.toFixed(5);
  const absolute = Math.abs(value);
  if (absolute >= 100000 || absolute > 0 && absolute < 0.01) return value.toExponential(1);
  return Number(value.toFixed(absolute >= 100 ? 0 : absolute >= 1 ? 1 : 3)).toLocaleString("en-US");
}

function drawTimeAxis(svg, geometry, y, includeTitle = true) {
  const { left, right, x } = geometry;
  svg.append(svgElement("line", { x1: left, x2: right, y1: y, y2: y, class: "axis-line" }));
  for (const tick of niceTicks(app.view.xmin, app.view.xmax)) {
    const px = x(tick);
    svg.append(svgElement("line", { x1: px, x2: px, y1: y, y2: y + 5, class: "axis-line" }));
    svg.append(svgElement("text", { x: px, y: y + 19, "text-anchor": "middle", class: "axis-text" }, formatTime(tick)));
  }
  if (includeTitle) {
    const title = app.view.relative ? "相对参考时刻 T0 的时间（s）" : "修正儒略日 MJD（天）";
    svg.append(svgElement("text", { x: (left + right) / 2, y: y + 39, "text-anchor": "middle", class: "axis-title" }, title));
  }
}

function chartWidth(svg) {
  return Math.max(850, Math.round(svg.getBoundingClientRect().width || svg.parentElement.getBoundingClientRect().width || 1000));
}

function renderCharts() {
  if (!app.session || app.session.status !== "ready") return;
  renderTracks();
  renderLightcurve();
}

function renderTracks() {
  const state = app.session;
  const svg = $("deviceTracks");
  const width = chartWidth(svg);
  const rowHeight = 61;
  const top = 24;
  const height = top + state.tracks.length * rowHeight + 53;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.style.height = `${height}px`;
  svg.replaceChildren();
  const geometry = createXScale(width);
  app.geometry = { ...geometry, top, rowHeight, width, height };
  const imagesByTrack = new Map(state.tracks.map((track) => [track.id, []]));
  for (const image of state.images) imagesByTrack.get(image.track_id)?.push(image);
  for (const images of imagesByTrack.values()) images.sort((a, b) => a.start_mjd - b.start_mjd);

  state.tracks.forEach((track, trackIndex) => {
    const y = top + trackIndex * rowHeight;
    const images = imagesByTrack.get(track.id);
    svg.append(svgElement("rect", { x: geometry.left, y, width: geometry.right - geometry.left, height: rowHeight - 5, rx: 6, class: "track-lane", "data-track-lane": track.id }));
    svg.append(svgElement("text", { x: 16, y: y + 18, class: "track-name" }, truncate(track.name, 25)));
    svg.append(svgElement("text", { x: 16, y: y + 33, class: "track-subtitle" }, `${images.length} 张图像 · ${track.id}`));
    const rename = svgElement("text", { x: 16, y: y + 49, class: "track-action" }, "重命名");
    rename.addEventListener("click", () => renameTrack(track));
    const remove = svgElement("text", { x: 62, y: y + 49, class: "track-action" }, "删除");
    remove.addEventListener("click", () => deleteTrack(track));
    svg.append(rename, remove);

    const groups = state.groups.filter((group) => group.track_id === track.id);
    for (const group of groups) {
      const members = group.image_ids.map((id) => state.images[id]).filter(Boolean);
      if (!members.length) continue;
      const start = Math.min(...members.map(imageStart));
      const end = Math.max(...members.map(imageEnd));
      if (end <= app.view.xmin || start >= app.view.xmax || app.view.scale === "log" && start <= 0) continue;
      const x1 = Math.max(geometry.left, geometry.x(start));
      const x2 = Math.min(geometry.right, geometry.x(end));
      const outline = svgElement("rect", {
        x: x1 - 4, y: y + 12, width: Math.max(12, x2 - x1 + 8), height: 35, rx: 6,
        class: "group-outline", "data-group-id": group.id,
      });
      outline.addEventListener("dblclick", (event) => { event.stopPropagation(); removeGroup(group.id); });
      attachTooltip(outline, `叠加组 G${String(group.id).padStart(3, "0")} · ${members.length} 张图像\n双击解除分组`);
      svg.append(outline);
      svg.append(svgElement("text", { x: x1, y: y + 9, class: "group-label" }, `G${String(group.id).padStart(3, "0")} · N=${members.length}`));
    }

    for (const image of images) {
      const start = imageStart(image);
      const end = imageEnd(image);
      if (end < app.view.xmin || start > app.view.xmax || app.view.scale === "log" && start <= 0) continue;
      const x1 = Math.max(geometry.left, geometry.x(start));
      const x2 = Math.min(geometry.right, geometry.x(end));
      const grouped = groups.some((group) => group.image_ids.includes(image.id));
      const rect = svgElement("rect", {
        x: x1, y: y + 18, width: Math.max(4, x2 - x1), height: 23, rx: 3,
        fill: TRACK_COLORS[trackIndex % TRACK_COLORS.length],
        class: `image-segment${grouped ? " grouped" : ""}`,
        "data-image-id": image.id, "data-track-id": track.id,
      });
      rect.addEventListener("pointerdown", (event) => beginGesture(event, image.id, track.id));
      attachTooltip(rect, () => imageTooltip(image));
      svg.append(rect);
    }
  });
  if (app.zoomGesture) {
    const anchorX = geometry.left + app.zoomGesture.ratio * (geometry.right - geometry.left);
    svg.append(svgElement("line", {
      x1: anchorX, x2: anchorX, y1: top, y2: top + state.tracks.length * rowHeight - 5,
      class: "zoom-anchor",
    }));
  }
  drawTimeAxis(svg, geometry, height - 40);
  svg.append(svgElement("text", { x: 16, y: 14, class: "track-subtitle" }, "设备 / 图像操作"));
}

function truncate(text, length) { return text.length > length ? `${text.slice(0, length - 1)}…` : text; }

function imageTooltip(image) {
  return `${image.file}\n${image.telescope || "未知望远镜"} · ${image.instrument || "未知设备"}\n${image.start} → ${image.end}\n曝光 ${formatNumber(image.exposure)} s · ${image.band} 波段`;
}

function formatNumber(value, digits = 4) {
  const number = Number(value);
  return Number.isFinite(number) ? Number(number.toFixed(digits)).toLocaleString("en-US", { maximumFractionDigits: digits }) : "—";
}

function eventPoint(svg, event) {
  const point = svg.createSVGPoint();
  point.x = event.clientX;
  point.y = event.clientY;
  return point.matrixTransform(svg.getScreenCTM().inverse());
}

function zoomCoordinate(value) {
  return app.view.scale === "log" ? Math.log(value) : value;
}

function zoomCoordinateValue(value) {
  return app.view.scale === "log" ? Math.exp(value) : value;
}

function beginZoomGesture(event) {
  if (event.button !== 2 || !app.session || app.session.status !== "ready" || app.gesture) return;
  const point = eventPoint($("deviceTracks"), event);
  const { left, right } = app.geometry;
  if (point.x < left || point.x > right) return;
  event.preventDefault();
  const svg = $("deviceTracks");
  svg.setPointerCapture(event.pointerId);
  const ratio = (point.x - left) / (right - left);
  const low = zoomCoordinate(app.view.xmin);
  const initialSpan = zoomCoordinate(app.view.xmax) - low;
  const minimum = app.view.scale === "log" ? 1e-5 : app.view.relative ? 0.001 : 1e-8;
  app.zoomGesture = {
    pointerId: event.pointerId,
    startX: event.clientX,
    ratio,
    anchor: low + ratio * initialSpan,
    initialSpan,
    minimumSpan: Math.min(initialSpan, minimum),
    maximumSpan: initialSpan * 100,
  };
  svg.classList.add("zooming");
  $("tooltip").classList.add("hidden");
}

function moveZoomGesture(event) {
  const gesture = app.zoomGesture;
  if (!gesture || event.pointerId !== gesture.pointerId) return;
  event.preventDefault();
  const distance = event.clientX - gesture.startX;
  const requestedSpan = gesture.initialSpan * Math.exp(-distance * 0.008);
  const span = Math.max(gesture.minimumSpan, Math.min(gesture.maximumSpan, requestedSpan));
  const minimum = gesture.anchor - gesture.ratio * span;
  app.view.xmin = zoomCoordinateValue(minimum);
  app.view.xmax = zoomCoordinateValue(minimum + span);
  app.view.custom = true;
  syncAxisControls();
  renderCharts();
}

function finishZoomGesture(event) {
  const gesture = app.zoomGesture;
  if (!gesture || event && event.pointerId !== gesture.pointerId) return;
  const svg = $("deviceTracks");
  app.zoomGesture = null;
  svg.classList.remove("zooming");
  if (event && svg.hasPointerCapture(event.pointerId)) svg.releasePointerCapture(event.pointerId);
  renderTracks();
}

function endZoomGesture(event) {
  if (!app.zoomGesture || event.pointerId !== app.zoomGesture.pointerId) return;
  event.preventDefault();
  finishZoomGesture(event);
}

function cancelZoomGesture() {
  finishZoomGesture();
}

function beginGesture(event, imageId, trackId) {
  if (event.button !== 0 || app.session.stack.status === "running") return;
  event.preventDefault();
  $("tooltip").classList.add("hidden");
  const svg = $("deviceTracks");
  svg.setPointerCapture(event.pointerId);
  app.gesture = {
    pointerId: event.pointerId, imageId, trackId, targetTrackId: trackId, targetImageId: imageId,
    startX: event.clientX, startY: event.clientY, mode: null,
  };
}

function moveGesture(event) {
  const gesture = app.gesture;
  if (!gesture || event.pointerId !== gesture.pointerId) return;
  const dx = event.clientX - gesture.startX;
  const dy = event.clientY - gesture.startY;
  if (!gesture.mode && Math.hypot(dx, dy) > 5) {
    gesture.mode = Math.abs(dy) > 12 && Math.abs(dy) > Math.abs(dx) * 1.05 ? "move" : "group";
  }
  if (!gesture.mode) return;
  const point = eventPoint($("deviceTracks"), event);
  if (gesture.mode === "group") {
    const images = app.session.images.filter((image) => image.track_id === gesture.trackId).sort((a, b) => a.start_mjd - b.start_mjd);
    let nearest = images[0];
    let distance = Infinity;
    for (const image of images) {
      const middle = (imageStart(image) + imageEnd(image)) / 2;
      if (app.view.scale === "log" && middle <= 0) continue;
      const current = Math.abs(app.geometry.x(middle) - point.x);
      if (current < distance) { distance = current; nearest = image; }
    }
    if (nearest) gesture.targetImageId = nearest.id;
  } else {
    const index = Math.floor((point.y - app.geometry.top) / app.geometry.rowHeight);
    const track = app.session.tracks[Math.max(0, Math.min(app.session.tracks.length - 1, index))];
    if (track) gesture.targetTrackId = track.id;
  }
  drawGesturePreview();
}

function selectedGestureImages() {
  const gesture = app.gesture;
  const images = app.session.images.filter((image) => image.track_id === gesture.trackId).sort((a, b) => a.start_mjd - b.start_mjd);
  const first = images.findIndex((image) => image.id === gesture.imageId);
  const last = images.findIndex((image) => image.id === gesture.targetImageId);
  if (first < 0 || last < 0) return [];
  return images.slice(Math.min(first, last), Math.max(first, last) + 1);
}

function drawGesturePreview() {
  const svg = $("deviceTracks");
  svg.querySelectorAll(".selection-outline").forEach((element) => element.remove());
  const gesture = app.gesture;
  if (!gesture?.mode) return;
  if (gesture.mode === "group") {
    const selected = selectedGestureImages();
    if (!selected.length) return;
    const start = Math.min(...selected.map(imageStart));
    const end = Math.max(...selected.map(imageEnd));
    const trackIndex = app.session.tracks.findIndex((track) => track.id === gesture.trackId);
    const y = app.geometry.top + trackIndex * app.geometry.rowHeight;
    const x1 = Math.max(app.geometry.left, app.geometry.x(start));
    const x2 = Math.min(app.geometry.right, app.geometry.x(end));
    svg.append(svgElement("rect", { x: x1 - 4, y: y + 12, width: Math.max(12, x2 - x1 + 8), height: 35, rx: 6, class: "selection-outline" }));
  } else {
    const lane = svg.querySelector(`[data-track-lane="${gesture.targetTrackId}"]`);
    if (lane) {
      const outline = svgElement("rect", {
        x: lane.getAttribute("x"), y: lane.getAttribute("y"), width: lane.getAttribute("width"),
        height: lane.getAttribute("height"), rx: 6, class: "selection-outline",
      });
      svg.append(outline);
    }
  }
}

async function endGesture(event) {
  const gesture = app.gesture;
  if (!gesture || event.pointerId !== gesture.pointerId) return;
  const selected = gesture.mode === "group" ? selectedGestureImages() : [];
  app.gesture = null;
  $("deviceTracks").querySelectorAll(".selection-outline").forEach((element) => element.remove());
  try {
    if (gesture.mode === "group" && selected.length >= 2) {
      await api(`/api/sessions/${app.session.id}/groups`, {
        method: "POST", body: { track_id: gesture.trackId, image_ids: selected.map((image) => image.id) },
      });
      toast(`已建立 ${selected.length} 张图像的叠加组`);
      await refreshState();
    } else if (gesture.mode === "move" && gesture.targetTrackId !== gesture.trackId) {
      await api(`/api/sessions/${app.session.id}/images/${gesture.imageId}/move`, {
        method: "POST", body: { track_id: gesture.targetTrackId },
      });
      await refreshState();
    }
  } catch (error) {
    toast(error.message, true);
    await refreshState();
  }
}

function cancelGesture() {
  app.gesture = null;
  $("deviceTracks").querySelectorAll(".selection-outline").forEach((element) => element.remove());
}

async function uniformGrouping() {
  const size = Number($("uniformGroupSize").value);
  if (!Number.isInteger(size) || size < 2) return toast("每组帧数必须是大于等于 2 的整数", true);
  if (app.session.groups.length) {
    const replace = confirm("均匀分组将替换当前所有叠加组，并清除已有 stack-phot 结果。是否继续？");
    if (!replace) return;
  }
  try {
    const summary = await api(`/api/sessions/${app.session.id}/uniform-groups`, {
      method: "POST", body: { size },
    });
    await refreshState();
    toast(`均匀分组完成：${summary.groups} 个组，${summary.grouped_images} 张图像入组，${summary.ungrouped_images} 张余留单帧`);
  } catch (error) {
    toast(error.message, true);
  }
}

async function addTrack() {
  const name = prompt("新设备轨名称：", "自定义设备轨");
  if (name === null) return;
  try {
    await api(`/api/sessions/${app.session.id}/tracks`, { method: "POST", body: { name } });
    await refreshState();
  } catch (error) { toast(error.message, true); }
}

async function renameTrack(track) {
  const name = prompt("设备轨名称：", track.name);
  if (name === null || name === track.name) return;
  try {
    await api(`/api/sessions/${app.session.id}/tracks/${encodeURIComponent(track.id)}`, { method: "PATCH", body: { name } });
    await refreshState();
  } catch (error) { toast(error.message, true); }
}

async function deleteTrack(track) {
  const members = app.session.images.filter((image) => image.track_id === track.id);
  let moveTo = null;
  if (members.length) {
    const targets = app.session.tracks.filter((item) => item.id !== track.id);
    if (!targets.length) return toast("至少需要保留一条设备轨", true);
    const answer = prompt(`该轨有 ${members.length} 张图像。输入接收图像的设备轨 ID 或名称：\n${targets.map((item) => `${item.id} · ${item.name}`).join("\n")}`, targets[0].id);
    if (answer === null) return;
    const target = targets.find((item) => item.id === answer || item.name === answer);
    if (!target) return toast("未找到指定的接收设备轨", true);
    moveTo = target.id;
  }
  if (!confirm(`确定删除设备轨“${track.name}”吗？`)) return;
  try {
    await api(`/api/sessions/${app.session.id}/tracks/${encodeURIComponent(track.id)}`, { method: "DELETE", body: { move_to: moveTo } });
    await refreshState();
  } catch (error) { toast(error.message, true); }
}

async function removeGroup(groupId) {
  try {
    await api(`/api/sessions/${app.session.id}/groups/${groupId}`, { method: "DELETE" });
    toast("叠加组已解除；原 stack-phot 结果需要重新生成");
    await refreshState();
  } catch (error) { toast(error.message, true); }
}

function renderLightcurve() {
  const state = app.session;
  const svg = $("lightcurve");
  const width = chartWidth(svg);
  const height = 490;
  const top = 25;
  const bottom = height - 59;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.replaceChildren();
  const geometry = createXScale(width);
  const { left, right, x } = geometry;
  const y = (value) => top + (value - app.view.ymin) / (app.view.ymax - app.view.ymin) * (bottom - top);
  const yTicks = niceLinearTicks(app.view.ymin, app.view.ymax, 6);
  const xTicks = niceTicks(app.view.xmin, app.view.xmax);

  for (const tick of xTicks) {
    const px = x(tick);
    svg.append(svgElement("line", { x1: px, x2: px, y1: top, y2: bottom, class: "grid-line" }));
  }
  for (const tick of yTicks) {
    const py = y(tick);
    svg.append(svgElement("line", { x1: left, x2: right, y1: py, y2: py, class: "grid-line" }));
    svg.append(svgElement("line", { x1: left - 5, x2: left, y1: py, y2: py, class: "axis-line" }));
    svg.append(svgElement("text", { x: left - 10, y: py + 4, "text-anchor": "end", class: "axis-text" }, tick.toFixed(Math.abs(tick) < 10 ? 2 : 1)));
  }
  svg.append(svgElement("line", { x1: left, x2: left, y1: top, y2: bottom, class: "axis-line" }));
  drawTimeAxis(svg, geometry, bottom);
  const band = state.config.BAND || state.images[0]?.band || "";
  const system = state.images[0]?.row?.mag_system || "AB";
  const yTitle = svgElement("text", { x: 26, y: (top + bottom) / 2, "text-anchor": "middle", class: "axis-title", transform: `rotate(-90 26 ${(top + bottom) / 2})` }, `${band} 波段星等（${system}）`);
  svg.append(yTitle);

  for (const image of state.images) drawPoint(svg, image.row, "single", geometry, y, image.file);
  for (const group of state.groups) drawPoint(svg, group.row, "statistical", geometry, y, `G${String(group.id).padStart(3, "0")} · ${group.image_ids.length} 张图像`);
  if (state.stack.status === "ready") {
    for (const group of state.groups) {
      const row = state.stack.rows[group.id];
      if (row) drawPoint(svg, row, "stacked", geometry, y, `G${String(group.id).padStart(3, "0")} · Stack-phot`);
    }
  }

  const positiveRelative = state.images.filter((image) => image.row?.time > 0).length;
  const excluded = app.view.relative && app.view.scale === "log" ? state.images.length - positiveRelative : 0;
  const t0 = state.t0 ? `T0 = ${state.t0.isot} UTC · MJD ${Number(state.t0.mjd).toFixed(6)}` : "";
  $("axisNote").textContent = `${t0}${excluded ? ` · 对数轴不显示 ${excluded} 个非正相对时刻` : ""} · 输出目录：${state.output_dir}`;
}

function niceLinearTicks(min, max, count) {
  const rough = (max - min) / count;
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  const normalized = rough / magnitude;
  const step = (normalized <= 1 ? 1 : normalized <= 2 ? 2 : normalized <= 5 ? 5 : 10) * magnitude;
  const ticks = [];
  for (let value = Math.ceil(min / step) * step; value <= max + step * 1e-8; value += step) ticks.push(value);
  return ticks;
}

function drawPoint(svg, row, kind, geometry, yScale, label) {
  if (!row) return;
  const magnitude = Number(row.flux_density);
  const middle = rowMiddle(row);
  if (!Number.isFinite(magnitude) || !Number.isFinite(middle) || app.view.scale === "log" && middle <= 0) return;
  if (magnitude < app.view.ymin || magnitude > app.view.ymax || middle < app.view.xmin || middle > app.view.xmax) return;
  const x = geometry.x(middle);
  const y = yScale(magnitude);
  const upper = row.upperlimit === "y";
  const group = svgElement("g", { class: `point point-${kind}` });
  const errorClass = `error-bar error-${kind}`;
  const start = rowStart(row);
  const end = rowEnd(row);
  if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
    if (app.view.scale !== "log" || start > 0) {
      const x1 = Math.max(geometry.left, geometry.x(start));
      const x2 = Math.min(geometry.right, geometry.x(end));
      group.append(svgElement("line", { x1, x2, y1: y, y2: y, class: errorClass }));
      if (!upper) {
        group.append(svgElement("line", { x1, x2: x1, y1: y - 3, y2: y + 3, class: errorClass }));
        group.append(svgElement("line", { x1: x2, x2, y1: y - 3, y2: y + 3, class: errorClass }));
      }
    }
  }
  const magError = Number(row.flux_density_err);
  if (!upper && Number.isFinite(magError) && magError > 0) {
    const y1 = yScale(magnitude - magError);
    const y2 = yScale(magnitude + magError);
    group.append(svgElement("line", { x1: x, x2: x, y1, y2, class: errorClass }));
    group.append(svgElement("line", { x1: x - 3, x2: x + 3, y1, y2: y1, class: errorClass }));
    group.append(svgElement("line", { x1: x - 3, x2: x + 3, y1: y2, y2, class: errorClass }));
  }
  if (upper) {
    group.append(svgElement("path", { d: `M ${x - 5} ${y - 4} L ${x + 5} ${y - 4} L ${x} ${y + 5} Z`, class: `point-${kind}` }));
  } else if (kind === "stacked") {
    group.append(svgElement("rect", { x: x - 4, y: y - 4, width: 8, height: 8, rx: 1, class: "point-stacked" }));
  } else {
    group.append(svgElement("circle", { cx: x, cy: y, r: kind === "single" ? 2.8 : 4.3, class: `point-${kind}` }));
  }
  const hit = svgElement("circle", { cx: x, cy: y, r: 9, class: "point-hit" });
  attachTooltip(hit, () => pointTooltip(row, label));
  group.append(hit);
  svg.append(group);
}

function pointTooltip(row, label) {
  const value = Number(row.flux_density);
  const error = Number(row.flux_density_err);
  const magnitude = Number.isFinite(error) && row.upperlimit !== "y" ? `${formatNumber(value, 4)} ± ${formatNumber(error, 4)} mag` : `${formatNumber(value, 4)} mag${row.upperlimit === "y" ? "（上限）" : ""}`;
  const files = row.input_files ? `\n${row.input_files.split(";").join("\n")}` : "";
  return `${label}\n${magnitude}\nMJD ${Number(row.mjd).toFixed(8)}\nT0 + ${formatNumber(row.time, 3)} ± ${formatNumber(row.time_err, 3)} s\nSNR ${formatNumber(row.snr, 3)} · 曝光 ${formatNumber(row.exposure, 1)} s${files}`;
}

async function generateStacks() {
  if (!app.session?.groups.length) return toast("请先在同一设备轨上横向拖动，建立至少一个叠加组", true);
  try {
    await api(`/api/sessions/${app.session.id}/stacks`, { method: "POST" });
    await refreshState();
    startPolling();
  } catch (error) { toast(error.message, true); }
}

function downloadTable(kind) {
  const anchor = document.createElement("a");
  anchor.href = `/api/sessions/${app.session.id}/export/${kind}`;
  anchor.download = kind === "stack" ? "lightcurve_stacked.csv" : "lightcurve_statistical.csv";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
}

function exportTables() {
  const hasStacks = app.session.stack.status === "ready";
  if (!hasStacks) toast("尚未生成有效的 stack-phot 数据，本次仅导出 statistical 测光表。", false, 5500);
  else toast("正在导出 statistical 和 stack 两个测光表。");
  downloadTable("statistical");
  if (hasStacks) setTimeout(() => downloadTable("stack"), 300);
}

function debounce(callback, delay) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => callback(...args), delay);
  };
}

document.addEventListener("DOMContentLoaded", initialize);
