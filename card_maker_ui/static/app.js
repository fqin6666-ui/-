const $ = (id) => document.getElementById(id);

const APP_EDITION = "high-accuracy-1";
const STORAGE_PREFIX = "cardMaker.highAccuracy";
const THEME_KEY = `${STORAGE_PREFIX}.theme`;
const DEFAULT_THEME = "midnight";
const SIMILARITY_PRESETS_KEY = `${STORAGE_PREFIX}.similarityPresets`;
const CONFIG_HISTORY_KEY = `${STORAGE_PREFIX}.configHistory`;
const CACHED_ROOTS_KEY = `${STORAGE_PREFIX}.cachedTemplateRoots`;
const DEFAULT_SIMILARITY_PRESET = {
  name: "默认 45/55/0",
  full: 45,
  border: 55,
  center: 0,
};

const state = {
  rows: [],
  selectedRows: new Set(),
  currentOutputDir: "",
  activeJob: null,
  history: [],
  selectedHistoryIds: new Set(),
  results: null,
  view: "home",
  parseTimer: null,
  cacheTimer: null,
  configHistoryTimer: null,
  configHistory: [],
  applyingConfigHistory: false,
  lastParsedKey: "",
  cachedTemplateRoots: new Set(),
  logLines: [],
  lastJobLogLength: 0,
  lastJobMessage: "",
  lastLiveResultKey: "",
  historyTimer: null,
  outputUsageTimer: null,
  outputUsageDebounce: null,
  cacheStorageTimer: null,
  cacheWarmupJob: null,
  cacheWarmupKey: "",
  similarityPresets: [],
};

function log(line) {
  if (!line) return;
  if (state.logLines[state.logLines.length - 1] === line) return;
  const box = $("log");
  const time = new Date().toLocaleTimeString();
  state.logLines.push(`[${time}] ${line}`);
  state.logLines = state.logLines.slice(-240);
  box.textContent = state.logLines.join("\n");
  box.scrollTop = box.scrollHeight;
}

function setServerStatus(text, mode = "done") {
  const pill = $("serverStatus");
  if (!pill) return;
  pill.textContent = text;
  pill.className = `status-pill ${mode || ""}`.trim();
}

function setWorkflow(active = "config", done = []) {
  document.querySelectorAll(".workflow-step").forEach((step) => {
    const key = step.dataset.step;
    step.classList.toggle("active", key === active);
    step.classList.toggle("done", done.includes(key));
  });
}

function updateHomeStats() {
  const total = state.history.length;
  const done = state.history.filter((item) => item.status === "done").length;
  const running = state.history.filter((item) => item.status === "running").length;
  if ($("homeTotalTasks")) $("homeTotalTasks").textContent = total;
  if ($("homeDoneTasks")) $("homeDoneTasks").textContent = done;
  if ($("homeRunningTasks")) $("homeRunningTasks").textContent = running;
}

function updateSelectedRowsMeter() {
  if ($("selectedRowsMeter")) $("selectedRowsMeter").textContent = state.selectedRows.size;
}

function applyTheme(theme) {
  const value = theme || DEFAULT_THEME;
  document.body.dataset.theme = value;
  if ($("themeSelect")) $("themeSelect").value = value;
  localStorage.setItem(THEME_KEY, value);
}

function loadTheme() {
  const theme = localStorage.getItem(THEME_KEY) || DEFAULT_THEME;
  applyTheme(theme);
}

function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value < 1024) return `${value} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let size = value / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size >= 10 ? size.toFixed(1) : size.toFixed(2)} ${units[unit]}`;
}

function renderOutputUsage(data = {}) {
  const text = $("outputUsageText");
  const meta = $("outputUsageMeta");
  const bar = $("outputUsageBar");
  if (!text || !meta || !bar) return;
  const bytes = Number(data.bytes || 0);
  const exists = data.exists !== false;
  text.textContent = exists ? `输出占用：${formatBytes(bytes)}` : "输出占用：目录未创建";
  meta.textContent = `文件 ${data.files || 0} 个 · 子目录 ${data.dirs || 0} 个`;
  const limit = 5 * 1024 * 1024 * 1024;
  const width = bytes <= 0 ? 0 : Math.max(5, Math.min(100, (bytes / limit) * 100));
  bar.style.width = `${width}%`;
}

function renderImageCacheUsage(data = {}) {
  const text = $("imageCacheUsageText");
  const meta = $("imageCacheUsageMeta");
  const bar = $("imageCacheUsageBar");
  if (!text || !meta || !bar) return;
  const bytes = Number(data.bytes || 0);
  const exists = data.exists !== false;
  const policy = data.policy || {};
  const prunableBytes = Number(data.prunableBytes || 0);
  const prunableFiles = Number(data.prunableFiles || 0);
  text.textContent = exists ? `图片库缓存：${formatBytes(bytes)}` : "图片库缓存：暂无缓存";
  meta.textContent = `文件 ${data.files || 0} 个 · 可整理 ${prunableFiles} 个 / ${formatBytes(prunableBytes)} · 保留 ${policy.maxAgeDays || 30} 天内或最新 ${policy.maxFiles || 20} 个`;
  const limit = 2 * 1024 * 1024 * 1024;
  const width = bytes <= 0 ? 0 : Math.max(5, Math.min(100, (bytes / limit) * 100));
  bar.style.width = `${width}%`;
}

async function refreshImageCacheUsage(options = {}) {
  try {
    const data = await api("/api/cache/storage");
    renderImageCacheUsage(data);
    return data;
  } catch (err) {
    if (!options.silent) log(err.message);
    return null;
  }
}

async function refreshOutputUsage(options = {}) {
  const dir = $("outputDir")?.value.trim();
  if (!dir) {
    renderOutputUsage({ exists: false, bytes: 0, files: 0, dirs: 0 });
    return null;
  }
  try {
    const data = await api(`/api/output/status?outputDir=${encodeURIComponent(dir)}`);
    renderOutputUsage(data);
    return data;
  } catch (err) {
    if (!options.silent) log(err.message);
    return null;
  }
}

function scheduleOutputUsageCheck() {
  clearTimeout(state.outputUsageDebounce);
  state.outputUsageDebounce = setTimeout(() => refreshOutputUsage({ silent: true }), 500);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "请求失败");
  return data;
}

function normalizeSaveNameExt(value) {
  const ext = String(value || "jpg").trim().replace(/^\.+/, "").toLowerCase();
  return ext === "png" ? "png" : "jpg";
}

function saveNameExt() {
  return normalizeSaveNameExt($("saveNameExt")?.value || "jpg");
}

function saveFileNameForResult(item, side) {
  const orderNo = String(item?.orderNo || "").trim() || `row${item?.row || ""}`;
  const orderId = String(item?.orderId || "").trim() || "order";
  const sideNo = side === "back" ? "2" : "1";
  return `${orderNo}_${orderId}_${sideNo}.${saveNameExt()}`;
}

function clampWeight(value, fallback = 0) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(0, Math.min(100, Math.round(number)));
}

function readSimilarityWeights() {
  return {
    full: clampWeight($("similarityFull")?.value, DEFAULT_SIMILARITY_PRESET.full),
    border: clampWeight($("similarityBorder")?.value, DEFAULT_SIMILARITY_PRESET.border),
    center: clampWeight($("similarityCenter")?.value, DEFAULT_SIMILARITY_PRESET.center),
  };
}

function setSimilarityWeights(weights = DEFAULT_SIMILARITY_PRESET) {
  if ($("similarityFull")) $("similarityFull").value = clampWeight(weights.full, DEFAULT_SIMILARITY_PRESET.full);
  if ($("similarityBorder")) $("similarityBorder").value = clampWeight(weights.border, DEFAULT_SIMILARITY_PRESET.border);
  if ($("similarityCenter")) $("similarityCenter").value = clampWeight(weights.center, DEFAULT_SIMILARITY_PRESET.center);
  renderSimilarityTotal();
}

function similarityPresetKey(item) {
  return [item.name, item.full, item.border, item.center].map((value) => String(value ?? "").trim()).join("|");
}

function similarityPresetLabel(item) {
  return `${item.name || "未命名"}（${item.full}/${item.border}/${item.center}）`;
}

function loadSimilarityPresets() {
  try {
    const items = JSON.parse(localStorage.getItem(SIMILARITY_PRESETS_KEY) || "[]");
    state.similarityPresets = Array.isArray(items) ? items.slice(-20) : [];
  } catch {
    state.similarityPresets = [];
  }
}

function persistSimilarityPresets() {
  localStorage.setItem(SIMILARITY_PRESETS_KEY, JSON.stringify(state.similarityPresets.slice(-20)));
}

function renderSimilarityPresets() {
  const select = $("similarityPreset");
  if (!select) return;
  select.innerHTML = "";
  const defaults = [{ ...DEFAULT_SIMILARITY_PRESET, builtin: true }, ...state.similarityPresets];
  defaults.forEach((item, index) => {
    const option = document.createElement("option");
    option.value = index === 0 ? "default" : String(index - 1);
    option.textContent = similarityPresetLabel(item);
    select.appendChild(option);
  });
}

function renderSimilarityTotal() {
  const total = $("similarityTotal");
  if (!total) return;
  const weights = readSimilarityWeights();
  const sum = weights.full + weights.border + weights.center;
  total.textContent = `合计 ${sum}，运行时自动归一化`;
  total.classList.toggle("warn", sum <= 0);
}

function saveSimilarityPreset() {
  const weights = readSimilarityWeights();
  const name = ($("similarityPresetName")?.value || "").trim() || `方案 ${weights.full}/${weights.border}/${weights.center}`;
  const item = { name, ...weights, savedAt: Date.now() };
  state.similarityPresets = state.similarityPresets.filter((old) => similarityPresetKey(old) !== similarityPresetKey(item));
  state.similarityPresets.push(item);
  state.similarityPresets = state.similarityPresets.slice(-20);
  persistSimilarityPresets();
  renderSimilarityPresets();
  if ($("similarityPreset")) $("similarityPreset").value = String(state.similarityPresets.length - 1);
  log(`已保存相似度方案：${similarityPresetLabel(item)}`);
}

function deleteSimilarityPreset() {
  const select = $("similarityPreset");
  if (!select || select.value === "default") return;
  const index = Number(select.value);
  if (!Number.isInteger(index) || !state.similarityPresets[index]) return;
  const [removed] = state.similarityPresets.splice(index, 1);
  persistSimilarityPresets();
  renderSimilarityPresets();
  setSimilarityWeights(DEFAULT_SIMILARITY_PRESET);
  log(`已删除相似度方案：${removed.name || ""}`);
}

async function copyTextToClipboard(text) {
  const value = String(text || "").trim();
  if (!value) throw new Error("没有可复制的名称");
  if (navigator.clipboard?.writeText && window.isSecureContext) {
    await navigator.clipboard.writeText(value);
    return;
  }
  const area = document.createElement("textarea");
  area.value = value;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.left = "-9999px";
  document.body.appendChild(area);
  area.select();
  try {
    document.execCommand("copy");
  } finally {
    area.remove();
  }
}

async function copySaveFileName(fileName, options = {}) {
  await copyTextToClipboard(fileName);
  if (!options.silent) log(`已复制保存名称：${fileName}`);
}

function config() {
  return {
    clientEdition: APP_EDITION,
    title: $("taskTitle").value.trim(),
    workbook: $("workbook").value.trim(),
    templateRoot: $("templateRoot").value.trim(),
    excludePaths: $("excludePaths").value.trim(),
    psdTemplate: $("psdTemplate").value.trim(),
    outputDir: $("outputDir").value.trim(),
    saveNameExt: saveNameExt(),
    similarityWeights: readSimilarityWeights(),
    startRow: Number($("startRow").value || 2),
    endRow: Number($("endRow").value || 0),
    globalFallback: $("globalFallback").checked,
    highAccuracyMatch: $("highAccuracyMatch")?.checked !== false,
    refreshCache: $("refreshCache").checked,
  };
}

function configHistoryKey(item) {
  return [
    item.title,
    item.workbook,
    item.templateRoot,
    item.excludePaths,
    item.psdTemplate,
    item.saveNameExt,
    item.similarityWeights?.full,
    item.similarityWeights?.border,
    item.similarityWeights?.center,
    item.startRow,
    item.endRow,
  ].map((value) => String(value ?? "").trim()).join("\n");
}

function configHistoryLabel(item) {
  const title = String(item.title || "").trim();
  const workbook = String(item.workbook || "").split(/[\\/]/).pop();
  const date = item.savedAt ? new Date(item.savedAt).toLocaleString() : "";
  return [title || workbook || "未命名配置", date].filter(Boolean).join(" · ");
}

function loadConfigHistory() {
  try {
    const items = JSON.parse(localStorage.getItem(CONFIG_HISTORY_KEY) || "[]");
    state.configHistory = Array.isArray(items) ? items.slice(-10) : [];
  } catch {
    state.configHistory = [];
  }
}

function persistConfigHistory() {
  localStorage.setItem(CONFIG_HISTORY_KEY, JSON.stringify(state.configHistory.slice(-10)));
}

function renderConfigHistory() {
  const select = $("configHistory");
  if (!select) return;
  select.innerHTML = `<option value="">最近配置</option>`;
  [...state.configHistory].reverse().forEach((item, index) => {
    const option = document.createElement("option");
    option.value = String(state.configHistory.length - 1 - index);
    option.textContent = configHistoryLabel(item);
    select.appendChild(option);
  });
}

function applyConfigSnapshot(item) {
  if (!item) return;
  state.applyingConfigHistory = true;
  $("taskTitle").value = item.title || "";
  $("workbook").value = item.workbook || "";
  $("templateRoot").value = item.templateRoot || "";
  $("excludePaths").value = item.excludePaths || "";
  $("psdTemplate").value = item.psdTemplate || "";
  $("outputDir").value = item.outputDir || "";
  if ($("saveNameExt")) $("saveNameExt").value = normalizeSaveNameExt(item.saveNameExt || "jpg");
  setSimilarityWeights(item.similarityWeights || DEFAULT_SIMILARITY_PRESET);
  $("startRow").value = item.startRow || 2;
  $("endRow").value = item.endRow || 0;
  $("globalFallback").checked = item.globalFallback !== false;
  if ($("highAccuracyMatch")) $("highAccuracyMatch").checked = item.highAccuracyMatch !== false;
  $("refreshCache").checked = Boolean(item.refreshCache);
  state.lastParsedKey = "";
  updateCacheState();
  scheduleCacheStatusCheck();
  scheduleParse("自动解析表格");
  scheduleOutputUsageCheck();
  state.applyingConfigHistory = false;
}

function saveConfigSnapshotNow() {
  if (state.applyingConfigHistory) return;
  const item = { ...config(), savedAt: Date.now() };
  if (!item.workbook && !item.templateRoot && !item.psdTemplate && !item.title) return;
  const key = configHistoryKey(item);
  state.configHistory = state.configHistory.filter((old) => configHistoryKey(old) !== key);
  state.configHistory.push(item);
  state.configHistory = state.configHistory.slice(-10);
  persistConfigHistory();
  renderConfigHistory();
}

function scheduleConfigHistorySave() {
  clearTimeout(state.configHistoryTimer);
  state.configHistoryTimer = setTimeout(saveConfigSnapshotNow, 500);
}

function setBrowserView(view, replace = false) {
  const url = view === "workspace" ? "#workspace" : "#home";
  const payload = { view };
  if (replace) window.history.replaceState(payload, "", url);
  else if (!window.history.state || window.history.state.view !== view) window.history.pushState(payload, "", url);
}

function showHome(options = {}) {
  state.view = "home";
  $("homeView").classList.remove("hidden");
  $("workspaceView").classList.add("hidden");
  $("backHomeBtn").classList.add("hidden");
  setServerStatus("已连接", "done");
  updateHomeStats();
  if (!options.fromPop) setBrowserView("home", Boolean(options.replace));
}

function showWorkspace(options = {}) {
  state.view = "workspace";
  $("homeView").classList.add("hidden");
  $("workspaceView").classList.remove("hidden");
  $("backHomeBtn").classList.remove("hidden");
  updateCacheState();
  updateSelectedRowsMeter();
  refreshOutputUsage({ silent: true });
  setWorkflow(state.rows.length ? "parse" : "config", state.rows.length ? ["config"] : []);
  scheduleParse("自动解析表格");
  if (!options.fromPop) setBrowserView("workspace", Boolean(options.replace));
}

function loadCachedRoots() {
  try {
    const roots = JSON.parse(localStorage.getItem(CACHED_ROOTS_KEY) || "[]");
    state.cachedTemplateRoots = new Set(roots.map(normalizePath).filter(Boolean));
  } catch {
    state.cachedTemplateRoots = new Set();
  }
}

function saveCachedRoots() {
  localStorage.setItem(CACHED_ROOTS_KEY, JSON.stringify([...state.cachedTemplateRoots]));
}

function normalizePath(path) {
  return String(path || "").trim().replaceAll("/", "\\").replace(/\\+$/, "").toLowerCase();
}

function cacheKey() {
  return `${normalizePath($("templateRoot").value)}\n--exclude--\n${normalizePath($("excludePaths").value)}`;
}

function markTemplateRootCached(root) {
  const key = cacheKey();
  if (!key) return;
  state.cachedTemplateRoots.add(key);
  saveCachedRoots();
  updateCacheState();
}

function templateRootCacheReady() {
  const key = cacheKey();
  return key && state.cachedTemplateRoots.has(key) && !$("refreshCache").checked;
}

function updateCacheState() {
  const btn = $("cacheBtn");
  if (!btn) return;
  const ready = templateRootCacheReady();
  btn.disabled = Boolean(ready);
  btn.classList.toggle("cache-ready", Boolean(ready));
  btn.innerHTML = ready
    ? `<span class="ico">✓</span>缓存已就绪`
    : `<span class="ico">◇</span>${$("refreshCache").checked ? "重新解析缓存" : "解析缓存"}`;
}

function scheduleCacheStatusCheck() {
  clearTimeout(state.cacheTimer);
  state.cacheTimer = setTimeout(checkTemplateRootCacheStatus, 450);
}

async function checkTemplateRootCacheStatus() {
  const root = $("templateRoot").value.trim();
  if (!root || $("refreshCache").checked) {
    updateCacheState();
    return;
  }
  try {
    const data = await api("/api/cache/status", {
      method: "POST",
      body: JSON.stringify({ templateRoot: root, excludePaths: $("excludePaths").value.trim() }),
    });
    if (data.exists) {
      markTemplateRootCached(root);
      log(`图片库缓存已就绪：${data.total || 0} 张`);
      setWorkflow("cache", ["config", "parse"]);
    } else {
      updateCacheState();
    }
  } catch {
    updateCacheState();
  }
}

async function warmupTemplateCacheAfterParse() {
  const cfg = config();
  const key = cacheKey();
  if (!cfg.templateRoot || !state.rows.length || $("refreshCache").checked || templateRootCacheReady()) return;
  if (state.cacheWarmupJob || state.cacheWarmupKey === key) return;
  state.cacheWarmupKey = key;
  let warmupJobId = "";
  try {
    log("后台预热图片库缓存");
    const { jobId } = await api("/api/cache", {
      method: "POST",
      body: JSON.stringify({ templateRoot: cfg.templateRoot, excludePaths: cfg.excludePaths, refresh: false }),
    });
    warmupJobId = jobId;
    state.cacheWarmupJob = jobId;
    while (state.cacheWarmupJob === jobId) {
      const job = await api(`/api/jobs/${jobId}`);
      if (job.status === "done") {
        markTemplateRootCached(cfg.templateRoot);
        if (job.result?.storage) renderImageCacheUsage(job.result.storage);
        else refreshImageCacheUsage({ silent: true });
        log(`后台缓存完成：${job.result?.total || 0} 张`);
        break;
      }
      if (job.status === "error") {
        log(job.error || "后台缓存失败");
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 1600));
    }
  } catch (err) {
    log(err.message);
  } finally {
    if (state.cacheWarmupJob === warmupJobId) state.cacheWarmupJob = null;
  }
}

function scheduleParse(reason = "自动解析") {
  clearTimeout(state.parseTimer);
  state.parseTimer = setTimeout(() => parseWorkbook({ reason, silent: true }), 550);
}

async function parseWorkbook({ reason = "解析表格", silent = false } = {}) {
  const cfg = config();
  if (!cfg.workbook) return;
  const key = [cfg.workbook, cfg.startRow, cfg.endRow].join("|");
  if (silent && key === state.lastParsedKey) return;
  try {
    if (!silent) log(reason);
    const data = await api("/api/parse", { method: "POST", body: JSON.stringify(cfg) });
    state.lastParsedKey = key;
    state.rows = data.rows;
    state.selectedRows = new Set(data.rows.filter((row) => row.active).map((row) => row.row));
    renderRows(data.rows);
    if (!state.results || state.results.pendingOnly || state.activeJob) renderParsedOrderPreview();
    warmupTemplateCacheAfterParse();
    setWorkflow("parse", ["config"]);
    log(`${reason}完成：${data.count} 行`);
  } catch (err) {
    if (!silent || state.view === "workspace") log(err.message);
  }
}

function renderRows(rows) {
  const body = $("rowsBody");
  body.innerHTML = "";
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    if (!row.active) tr.className = "empty-row";
    const front = row.front.map(blockSummary).join("\n\n");
    const back = row.back.map(blockSummary).join("\n\n");
    tr.innerHTML = `
      <td><input type="checkbox" data-row="${row.row}" ${state.selectedRows.has(row.row) ? "checked" : ""}></td>
      <td>${row.row}</td>
      <td>${escapeHtml(row.color || "")}</td>
      <td><div>${escapeHtml(row.orderNo || "")}</div><div class="muted">${escapeHtml(row.orderId || "")}</div></td>
      <td><div class="text-lines">${escapeHtml(front || "空")}</div></td>
      <td><div class="text-lines">${escapeHtml(back || "空")}</div></td>
    `;
    body.appendChild(tr);
  });
  body.querySelectorAll("input[type=checkbox]").forEach((input) => {
    input.addEventListener("change", () => {
      const row = Number(input.dataset.row);
      if (input.checked) state.selectedRows.add(row);
      else state.selectedRows.delete(row);
      updateRowCount();
      renderParsedOrderPreview();
    });
  });
  updateRowCount();
}

function selectedPendingItems() {
  const selected = new Set(state.selectedRows);
  return state.rows
    .filter((row) => selected.has(row.row))
    .map((row) => ({
      row: row.row,
      color: row.color,
      orderNo: row.orderNo,
      orderId: row.orderId,
      attrs: row.attrs || {},
      sourcePreview: row.sourcePreview || "",
      sourceFront: row.sourcePreview || "",
      sourceBack: row.sourcePreview || "",
      frontPreview: "",
      backPreview: "",
      frontUsed: "",
      backUsed: "",
      pending: true,
    }))
    .sort((a, b) => a.row - b.row);
}

function mergePendingItems(result = {}) {
  const completed = result.items || [];
  const completedRows = new Set(completed.map((item) => Number(item.row)));
  const pending = selectedPendingItems().filter((item) => !completedRows.has(Number(item.row)));
  return {
    ...result,
    items: [...completed, ...pending].sort((a, b) => Number(a.row || 0) - Number(b.row || 0)),
    completedCount: completed.length,
    pendingRowsCount: pending.length,
  };
}

function renderParsedOrderPreview() {
  if (!state.rows.length) return;
  const items = selectedPendingItems();
  if (!items.length) return;
  state.results = {
    outputDir: state.currentOutputDir,
    items,
    completedCount: 0,
    pendingRowsCount: items.length,
    pendingOnly: true,
  };
  renderResultList();
}

function blockSummary(block) {
  const parts = [block.content || "空"];
  const attrs = [];
  if (block.font) attrs.push(`字体:${block.font}`);
  if (block.color) attrs.push(`颜色:${block.color}`);
  if (block.icon) attrs.push(`图标:${block.icon}`);
  if (block.remark) attrs.push(`备注:${block.remark}`);
  if (attrs.length) parts.push(attrs.join("  "));
  return parts.join("\n");
}

function updateRowCount() {
  $("rowCount").textContent = `${state.rows.length} 行，已选择 ${state.selectedRows.size} 行`;
  updateSelectedRowsMeter();
}

function renderResults(result) {
  state.results = result;
  state.currentOutputDir = result.outputDir || state.currentOutputDir;
  renderResultList();
}

function liveResultKey(result) {
  const items = result?.items || [];
  return items.map((item) => `${item.row}:${item.frontPreview || ""}:${item.backPreview || ""}`).join("|");
}

async function refreshRunningResults(job) {
  const dir = state.currentOutputDir || job?.result?.outputDir || $("outputDir").value.trim();
  const message = job?.message || "正在生成结果";
  if (!dir) {
    renderResultsLoading(message, "Photoshop 正在处理订单行，结果完成后会自动显示");
    return;
  }
  try {
    let result = await api(`/api/results?outputDir=${encodeURIComponent(dir)}`);
    result.outputDir = dir;
    result = mergePendingItems(result);
    const items = result.items || [];
    if (!items.length) {
      renderResultsLoading(message, "Photoshop 正在处理订单行，结果完成后会自动显示");
      return;
    }
    const key = liveResultKey(result);
    if (key !== state.lastLiveResultKey) {
      state.lastLiveResultKey = key;
      renderResults(result);
    }
    const completed = Number(result.completedCount || 0);
    const pending = Number(result.pendingRowsCount || result.pendingCount || 0);
    $("resultCount").textContent = pending > 0
      ? `${completed} 行结果 · ${pending} 行待生成`
      : `${completed || items.length} 行结果`;
    $("pageInfo").textContent = pending > 0
      ? `${message} · 属性先展示，成图完成后自动替换`
      : `${message} · 后续批次完成后会自动增加`;
  } catch (err) {
    renderResultsLoading(message, "正在读取已完成结果，稍后会自动刷新");
  }
}

function renderResultsLoading(message = "正在生成结果", detail = "结果出来后会自动显示在这里") {
  const grid = $("resultsGrid");
  if (grid.querySelector(".result-loading") && $("resultCount").textContent === message && $("pageInfo").textContent === detail) {
    return;
  }
  $("resultCount").textContent = message;
  $("pageInfo").textContent = detail;
  grid.innerHTML = `
    <div class="result-loading" role="status" aria-live="polite">
      <div class="result-loading-head">
        <div>
          <b>${escapeHtml(message)}</b>
          <span>${escapeHtml(detail)}</span>
        </div>
        <i></i>
      </div>
      <div class="result-progress">
        <span></span>
      </div>
    </div>
  `;
}

function renderResultList() {
  const result = state.results;
  const grid = $("resultsGrid");
  if (!result || !result.items) {
    $("resultCount").textContent = "等待作图";
    $("pageInfo").textContent = "";
    grid.innerHTML = `
      <div class="empty-state">
        <div>
          <b>还没有成图结果</b>
          <span>选择订单行并开始作图后，这里会显示预览图和生成结果对比。</span>
        </div>
      </div>
    `;
    return;
  }
  const items = result.items;
  if (!items.length) {
    $("resultCount").textContent = "暂无结果";
    $("pageInfo").textContent = "";
    grid.innerHTML = `
      <div class="empty-state">
        <div>
          <b>这个输出目录还没有成图结果</b>
          <span>开始作图后，结果会自动显示；也可以确认输出目录后再刷新。</span>
        </div>
      </div>
    `;
    return;
  }

  const completed = result.completedCount ?? items.filter((item) => !item.pending).length;
  const pending = result.pendingRowsCount ?? items.filter((item) => item.pending).length;
  $("resultCount").textContent = pending > 0
    ? `${completed} 行结果 · ${pending} 行待生成`
    : `${items.length} 行结果`;
  $("pageInfo").textContent = pending > 0
    ? "表格属性已先展示，图片生成后会自动补上预览和成图"
    : "展开下方结果后，每两个订单一组：正面一行、背面一行，预览和结果并排";
  setWorkflow("make", ["config", "parse", "cache"]);
  grid.innerHTML = `
    <details class="result-dropdown" open>
      <summary class="result-dropdown-summary">
        <span>本次结果</span>
        <small>${completed} 已完成 · ${pending} 待生成 · 点击收起/展开</small>
      </summary>
      <div id="resultItems" class="result-items"></div>
    </details>
  `;
  const wrap = $("resultItems");
  items.forEach((item) => wrap.appendChild(resultCard(item)));
}

function attrValue(attrs, key) {
  return String(attrs?.[key] || "").trim();
}

function slotAttrRows(attrs, slot) {
  return ["内容", "字体", "颜色", "图标", "备注"]
    .map((label) => [label, attrValue(attrs, `${slot}${label}`)])
    .filter(([, value]) => value)
    .map(([label, value]) => previewAttrCopyRow(label, value))
    .join("");
}

function previewAttrCopyRow(label, value) {
  const text = String(value || "").trim();
  const important = String(label || "").includes("备注");
  return `<span class="preview-attr-copy${important ? " preview-attr-important" : ""}" role="button" tabindex="0" title="点击复制" data-copy-value="${escapeHtml(text)}"><b>${escapeHtml(label)}</b><i>${escapeHtml(text)}</i></span>`;
}

function sideAttrGroup(title, attrs, slots) {
  const rows = slots
    .map((slot) => {
      const content = slotAttrRows(attrs, slot);
      return content ? `<div class="preview-attr-slot"><strong>${escapeHtml(slot)}</strong><div>${content}</div></div>` : "";
    })
    .filter(Boolean)
    .join("");
  return rows ? `<section><h4>${escapeHtml(title)}</h4>${rows}</section>` : "";
}

function previewAttrPanel(item = {}) {
  const attrs = item.attrs || {};
  const sideKey = /^(正面|背面)\d+(内容|字体|颜色|图标|备注)$/;
  const baseRows = Object.entries(attrs)
    .filter(([key, value]) => String(value || "").trim() && !sideKey.test(key))
    .map(([key, value]) => previewAttrCopyRow(key, value))
    .join("");
  const front = sideAttrGroup("FRONT 正面", attrs, ["正面1", "正面2"]);
  const back = sideAttrGroup("BACK 背面", attrs, ["背面3", "背面4"]);
  if (!baseRows && !front && !back) return "";
  return `
    ${baseRows ? `<section><h4>订单属性</h4><div class="preview-attr-grid">${baseRows}</div></section>` : ""}
    ${front}
    ${back}
  `;
}

function attachPreviewAttrs(card, item) {
  const preview = card.querySelector(".zoomable-preview");
  if (!preview) return;
  const html = previewAttrPanel(item);
  if (html) preview.dataset.zoomAttrs = html;
  preview.dataset.frontFilename = saveFileNameForResult(item, "front");
  preview.dataset.backFilename = saveFileNameForResult(item, "back");
}

function resultCard(item) {
  const card = document.createElement("article");
  card.className = "result-card";
  if (item.pending) card.classList.add("pending-card");
  const attrs = item.attrs || {};
  const attrText = Object.entries(attrs)
    .filter(([, value]) => String(value || "").trim())
    .map(([key, value]) => `${key}: ${value}`)
    .join("\n");
  const overlay = resultOverlay(attrs, item);
  card.innerHTML = `
    <header class="result-title">
      <span>第 ${item.row} 行 · ${escapeHtml(item.color || "")}</span>
      <span class="summary-meta">${escapeHtml(attrs["业务员"] || "未填业务员")} · ${escapeHtml(item.orderNo || item.orderId || "无订单号")}</span>
      ${scoreBadge(item.frontScore, item.backScore)}
      ${item.pending ? `<span class="match-chip mid">待生成</span>` : ""}
      <span class="info-chip">属性
        <span class="tooltip">${escapeHtml(attrText || "无其他属性")}</span>
      </span>
    </header>
    <div class="paired-compare">
      ${previewBlock("预览图", "表格原图", item.sourcePreview)}
      ${outputBlock("结果", "正面", item.frontPreview, item.frontUsed, item.frontImage, item.frontScore, overlay, item, "front", item.pending)}
      ${outputBlock("结果", "背面", item.backPreview, item.backUsed, item.backImage, item.backScore, overlay, item, "back", item.pending)}
    </div>
    <div class="meta">
      业务员：${escapeHtml(attrs["业务员"] || "空")}　
      品名：${escapeHtml(attrs["品名"] || "空")}　
      规格：${escapeHtml(attrs["规格"] || "空")}　
      数量：${escapeHtml(attrs["数量"] || "空")}<br>
      订单：${escapeHtml(item.orderNo || "")} / ${escapeHtml(item.orderId || "")}
    </div>
  `;
  attachPreviewAttrs(card, item);
  card.querySelectorAll(".image-stage[data-row]").forEach((target) => {
    target.addEventListener("click", () => openResultInPhotoshop(target));
    target.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      openResultInPhotoshop(target);
    });
  });
  return card;
}

function resultOverlay(attrs, item) {
  const owner = attrs["业务员"] || "未填业务员";
  const product = attrs["品名"] || item.color || "";
  const order = item.orderNo || item.orderId || "";
  return [owner, product, order].filter(Boolean).join(" · ");
}

function previewBlock(type, label, sourceUrl) {
  return `
    <figure class="side-figure preview-figure">
      <figcaption><span>${type}</span><span>${label}</span></figcaption>
      ${sourceUrl ? `<img class="zoomable-preview" src="${sourceUrl}" alt="${label} 原预览" data-zoom-src="${escapeHtml(sourceUrl)}" data-zoom-title="${escapeHtml(`${type} · ${label}`)}">` : `<div class="missing-img">无预览</div>`}
    </figure>
  `;
}

function closePreviewZoom() {
  document.querySelector(".preview-zoom")?.remove();
}

async function copyPreviewAttrValue(target) {
  const value = target?.dataset?.copyValue || "";
  await copyTextToClipboard(value);
  target.classList.add("copied");
  setTimeout(() => target.classList.remove("copied"), 900);
  log(`已复制字段：${value}`);
}

function bindPreviewZoom() {
  document.addEventListener("click", async (event) => {
    const copyTarget = event.target.closest?.(".preview-attr-copy");
    if (copyTarget) {
      event.preventDefault();
      event.stopPropagation();
      try {
        await copyPreviewAttrValue(copyTarget);
      } catch (err) {
        log(err.message);
      }
      return;
    }
    const fileNameTarget = event.target.closest?.(".preview-save-name-btn[data-filename]");
    if (fileNameTarget) {
      event.preventDefault();
      event.stopPropagation();
      try {
        await copySaveFileName(fileNameTarget.dataset.filename);
      } catch (err) {
        log(err.message);
      }
      return;
    }
    const img = event.target.closest?.(".zoomable-preview");
    if (img) {
      openPreviewZoomFromImage(img);
      return;
    }
    const nav = event.target.closest?.("[data-preview-zoom-nav]");
    if (nav) {
      event.preventDefault();
      event.stopPropagation();
      navigatePreviewZoom(Number(nav.dataset.previewZoomNav || 0));
      return;
    }
    if (event.target.classList?.contains("preview-zoom") || event.target.closest?.(".preview-zoom-close")) {
      closePreviewZoom();
    }
  });
  document.addEventListener("keydown", (event) => {
    const modal = document.querySelector(".preview-zoom");
    if (!modal) return;
    const copyTarget = event.target.closest?.(".preview-attr-copy");
    if (copyTarget && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      copyPreviewAttrValue(copyTarget).catch((err) => log(err.message));
      return;
    }
    if (event.key === "Escape") {
      closePreviewZoom();
      return;
    }
    if (["ArrowLeft", "ArrowUp", "PageUp"].includes(event.key)) {
      event.preventDefault();
      navigatePreviewZoom(-1);
    }
    if (["ArrowRight", "ArrowDown", "PageDown"].includes(event.key)) {
      event.preventDefault();
      navigatePreviewZoom(1);
    }
  });
}

function previewZoomItems() {
  return [...document.querySelectorAll(".zoomable-preview")]
    .map((img) => ({
      src: img.dataset.zoomSrc || img.src,
      attrsHtml: img.dataset.zoomAttrs || "",
      frontFilename: img.dataset.frontFilename || "",
      backFilename: img.dataset.backFilename || "",
      title: img.dataset.zoomTitle || img.alt || "预览图",
    }))
    .filter((item) => item.src);
}

function openPreviewZoomFromImage(img) {
  const src = img.dataset.zoomSrc || img.src;
  const items = previewZoomItems();
  const index = Math.max(0, items.findIndex((item) => item.src === src));
  showPreviewZoom(index, items);
}

function showPreviewZoom(index, items = previewZoomItems()) {
  if (!items.length) return;
  const count = items.length;
  const safeIndex = ((Number(index) || 0) % count + count) % count;
  const item = items[safeIndex];
  let modal = document.querySelector(".preview-zoom");
  if (!modal) {
    modal = document.createElement("div");
    modal.className = "preview-zoom";
    document.body.appendChild(modal);
  }
  modal.dataset.index = String(safeIndex);
  modal.innerHTML = `
    <div class="preview-zoom-panel" role="dialog" aria-modal="true" aria-label="${escapeHtml(item.title)}">
      <div class="preview-zoom-head">
        <span>${escapeHtml(item.title)} <small>${safeIndex + 1}/${count}</small></span>
        <div class="preview-zoom-actions">
          ${previewSaveNameButtons(item)}
          <button class="preview-zoom-nav" type="button" data-preview-zoom-nav="-1" aria-label="上一张">上一张</button>
          <button class="preview-zoom-nav" type="button" data-preview-zoom-nav="1" aria-label="下一张">下一张</button>
          <button class="preview-zoom-close" type="button" aria-label="关闭">关闭</button>
        </div>
      </div>
      <div class="preview-zoom-body">
        <img src="${escapeHtml(item.src)}" alt="${escapeHtml(item.title)}">
        ${item.attrsHtml ? `<aside class="preview-zoom-attrs">${item.attrsHtml}</aside>` : ""}
      </div>
    </div>
  `;
}

function previewSaveNameButtons(item) {
  const buttons = [
    ["正面名称", item.frontFilename],
    ["背面名称", item.backFilename],
  ]
    .filter(([, fileName]) => fileName)
    .map(([label, fileName]) => `<button class="preview-save-name-btn" type="button" data-filename="${escapeHtml(fileName)}" title="复制保存名称：${escapeHtml(fileName)}">${label}</button>`)
    .join("");
  return buttons ? `<div class="preview-save-name-actions">${buttons}</div>` : "";
}

function navigatePreviewZoom(delta) {
  const modal = document.querySelector(".preview-zoom");
  const items = previewZoomItems();
  if (!modal || !items.length) return;
  showPreviewZoom(Number(modal.dataset.index || 0) + delta, items);
}

function outputBlock(type, label, outputUrl, used, imageName, score, overlayText, item, side, pending = false) {
  const percent = scorePercent(score);
  const row = item?.row || "";
  const fileName = saveFileNameForResult(item, side);
  return `
    <figure class="side-figure output-figure">
      <figcaption>
        <span>${type} · ${label}</span>
        <span>${escapeHtml(used || "local")} ${matchChip(score)}</span>
      </figcaption>
      ${outputUrl ? `
        <div class="image-stage" role="button" tabindex="0" title="在 Photoshop 中打开第 ${row} 行${label}，并复制 ${escapeHtml(fileName)}" data-row="${row}" data-side="${side}" data-filename="${escapeHtml(fileName)}">
          <img src="${outputUrl}" alt="${label} 生成图">
          <span class="image-tag">${escapeHtml(overlayText || "")}</span>
        </div>
      ` : `<div class="missing-img">${pending ? "等待成图" : "无成图"}</div>`}
      ${score === undefined || score === null || score === "" ? "" : `
        <div class="match-meter">
          <div class="match-meter-track"><div class="match-meter-fill" style="width: ${percent}%"></div></div>
          <small>匹配相似度 ${Math.round(Number(score))}/1000</small>
        </div>
      `}
      <div class="image-name">${escapeHtml(imageName || "")}</div>
    </figure>
  `;
}

function renderHistory(items) {
  state.history = items || [];
  const liveIds = new Set(state.history.map((entry) => String(entry.id || "")).filter(Boolean));
  state.selectedHistoryIds = new Set([...state.selectedHistoryIds].filter((id) => liveIds.has(id)));
  updateHomeStats();
  updateHistoryBatchTools();
  const list = $("historyList");
  list.innerHTML = "";
  if (!state.history.length) {
    list.innerHTML = `<div class="history-empty">暂无历史任务</div>`;
    return;
  }
  state.history.forEach((entry) => {
    const div = document.createElement("div");
    div.className = "history-item";
    const id = String(entry.id || "");
    div.innerHTML = `
      <label class="history-check" title="选择任务">
        <input type="checkbox" data-history-check="${escapeHtml(id)}" ${state.selectedHistoryIds.has(id) ? "checked" : ""}>
      </label>
      <button class="history-main" data-id="${escapeHtml(entry.id || "")}" data-load="${escapeHtml(entry.outputDir || "")}">
        <span class="history-title-line">
          <span>${escapeHtml(entry.title || "未命名任务")}</span>
          <b class="task-status ${taskStatusClass(entry.status)}">${taskStatusText(entry.status)}</b>
        </span>
        <small>${escapeHtml(entry.createdAt || "")} · ${escapeHtml(historyCountText(entry))}</small>
      </button>
      <button class="history-delete" title="删除历史记录" data-id="${escapeHtml(entry.id || "")}">×</button>
    `;
    list.appendChild(div);
  });
  list.querySelectorAll("[data-history-check]").forEach((input) => {
    input.addEventListener("change", () => {
      const id = input.dataset.historyCheck;
      if (!id) return;
      if (input.checked) state.selectedHistoryIds.add(id);
      else state.selectedHistoryIds.delete(id);
      updateHistoryBatchTools();
    });
  });
  list.querySelectorAll("[data-load]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const dir = btn.dataset.load;
      const entry = state.history.find((item) => item.id === btn.dataset.id) || state.history.find((item) => item.outputDir === dir) || {};
      $("taskTitle").value = entry.title || $("taskTitle").value;
      $("workbook").value = entry.workbook || $("workbook").value;
      $("templateRoot").value = entry.templateRoot || $("templateRoot").value;
      $("excludePaths").value = entry.excludePaths || $("excludePaths").value;
      $("psdTemplate").value = entry.psdTemplate || $("psdTemplate").value;
      if ($("saveNameExt")) $("saveNameExt").value = normalizeSaveNameExt(entry.saveNameExt || $("saveNameExt").value || "jpg");
      $("outputDir").value = dir || $("outputDir").value;
      fillRowsFromHistory(entry.rows);
      showWorkspace();
      if (entry.status === "running" && (entry.jobId || entry.id)) {
        state.currentOutputDir = dir || "";
        state.results = null;
        renderResultsLoading("任务正在作图", "正在等待 Photoshop 生成结果，完成后会自动替换这里");
        log(`已打开进行中的任务：${entry.title || entry.id}`);
        setServerStatus("运行中", "running");
        setWorkflow("make", ["config", "parse", "cache"]);
        pollJob(entry.jobId || entry.id).catch((err) => log(err.message));
        return;
      }
      if (dir) await loadResults(dir);
      log(`已打开历史任务：${entry.title || dir}`);
    });
  });
  list.querySelectorAll(".history-delete[data-id]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.id;
      const deleteFiles = $("deleteFilesWithHistory").checked;
      const prompt = deleteFiles
        ? "确定删除这个任务记录，并同时删除对应输出文件吗？"
        : "确定删除这个任务记录吗？输出文件会保留。";
      if (!confirm(prompt)) return;
      const data = await api("/api/history/delete", {
        method: "POST",
        body: JSON.stringify({ id, deleteFiles }),
      });
      renderHistory(data.items);
      log(deleteFiles ? "已删除历史任务和输出文件" : "已删除历史任务，输出文件已保留");
    });
  });
  updateHistoryBatchTools();
}

function updateHistoryBatchTools() {
  const total = state.history.filter((entry) => entry.id).length;
  const selected = state.selectedHistoryIds.size;
  if ($("selectAllHistoryBtn")) $("selectAllHistoryBtn").textContent = selected && selected >= total ? "取消" : "全选";
  if ($("deleteSelectedHistoryBtn")) {
    $("deleteSelectedHistoryBtn").disabled = selected === 0;
    $("deleteSelectedHistoryBtn").textContent = selected ? `删除所选 ${selected}` : "删除所选";
  }
}

function taskStatusText(status) {
  if (status === "running") return "进行中";
  if (status === "interrupted") return "中断";
  if (status === "error") return "失败";
  if (status === "done") return "完成";
  return "记录";
}

function taskStatusClass(status) {
  if (status === "running") return "running";
  if (status === "interrupted") return "interrupted";
  if (status === "error") return "error";
  if (status === "done") return "done";
  return "idle";
}

function historyCountText(entry) {
  const attrText = historyAttrSummary(entry);
  if (entry.status === "running") return [entry.message || "正在处理", attrText].filter(Boolean).join(" · ");
  if (entry.status === "interrupted") return entry.message || "任务已中断";
  if (entry.status === "error") return entry.error || entry.message || "失败";
  return [`${entry.count ?? 0} 行`, attrText].filter(Boolean).join(" · ");
}

function historyAttrSummary(entry) {
  const attrsMap = entry.rowAttrs || {};
  const firstAttrs = Object.values(attrsMap).find((attrs) => attrs && Object.keys(attrs).length) || {};
  const owner = firstAttrs["业务员"] || "";
  const product = firstAttrs["品名"] || "";
  const spec = firstAttrs["规格"] || "";
  return [owner && `业务员:${owner}`, product && `品名:${product}`, spec && `规格:${spec}`].filter(Boolean).join(" ");
}

async function openResultInPhotoshop(target) {
  const fileName = target.dataset.filename || "";
  try {
    await copySaveFileName(fileName, { silent: true });
    log(`已复制保存名称：${fileName}`);
  } catch (err) {
    log(err.message);
  }
  await openInPhotoshop(target.dataset.row, target.dataset.side);
}

async function openInPhotoshop(row, side) {
  try {
    const cfg = config();
    log(`正在切到 Photoshop：第 ${row} 行${side === "front" ? "正面" : "背面"}`);
    const result = await api("/api/photoshop/focus", {
      method: "POST",
      body: JSON.stringify({ psdTemplate: cfg.psdTemplate, row: Number(row), side }),
    });
    log(result.message || "已切到 Photoshop");
  } catch (err) {
    log(err.message);
  }
}

function fillRowsFromHistory(rowsText) {
  const text = String(rowsText || "");
  if (/^\d+-\d+$/.test(text)) {
    const [start, end] = text.split("-");
    $("startRow").value = start;
    $("endRow").value = end;
  }
}

function renderPhotoshopStatus(status) {
  const dot = $("photoshopDot");
  const title = $("photoshopStatusText");
  const detail = $("photoshopDetail");
  dot.className = "dot";
  if (status.ok) {
    const docs = Number(status.documents || 0);
    const templateExists = status.templateExists;
    const templateOpen = status.templateOpen;
    if (templateExists === false) {
      dot.classList.add("warn");
      title.textContent = "已连接，模板不存在";
    } else if (templateExists === true && templateOpen !== true) {
      dot.classList.add("warn");
      title.textContent = "已连接，模板未打开";
    } else {
      dot.classList.add("ok");
      title.textContent = "Photoshop 可用";
      setWorkflow("cache", ["config", "parse"]);
    }
    detail.innerHTML = `
      打开文档：${docs}<br>
      当前文档：${escapeHtml(status.activeName || "无")}<br>
      PSD 模板：${status.templateExists === undefined ? "未填写" : status.templateExists ? "存在" : "不存在"}<br>
      模板状态：${status.templateOpen ? "已打开" : "未打开或未检测"}
    `;
  } else {
    dot.classList.add("bad");
    title.textContent = "未连接 Photoshop";
    detail.textContent = status.error || "Photoshop 未运行，或本机 COM 不可用。";
  }
}

function scoreText(value) {
  if (value === undefined || value === null || value === "") return "";
  return `相似度 ${Math.round(Number(value))}/1000`;
}

function scorePercent(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.max(0, Math.min(100, Math.round(number / 10)));
}

function scoreLevel(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "";
  if (number >= 780) return "high";
  if (number >= 560) return "mid";
  return "low";
}

function matchChip(value) {
  if (value === undefined || value === null || value === "") return "";
  const number = Math.round(Number(value));
  const level = scoreLevel(value);
  return `<span class="match-chip ${level}">相似度 ${number}</span>`;
}

function scoreBadge(front, back) {
  const scores = [front, back].map(Number).filter(Number.isFinite);
  if (!scores.length) return "";
  const avg = Math.round(scores.reduce((sum, value) => sum + value, 0) / scores.length);
  const level = scoreLevel(avg);
  return `<span class="match-chip ${level}">相似度均值 ${avg}</span>`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function pollJob(jobId) {
  state.activeJob = jobId;
  state.lastJobLogLength = 0;
  state.lastJobMessage = "";
  setServerStatus("运行中", "running");
  while (true) {
    const job = await api(`/api/jobs/${jobId}`);
    if (job.kind === "cache") setWorkflow("cache", ["config", "parse"]);
    if (job.kind === "make") setWorkflow("make", ["config", "parse", "cache"]);
    if (job.kind === "make" && job.status === "running") {
      await refreshRunningResults(job);
    }
    setServerStatus(
      job.status === "running" ? "运行中" : job.status === "done" ? "完成" : "失败",
      job.status === "running" ? "running" : job.status === "done" ? "done" : "error"
    );
    if (job.message && job.message !== state.lastJobMessage) {
      state.lastJobMessage = job.message;
      log(job.message);
    }
    if (job.log && job.log.length > state.lastJobLogLength) {
      job.log.slice(state.lastJobLogLength).forEach((line) => log(line));
      state.lastJobLogLength = job.log.length;
    }
    if (job.status === "done") {
      if (job.result && job.kind === "make") {
        renderResults(job.result);
        markTemplateRootCached(config().templateRoot);
        await loadHistory();
        refreshOutputUsage({ silent: true });
      }
      if (job.result && job.kind === "cache") {
        markTemplateRootCached(config().templateRoot);
        if (job.result.storage) renderImageCacheUsage(job.result.storage);
        else refreshImageCacheUsage({ silent: true });
        log(`缓存图片 ${job.result.total || 0} 张，用时 ${job.result.seconds || 0}s`);
      }
      break;
    }
    if (job.status === "error") {
      log(job.error || "任务失败");
      if (job.kind === "make") {
        $("resultCount").textContent = "作图失败";
        $("pageInfo").textContent = "";
        $("resultsGrid").innerHTML = `
          <div class="empty-state">
            <div>
              <b>作图没有完成</b>
              <span>${escapeHtml(job.error || "请查看左侧运行状态后重试。")}</span>
            </div>
          </div>
        `;
      }
      setWorkflow("make", ["config", "parse"]);
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 1200));
  }
  state.activeJob = null;
}

async function loadHistory() {
  const data = await api("/api/history");
  (data.items || []).forEach((entry) => {
    if (entry.templateRoot) {
      const entryCacheKey = `${normalizePath(entry.templateRoot)}\n--exclude--\n${normalizePath(entry.excludePaths || "")}`;
      state.cachedTemplateRoots.add(entryCacheKey);
    }
  });
  saveCachedRoots();
  updateCacheState();
  renderHistory(data.items);
}

async function loadResults(dir) {
  if (!dir) throw new Error("没有输出目录");
  renderResultsLoading("正在刷新结果", "正在读取当前输出目录，不会加载上一个历史任务");
  const result = await api(`/api/results?outputDir=${encodeURIComponent(dir)}`);
  result.outputDir = dir;
  renderResults(result);
  refreshOutputUsage({ silent: true });
}

async function init() {
  loadTheme();
  loadCachedRoots();
  loadConfigHistory();
  loadSimilarityPresets();
  const defaults = await api("/api/defaults");
  if (defaults.edition !== APP_EDITION) throw new Error("当前服务不是高精度匹配版本");
  $("workbook").value = defaults.workbook;
    $("templateRoot").value = defaults.templateRoot;
    $("excludePaths").value = defaults.excludePaths || "";
  $("psdTemplate").value = defaults.psdTemplate || "";
  $("outputDir").value = defaults.outputDir;
  if ($("saveNameExt")) $("saveNameExt").value = normalizeSaveNameExt(defaults.saveNameExt || "jpg");
  setSimilarityWeights(defaults.similarityWeights || DEFAULT_SIMILARITY_PRESET);
  $("startRow").value = defaults.startRow;
  $("endRow").value = defaults.endRow;
  if ($("highAccuracyMatch")) $("highAccuracyMatch").checked = defaults.highAccuracyMatch !== false;
  $("taskTitle").value = taskTitleFromWorkbook(defaults.workbook);
  if (state.configHistory.length) {
    applyConfigSnapshot(state.configHistory[state.configHistory.length - 1]);
  }
  renderConfigHistory();
  renderSimilarityPresets();
  setServerStatus("已连接", "done");
  bindAutoActions();
  bindConfigHistoryActions();
  bindPreviewZoom();
  updateCacheState();
  await loadHistory();
  await checkTemplateRootCacheStatus();
  await refreshOutputUsage({ silent: true });
  await refreshImageCacheUsage({ silent: true });
  if (window.location.hash === "#workspace") showWorkspace({ replace: true });
  else showHome({ replace: true });
  state.historyTimer = setInterval(() => {
    if (state.view === "home") loadHistory().catch(() => {});
  }, 5000);
  state.outputUsageTimer = setInterval(() => {
    if (state.view === "workspace") refreshOutputUsage({ silent: true });
  }, 8000);
  state.cacheStorageTimer = setInterval(() => {
    if (state.view === "workspace") refreshImageCacheUsage({ silent: true });
  }, 30000);
}

async function createDraftTask() {
  const btn = $("homeNewTaskBtn");
  if (btn?.disabled) return;
  if (btn) btn.disabled = true;
  try {
    const defaults = await api("/api/defaults");
    $("taskTitle").value = taskTitleFromWorkbook($("workbook").value.trim()) || `任务 ${new Date().toLocaleString()}`;
    $("outputDir").value = defaults.outputDir;
    state.rows = [];
    state.selectedRows.clear();
    state.currentOutputDir = "";
    state.activeJob = null;
    state.lastJobLogLength = 0;
    state.lastJobMessage = "";
    state.results = null;
    renderRows(state.rows);
    renderResultList();
    refreshOutputUsage({ silent: true });
    setWorkflow("config", []);
    showWorkspace({ replace: true });
    log("已创建新的任务草稿");
  } finally {
    if (btn) btn.disabled = false;
  }
}

$("parseBtn").addEventListener("click", async () => {
  state.lastParsedKey = "";
  await parseWorkbook({ reason: "重新解析表格", silent: false });
});

$("selectActiveBtn").addEventListener("click", () => {
  state.selectedRows = new Set(state.rows.filter((row) => row.active).map((row) => row.row));
  renderRows(state.rows);
});
$("selectActiveBtn").addEventListener("click", (event) => event.stopPropagation());

$("cacheBtn").addEventListener("click", async () => {
  try {
    const cfg = config();
    if (templateRootCacheReady()) {
      log("图片库缓存已就绪，无需重复解析");
      return;
    }
    log("开始解析图片库缓存");
    const { jobId } = await api("/api/cache", {
      method: "POST",
      body: JSON.stringify({ templateRoot: cfg.templateRoot, excludePaths: cfg.excludePaths, refresh: cfg.refreshCache }),
    });
    await pollJob(jobId);
  } catch (err) {
    log(err.message);
  }
});

$("photoshopBtn").addEventListener("click", async () => {
  try {
    log("正在检测 Photoshop");
    const cfg = config();
    const status = await api("/api/photoshop/status", {
      method: "POST",
      body: JSON.stringify({ psdTemplate: cfg.psdTemplate, launch: true }),
    });
    renderPhotoshopStatus(status);
    log(status.ok ? "Photoshop 检测完成" : "Photoshop 未连接");
  } catch (err) {
    log(err.message);
  }
});

$("clearLayersBtn").addEventListener("click", async () => {
  try {
    if (!confirm("确定清理 Photoshop 中由本工具生成的自动图层吗？")) return;
    log("正在清理 Photoshop 自动图层");
    const { jobId } = await api("/api/photoshop/clear-layers", {
      method: "POST",
      body: JSON.stringify({}),
    });
    await pollJob(jobId);
  } catch (err) {
    log(err.message);
  }
});

function setRunButtonsDisabled(disabled) {
  ["runBtn", "runTopBtn"].forEach((id) => {
    const btn = $(id);
    if (!btn) return;
    btn.disabled = disabled;
    btn.classList.toggle("loading", disabled);
  });
}

async function startRun() {
  if (state.activeJob) return;
  setRunButtonsDisabled(true);
  try {
    const cfg = config();
    const rows = [...state.selectedRows].sort((a, b) => a - b);
    if (rows.length) cfg.rows = rows;
    state.results = null;
    state.currentOutputDir = cfg.outputDir;
    state.lastLiveResultKey = "";
    refreshOutputUsage({ silent: true });
    renderParsedOrderPreview();
    if ($("orderRowsPanel")) $("orderRowsPanel").open = false;
    setWorkflow("make", ["config", "parse", "cache"]);
    log(`开始作图：${rows.length ? rows.join(",") : `${cfg.startRow}-${cfg.endRow}`}`);
    const { jobId } = await api("/api/run", { method: "POST", body: JSON.stringify(cfg) });
    setTimeout(() => loadHistory().catch((err) => log(err.message)), 400);
    await pollJob(jobId);
  } catch (err) {
    log(err.message);
  } finally {
    setRunButtonsDisabled(false);
  }
}

$("runBtn").addEventListener("click", () => startRun());
$("runTopBtn").addEventListener("click", () => startRun());

$("refreshResultsBtn").addEventListener("click", async () => {
  try {
    const dir = $("outputDir").value.trim();
    state.currentOutputDir = dir;
    await loadResults(dir);
  } catch (err) {
    log(err.message);
  }
});

$("refreshOutputUsageBtn").addEventListener("click", () => refreshOutputUsage().catch((err) => log(err.message)));
$("refreshImageCacheUsageBtn").addEventListener("click", () => refreshImageCacheUsage().catch((err) => log(err.message)));

$("pruneImageCacheBtn").addEventListener("click", async () => {
  const btn = $("pruneImageCacheBtn");
  btn.disabled = true;
  try {
    const result = await api("/api/cache/clear", {
      method: "POST",
      body: JSON.stringify({ mode: "prune" }),
    });
    renderImageCacheUsage(result.after || {});
    log(`已整理旧缓存：释放 ${formatBytes(result.freedBytes || 0)}`);
  } catch (err) {
    log(err.message);
  } finally {
    btn.disabled = false;
    refreshImageCacheUsage({ silent: true });
  }
});

$("clearImageCacheBtn").addEventListener("click", async () => {
  if (!confirm("确定清空全部图片库缓存吗？\n下次查找图片会重新建立缓存，第一次会慢一些。")) return;
  const btn = $("clearImageCacheBtn");
  btn.disabled = true;
  try {
    const result = await api("/api/cache/clear", {
      method: "POST",
      body: JSON.stringify({ mode: "all" }),
    });
    state.cachedTemplateRoots.clear();
    saveCachedRoots();
    updateCacheState();
    renderImageCacheUsage(result.after || {});
    log(`已清空图片库缓存：释放 ${formatBytes(result.freedBytes || 0)}`);
  } catch (err) {
    log(err.message);
  } finally {
    btn.disabled = false;
    refreshImageCacheUsage({ silent: true });
  }
});

$("clearOutputDirBtn").addEventListener("click", async () => {
  const dir = $("outputDir").value.trim();
  if (!dir) {
    log("没有输出目录");
    return;
  }
  if (!confirm(`确定清空当前输出目录里的文件吗？\n${dir}`)) return;
  const btn = $("clearOutputDirBtn");
  btn.disabled = true;
  try {
    const result = await api("/api/output/clear", {
      method: "POST",
      body: JSON.stringify({ outputDir: dir }),
    });
    state.results = null;
    state.currentOutputDir = dir;
    renderResultList();
    renderOutputUsage(result.after || {});
    log(`已清空输出目录：${formatBytes((result.before || {}).bytes || 0)}`);
  } catch (err) {
    log(err.message);
  } finally {
    btn.disabled = false;
    refreshOutputUsage({ silent: true });
  }
});

$("refreshHistoryBtn").addEventListener("click", () => loadHistory().catch((err) => log(err.message)));
$("selectAllHistoryBtn").addEventListener("click", () => {
  const ids = state.history.map((entry) => String(entry.id || "")).filter(Boolean);
  if (state.selectedHistoryIds.size && state.selectedHistoryIds.size >= ids.length) {
    state.selectedHistoryIds.clear();
  } else {
    state.selectedHistoryIds = new Set(ids);
  }
  renderHistory(state.history);
});
$("deleteSelectedHistoryBtn").addEventListener("click", async () => {
  const ids = [...state.selectedHistoryIds];
  if (!ids.length) return;
  const deleteFiles = $("deleteFilesWithHistory").checked;
  const prompt = deleteFiles
    ? `确定删除选中的 ${ids.length} 个任务记录，并同时删除对应输出文件吗？`
    : `确定删除选中的 ${ids.length} 个任务记录吗？输出文件会保留。`;
  if (!confirm(prompt)) return;
  const btn = $("deleteSelectedHistoryBtn");
  btn.disabled = true;
  try {
    const data = await api("/api/history/delete-batch", {
      method: "POST",
      body: JSON.stringify({ ids, deleteFiles }),
    });
    state.selectedHistoryIds.clear();
    renderHistory(data.items);
    log(deleteFiles ? `已批量删除 ${data.deleted || ids.length} 个任务和输出文件` : `已批量删除 ${data.deleted || ids.length} 个任务，输出文件已保留`);
  } catch (err) {
    log(err.message);
  } finally {
    updateHistoryBatchTools();
  }
});
$("homeNewTaskBtn").addEventListener("click", () => createDraftTask().catch((err) => log(err.message)));
$("backHomeBtn").addEventListener("click", showHome);
$("backHomeSideBtn").addEventListener("click", showHome);

window.addEventListener("popstate", (event) => {
  const view = event.state?.view || (window.location.hash === "#workspace" ? "workspace" : "home");
  if (view === "workspace") showWorkspace({ fromPop: true });
  else showHome({ fromPop: true });
});

init().catch((err) => log(err.message));

function taskTitleFromWorkbook(path) {
  const name = String(path || "").split(/[\\/]/).pop() || "";
  const stamp = new Date().toLocaleDateString();
  return name ? `${name} ${stamp}` : "";
}

function bindAutoActions() {
  ["workbook", "startRow", "endRow"].forEach((id) => {
    if (id === "workbook") {
      $(id).addEventListener("input", () => {
        state.lastParsedKey = "";
        $("taskTitle").value = taskTitleFromWorkbook($(id).value) || $("taskTitle").value;
        scheduleParse("自动解析表格");
      });
    }
    $(id).addEventListener("change", () => {
      state.lastParsedKey = "";
      if (id === "workbook") $("taskTitle").value = taskTitleFromWorkbook($(id).value) || $("taskTitle").value;
      scheduleParse("自动解析表格");
    });
    $(id).addEventListener("blur", () => scheduleParse("自动解析表格"));
  });
  $("templateRoot").addEventListener("input", () => {
    updateCacheState();
    scheduleCacheStatusCheck();
  });
  $("templateRoot").addEventListener("change", () => {
    updateCacheState();
    scheduleCacheStatusCheck();
  });
  $("excludePaths").addEventListener("input", () => {
    updateCacheState();
    scheduleCacheStatusCheck();
  });
  $("excludePaths").addEventListener("change", () => {
    updateCacheState();
    scheduleCacheStatusCheck();
  });
  $("refreshCache").addEventListener("change", () => {
    updateCacheState();
    scheduleCacheStatusCheck();
  });
  $("outputDir").addEventListener("input", () => {
    if (state.activeJob) return;
    state.currentOutputDir = "";
    state.results = null;
    renderResultList();
    scheduleOutputUsageCheck();
  });
  $("saveNameExt")?.addEventListener("change", () => renderResultList());
}

function bindConfigHistoryActions() {
  const saveIds = [
    "taskTitle",
    "workbook",
    "templateRoot",
    "excludePaths",
    "psdTemplate",
    "outputDir",
    "saveNameExt",
    "similarityFull",
    "similarityBorder",
    "similarityCenter",
    "startRow",
    "endRow",
  ];
  saveIds.forEach((id) => {
    $(id).addEventListener("input", scheduleConfigHistorySave);
    $(id).addEventListener("change", scheduleConfigHistorySave);
    $(id).addEventListener("blur", scheduleConfigHistorySave);
  });
  ["globalFallback", "highAccuracyMatch", "refreshCache"].forEach((id) => {
    $(id).addEventListener("change", scheduleConfigHistorySave);
  });
  ["parseBtn", "cacheBtn", "photoshopBtn", "runBtn", "runTopBtn", "homeNewTaskBtn"].forEach((id) => {
    $(id).addEventListener("click", saveConfigSnapshotNow);
  });
  $("configHistory").addEventListener("change", () => {
    if ($("configHistory").value === "") return;
    const index = Number($("configHistory").value);
    if (Number.isNaN(index)) return;
    applyConfigSnapshot(state.configHistory[index]);
  });
  $("themeSelect").addEventListener("change", () => applyTheme($("themeSelect").value));
  ["similarityFull", "similarityBorder", "similarityCenter"].forEach((id) => {
    $(id)?.addEventListener("input", renderSimilarityTotal);
    $(id)?.addEventListener("change", () => {
      renderSimilarityTotal();
      scheduleConfigHistorySave();
    });
  });
  $("similarityPreset")?.addEventListener("change", () => {
    const value = $("similarityPreset").value;
    if (value === "default") setSimilarityWeights(DEFAULT_SIMILARITY_PRESET);
    else setSimilarityWeights(state.similarityPresets[Number(value)] || DEFAULT_SIMILARITY_PRESET);
    scheduleConfigHistorySave();
  });
  $("saveSimilarityPresetBtn")?.addEventListener("click", saveSimilarityPreset);
  $("deleteSimilarityPresetBtn")?.addEventListener("click", deleteSimilarityPreset);
}
