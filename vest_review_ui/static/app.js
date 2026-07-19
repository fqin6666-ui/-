const $ = (id) => document.getElementById(id);

const state = {
  payload: null,
  orders: [],
  filtered: [],
  selectedRow: null,
  running: false,
};

const partKeys = ["chest", "back", "waist"];

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "请求失败");
  return data;
}

function setStatus(text, mode = "") {
  const el = $("serverStatus");
  el.textContent = text;
  el.className = `status ${mode}`.trim();
}

function logRun(line) {
  const box = $("runLog");
  const time = new Date().toLocaleTimeString();
  box.textContent = `[${time}] ${line}\n` + box.textContent;
}

function setPsStatus(text, mode = "") {
  const el = $("psStatus");
  el.textContent = text;
  el.className = `ps-status ${mode}`.trim();
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function compactPath(path) {
  const text = String(path || "");
  if (text.length <= 42) return text;
  return `${text.slice(0, 18)}...${text.slice(-21)}`;
}

function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(2)} MB`;
}

function orderSearchHaystack(order) {
  const partsText = partKeys.map((key) => {
    const part = order.parts[key] || {};
    return [part.text, part.font, part.color, part.icon, part.note].join(" ");
  }).join(" ");
  return [
    order.excelRow,
    order.sales,
    order.product,
    order.vestColor,
    order.size,
    order.orderSeq,
    order.orderId,
    order.remark,
    order.artRemark,
    partsText,
    (order.riskTags || []).join(" "),
  ].join(" ").toLowerCase();
}

function applyFilters() {
  const keyword = $("searchText").value.trim().toLowerCase();
  const requireRisk = $("filterRisk").checked;
  const requireMissing = $("filterMissingImage").checked;
  const requirePart = {
    chest: $("filterChest").checked,
    back: $("filterBack").checked,
    waist: $("filterWaist").checked,
  };
  state.filtered = state.orders.filter((order) => {
    if (keyword && !orderSearchHaystack(order).includes(keyword)) return false;
    if (requireRisk && !(order.riskTags || []).length) return false;
    if (requireMissing && (order.attachments || []).length) return false;
    for (const key of partKeys) {
      if (requirePart[key] && !(order.activeParts || []).includes(key)) return false;
    }
    return true;
  });
  renderRows();
  renderCards();
}

function renderStats(payload) {
  const stats = payload.stats || {};
  $("statRows").textContent = stats.rowCount || 0;
  $("statQty").textContent = stats.totalQuantity || 0;
  $("statPreviews").textContent = stats.previewCount || 0;
  $("statImages").textContent = stats.attachmentCount || 0;

  const total = Math.max(1, Number(stats.rowCount || 0));
  $("partStats").innerHTML = partKeys.map((key) => {
    const item = stats.partCounts?.[key] || {};
    const pct = Math.round(((item.rowsWithText || 0) / total) * 100);
    return `
      <div class="part-stat ${key}">
        <b>${escapeHtml(item.label || key)}</b>
        <div class="bar"><i style="width:${pct}%"></i></div>
        <span>${item.rowsWithText || 0} 行</span>
      </div>
    `;
  }).join("");

  $("distributions").innerHTML = `
    <b>颜色</b>
    <div class="dist-list">${distributionChips(stats.vestColors)}</div>
    <b>尺寸</b>
    <div class="dist-list">${distributionChips(stats.sizes)}</div>
  `;
}

function distributionChips(items = {}) {
  return Object.entries(items)
    .sort((a, b) => Number(b[1]) - Number(a[1]) || String(a[0]).localeCompare(String(b[0]), "zh-CN"))
    .map(([name, count]) => `<span class="chip">${escapeHtml(name)} ${count}</span>`)
    .join("");
}

function partSummary(order) {
  const labels = { chest: "胸", back: "背", waist: "腰" };
  return partKeys.map((key) => {
    const part = order.parts[key] || {};
    const text = part.text || "";
    const cls = key;
    if (!text && !part.font && !part.color && !part.icon && !part.note) {
      return `<div class="part-line ${cls}"><span class="part-label">${labels[key]}</span><span class="empty">空</span></div>`;
    }
    return `
      <div class="part-line ${cls}">
        <span class="part-label" title="内容${part.slot} · ${escapeHtml(part.placementLabel || "")}">${labels[key]}</span>
        <span class="part-text">${escapeHtml(text || "(无文字)")}</span>
      </div>
    `;
  }).join("");
}

function riskTags(order) {
  const tags = order.riskTags || [];
  if (!tags.length) return `<span class="empty">无</span>`;
  return `<div class="risk-tags">${tags.map((tag) => {
    const strong = tag.includes("无") || tag.includes("去背景") || tag.includes("历史");
    return `<span class="risk ${strong ? "strong" : ""}">${escapeHtml(tag)}</span>`;
  }).join("")}</div>`;
}

function attachmentTags(order) {
  const attachments = order.attachments || [];
  if (!attachments.length) return `<span class="empty">0 张</span>`;
  return `<div class="attachment-tags">${attachments.map((item) => `<span class="chip">${item.index || "?"}: ${formatBytes(item.size)}</span>`).join("")}</div>`;
}

function renderRows() {
  $("rowCount").textContent = `显示 ${state.filtered.length} / ${state.orders.length} 行`;
  $("rowsBody").innerHTML = state.filtered.map((order) => `
    <tr data-row="${order.excelRow}" class="${state.selectedRow === order.excelRow ? "selected" : ""}">
      <td>${order.excelRow}</td>
      <td>
        <div class="order-main">
          <b>${escapeHtml(order.orderSeq)}</b>
          <small>${escapeHtml(order.orderId)}</small>
          <small>${escapeHtml(order.sales)}</small>
        </div>
      </td>
      <td>${escapeHtml(order.vestColor)}<br><small class="empty">${escapeHtml(order.size)} / ${order.quantity} 件</small></td>
      <td><div class="part-lines">${partSummary(order)}</div></td>
      <td>${attachmentTags(order)}</td>
      <td>${riskTags(order)}</td>
    </tr>
  `).join("");
  document.querySelectorAll("#rowsBody tr").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedRow = Number(row.dataset.row);
      renderRows();
      renderCards();
      document.querySelector(".review-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
}

function imageFigure(title, item, emptyText) {
  if (!item?.url) {
    return `<figure><figcaption>${escapeHtml(title)}</figcaption><div class="missing-img">${escapeHtml(emptyText)}</div></figure>`;
  }
  const caption = `${title} ${item.width ? `${item.width}x${item.height}` : ""}`;
  return `
    <figure>
      <figcaption>${escapeHtml(caption)}</figcaption>
      <img src="${item.url}" alt="${escapeHtml(title)}" data-caption="${escapeHtml(caption)}">
    </figure>
  `;
}

function attachmentStrip(order) {
  const attachments = order.attachments || [];
  if (!attachments.length) {
    return `<div class="missing-img">没有匹配到同目录图片</div>`;
  }
  return `
    <div class="attachment-strip">
      ${attachments.map((item) => `
        <div class="attachment">
          <img src="${item.url}" alt="${escapeHtml(item.fileName)}" data-caption="${escapeHtml(item.fileName)}">
          <span title="${escapeHtml(item.fileName)}">${escapeHtml(item.fileName)}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function colorValue(part) {
  if (!part.color && !part.colorHex) return "";
  const swatch = part.colorHex ? `<i style="background:${part.colorHex}"></i>` : "";
  return `<span class="color-swatch">${swatch}${escapeHtml(part.color || part.colorHex)}</span>`;
}

function effectiveColorValue(part) {
  if (!part.effectiveColorHex) return "";
  return `<span class="color-swatch"><i style="background:${part.effectiveColorHex}"></i>${escapeHtml(part.effectiveColorHex)}</span>`;
}

function placementDiagram(order) {
  return `
    <div class="placement-diagram" aria-label="模板位置">
      ${partKeys.map((key) => {
        const part = order.parts[key] || {};
        const active = (order.activeParts || []).includes(key);
        return `
          <div class="placement-zone ${key} ${active ? "active" : ""}">
            <b>${escapeHtml(part.label || key)}</b>
            <span>内容${part.slot} · ${escapeHtml(part.placementLabel || "")}</span>
          </div>
        `;
      }).join("")}
    </div>
  `;
}

function partCard(key, part) {
  const active = part.text || part.font || part.color || part.icon || part.note;
  const box = part.boxLimit || {};
  return `
    <section class="part-card ${key}">
      <h3>${escapeHtml(part.label)} · 内容${part.slot} · ${escapeHtml(part.placementLabel || "")} ${active ? "" : "<span class='empty'>(空)</span>"}</h3>
      <div class="field-grid">
        <b>内容</b><span class="part-text">${escapeHtml(part.text || "") || "<span class='empty'>空</span>"}</span>
        <b>字体</b><span>${escapeHtml(part.font || "") || "<span class='empty'>空</span>"}</span>
        <b>实际字体</b><span>${escapeHtml(part.effectiveFont || "") || "<span class='empty'>空</span>"}</span>
        <b>颜色</b><span>${colorValue(part) || "<span class='empty'>空</span>"}</span>
        <b>实际颜色</b><span>${effectiveColorValue(part) || "<span class='empty'>空</span>"}</span>
        <b>限制框</b><span>${box.maxWidthCm ? `${box.maxWidthCm}cm × ${box.maxHeightCm}cm` : "<span class='empty'>空</span>"}</span>
        <b>图标</b><span>${escapeHtml(part.icon || "") || "<span class='empty'>空</span>"}</span>
        <b>备注</b><span>${escapeHtml(part.note || "") || "<span class='empty'>空</span>"}</span>
      </div>
    </section>
  `;
}

function orderCard(order) {
  const remarks = [order.remark, order.artRemark].filter(Boolean).join("；");
  return `
    <article class="card" data-row="${order.excelRow}">
      <div class="card-head">
        <div class="card-title">
          <b>第 ${order.excelRow} 行 · ${escapeHtml(order.orderSeq)}</b>
          <span>${escapeHtml(order.sales)} · ${escapeHtml(order.orderId)}</span>
        </div>
        <div class="meta-grid">
          <span>${escapeHtml(order.vestColor)}</span>
          <span>${escapeHtml(order.size)}</span>
          <span>${order.quantity} 件</span>
          <span>${escapeHtml(order.product)}</span>
        </div>
      </div>
      <div class="card-body">
        <div class="preview-box">
          ${imageFigure("订单预览图", order.preview, "没有预览图")}
          ${placementDiagram(order)}
          <div>
            <figcaption>同目录图片 ${order.attachments.length} 张</figcaption>
            ${attachmentStrip(order)}
          </div>
        </div>
        <div class="parts-detail">
          ${partKeys.map((key) => partCard(key, order.parts[key])).join("")}
        </div>
      </div>
      ${remarks || order.riskTags.length ? `
        <div class="remarks">
          ${riskTags(order)}
          ${remarks ? `<div style="margin-top:6px">${escapeHtml(remarks)}</div>` : ""}
        </div>
      ` : ""}
    </article>
  `;
}

function renderCards() {
  const items = state.selectedRow
    ? state.filtered.filter((order) => order.excelRow === state.selectedRow)
    : state.filtered;
  $("cardCount").textContent = `显示 ${items.length} 张核对卡片`;
  $("cards").innerHTML = items.length
    ? items.map(orderCard).join("")
    : `<div class="missing-img">没有符合筛选条件的订单</div>`;
  bindImageZoom();
}

function bindImageZoom() {
  document.querySelectorAll(".cards img").forEach((img) => {
    img.addEventListener("click", () => openModal(img.src, img.dataset.caption || img.alt || ""));
  });
}

function openModal(src, caption) {
  $("modalImage").src = src;
  $("modalCaption").textContent = caption;
  $("imageModal").classList.remove("hidden");
}

function closeModal() {
  $("imageModal").classList.add("hidden");
  $("modalImage").src = "";
}

async function parseOrders() {
  const btn = $("parseBtn");
  btn.disabled = true;
  setStatus("解析中", "busy");
  try {
    const payload = await api("/api/parse", {
      method: "POST",
      body: JSON.stringify({
        orderDir: $("orderDir").value.trim(),
        workbook: $("workbook").value.trim(),
        startRow: Number($("startRow").value || 2),
        endRow: Number($("endRow").value || 0),
      }),
    });
    state.payload = payload;
    state.orders = payload.orders || [];
    state.selectedRow = null;
    renderStats(payload);
    applyFilters();
    setStatus("解析完成", "ok");
  } catch (err) {
    setStatus("解析失败", "error");
    $("cards").innerHTML = `<div class="missing-img">${escapeHtml(err.message)}</div>`;
  } finally {
    btn.disabled = false;
  }
}

function selectedRowsForRun() {
  if (state.selectedRow) return [state.selectedRow];
  return state.filtered
    .filter((order) => (order.activeParts || []).length)
    .map((order) => order.excelRow);
}

async function checkPhotoshop({ launch = false } = {}) {
  setPsStatus("正在检测 Photoshop...", "busy");
  try {
    const status = await api("/api/photoshop/status", {
      method: "POST",
      body: JSON.stringify({
        psdTemplate: $("psdTemplate").value.trim(),
        launch,
      }),
    });
    if (!status.ok) {
      setPsStatus(status.error || "Photoshop 未连接", "error");
      return status;
    }
    const docs = status.documentCount ?? 0;
    const template = $("psdTemplate").value.trim()
      ? (status.templateExists ? (status.templateOpen ? "模板已打开" : "模板存在，执行时会打开") : "模板不存在")
      : "使用当前文档";
    setPsStatus(`已连接 · 文档 ${docs} 个 · ${template}`, status.templateExists === false ? "warn" : "ok");
    return status;
  } catch (err) {
    setPsStatus(err.message, "error");
    return null;
  }
}

async function startRun() {
  if (state.running) return;
  const rows = selectedRowsForRun();
  if (!rows.length) {
    logRun("没有可作图的行：当前筛选结果里没有胸/背/腰文字内容");
    return;
  }
  state.running = true;
  $("runBtn").disabled = true;
  $("photoshopBtn").disabled = true;
  setStatus("作图中", "busy");
  logRun(`准备发送到 Photoshop：${rows.length} 行 (${rows.join(", ")})`);
  try {
    const psStatus = await checkPhotoshop({ launch: true });
    if (!psStatus?.ok) throw new Error(psStatus?.error || "Photoshop 未连接");
    if ($("psdTemplate").value.trim() && psStatus.templateExists === false) {
      throw new Error("PSD 模板路径不存在");
    }
    const result = await api("/api/run", {
      method: "POST",
      body: JSON.stringify({
        orderDir: $("orderDir").value.trim(),
        workbook: $("workbook").value.trim(),
        psdTemplate: $("psdTemplate").value.trim(),
        startRow: Number($("startRow").value || 2),
        endRow: Number($("endRow").value || 0),
        rows,
      }),
    });
    if (!result.ok) {
      const message = result.photoshop?.error || result.stderr || result.stdout || "Photoshop 执行失败";
      throw new Error(message);
    }
    const errors = result.photoshop?.errors || [];
    logRun(`作图完成：${result.count} 行，当前显示组 ${result.photoshop?.activeGroup || ""}`);
    if (errors.length) logRun(`字体/样式提醒：${errors.join("；")}`);
    setStatus("作图完成", "ok");
  } catch (err) {
    logRun(`作图失败：${err.message}`);
    setStatus("作图失败", "error");
  } finally {
    state.running = false;
    $("runBtn").disabled = false;
    $("photoshopBtn").disabled = false;
  }
}

async function init() {
  setStatus("连接中", "busy");
  const defaults = await api("/api/defaults");
  $("orderDir").value = defaults.orderDir || "";
  $("workbook").value = defaults.workbook || "";
  $("psdTemplate").value = defaults.psdTemplate || "";
  $("startRow").value = defaults.startRow || 2;
  $("endRow").value = defaults.endRow || 0;
  setStatus("已连接", "ok");
  await parseOrders();
}

$("parseBtn").addEventListener("click", parseOrders);
$("photoshopBtn").addEventListener("click", () => checkPhotoshop({ launch: true }));
$("runBtn").addEventListener("click", startRun);
["searchText", "filterRisk", "filterMissingImage", "filterChest", "filterBack", "filterWaist"].forEach((id) => {
  $(id).addEventListener("input", () => {
    state.selectedRow = null;
    applyFilters();
  });
  $(id).addEventListener("change", () => {
    state.selectedRow = null;
    applyFilters();
  });
});
$("closeModal").addEventListener("click", closeModal);
$("imageModal").addEventListener("click", (event) => {
  if (event.target === $("imageModal")) closeModal();
});
window.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeModal();
});

init().catch((err) => {
  setStatus("启动失败", "error");
  $("cards").innerHTML = `<div class="missing-img">${escapeHtml(err.message)}</div>`;
});
