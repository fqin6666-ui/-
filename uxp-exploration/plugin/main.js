const { entrypoints } = require("uxp");
const photoshop = require("photoshop");
const app = photoshop.app;
const core = photoshop.core;

let bridgeUrl = "http://127.0.0.1:8795";
let connected = false;
let polling = false;
let clientId = `uxp-${Date.now()}`;
let lastTargetNames = [];
let panelReady = false;
let panelRoot = null;
let commandCount = 0;
let lastCommandAt = "";

function $(id) {
  const root = panelRoot || document;
  return root.querySelector ? root.querySelector(`#${id}`) : document.getElementById(id);
}

function el(tag, attrs, text) {
  const node = document.createElement(tag);
  Object.keys(attrs || {}).forEach((key) => {
    node.setAttribute(key, attrs[key]);
  });
  if (text !== undefined) node.textContent = text;
  return node;
}

function addStatusRow(parent, label, id, text) {
  const row = el("div", { class: "row" });
  row.appendChild(el("span", {}, label));
  row.appendChild(el("b", { id }, text));
  parent.appendChild(row);
}

function ensurePanelDom() {
  let root = panelRoot || document.body;
  if (!root) return;
  if (!root.querySelector && root.appendChild) {
    const wrapper = document.createElement("div");
    wrapper.id = "cardMakerPanelRoot";
    root.appendChild(wrapper);
    root = wrapper;
    panelRoot = wrapper;
  }
  if (root.querySelector && root.querySelector("#commandLog")) return;
  if (root.innerHTML !== undefined) root.innerHTML = "";

  const panel = el("div", { id: "cardMakerPanelRoot", class: "panel" });
  panel.appendChild(el("div", { class: "title" }, "Card Maker Bridge"));
  panel.appendChild(el("div", { class: "label" }, "Bridge URL"));
  const input = el("input", { id: "bridgeUrl", value: "http://127.0.0.1:8795" });
  panel.appendChild(input);

  const actions = el("div", { class: "actions" });
  actions.appendChild(el("button", { id: "connectBtn" }, "Connect"));
  actions.appendChild(el("button", { id: "testBtn" }, "Test 2_F"));
  panel.appendChild(actions);

  const statusBox = el("div", { class: "statusBox" });
  addStatusRow(statusBox, "Status", "status", "Not connected");
  addStatusRow(statusBox, "Client", "clientId", clientId);
  addStatusRow(statusBox, "Ping", "lastPing", "-");
  addStatusRow(statusBox, "Commands", "commandCount", "0");
  panel.appendChild(statusBox);

  panel.appendChild(el("div", { class: "label" }, "Command Log"));
  panel.appendChild(el("div", { id: "commandLog", class: "logBox" }));
  panel.appendChild(el("div", { class: "label" }, "Bridge Log"));
  panel.appendChild(el("div", { id: "log", class: "logBox" }));

  root.appendChild(panel);
  panelRoot = panel;
}

function log(line) {
  const box = $("log");
  if (!box) return;
  const time = new Date().toLocaleTimeString();
  box.textContent = `[${time}] ${line}\n${box.textContent || ""}`.slice(0, 6000);
}

function setStatus(text) {
  const status = $("status");
  if (status) status.textContent = text;
  const client = $("clientId");
  if (client) client.textContent = clientId;
}

function setPing() {
  const ping = $("lastPing");
  if (ping) ping.textContent = new Date().toLocaleTimeString();
}

function setCommandCount() {
  const count = $("commandCount");
  if (count) count.textContent = String(commandCount);
}

function logCommand(line) {
  const box = $("commandLog");
  if (!box) return;
  const time = new Date().toLocaleTimeString();
  box.textContent = `[${time}] ${line}\n${box.textContent || ""}`.slice(0, 8000);
}

function sideNames(side) {
  const isBack = String(side || "").toLowerCase() === "back";
  return {
    sideName: isBack ? "BACK" : "FRONT",
    sideAbbr: isBack ? "B" : "F",
    sideIndex: isBack ? "2" : "1",
  };
}

function childLayers(container) {
  return Array.from(container?.layers || []);
}

function findLayerGroup(container, names) {
  for (const layer of childLayers(container)) {
    if (names.includes(layer.name)) return layer;
    const nested = findLayerGroup(layer, names);
    if (nested) return nested;
  }
  return null;
}

function isBatchGroup(layer) {
  const name = String(layer?.name || "");
  return name.indexOf("BATCH_ROW") === 0 || /^\d+_[FB]$/.test(name) || /^\d+_[12]$/.test(name);
}

function hideBatchGroups(container, target) {
  for (const layer of childLayers(container)) {
    if (isBatchGroup(layer) && layer !== target) layer.visible = false;
    hideBatchGroups(layer, target);
  }
}

function showInside(container) {
  for (const layer of childLayers(container)) {
    layer.visible = true;
    showInside(layer);
  }
}

async function openOrSelectDocument(psdTemplate) {
  if (!psdTemplate) return app.activeDocument;
  const normalized = String(psdTemplate).replace(/\\/g, "/").toLowerCase();
  for (const doc of app.documents) {
    try {
      const docPath = String(doc.path || doc.name || "").replace(/\\/g, "/").toLowerCase();
      if (docPath && normalized.endsWith(docPath)) {
        app.activeDocument = doc;
        return doc;
      }
    } catch (err) {}
  }
  return app.activeDocument;
}

async function focusRow(command) {
  const row = Number(command.row || 0);
  const { sideName, sideAbbr, sideIndex } = sideNames(command.side);
  const targetNames = [
    `${row}_${sideAbbr}`,
    `${row}_${sideIndex}`,
    `BATCH_ROW${row}_${sideName}_GROUP`,
    `BATCH_ROW${row}_ROW${row}_${sideName}_GROUP`,
    `BATCH_ROW${row}_${sideName}`,
  ];

  await core.executeAsModal(async () => {
    const doc = await openOrSelectDocument(command.psdTemplate || "");
    if (!doc) throw new Error("No active Photoshop document.");
    const target = findLayerGroup(doc, targetNames);
    if (!target) throw new Error(`Layer group not found: ${targetNames.join(", ")}`);

    if (lastTargetNames.length) {
      const previous = findLayerGroup(doc, lastTargetNames);
      if (previous && previous !== target) previous.visible = false;
    } else {
      hideBatchGroups(doc, target);
    }

    target.visible = true;
    showInside(target);
    app.activeDocument = doc;
    doc.activeLayers = [target];
    lastTargetNames = targetNames;
  }, { commandName: `Focus row ${row} ${sideName}` });
}

async function postResult(command, payload) {
  await fetch(`${bridgeUrl}/api/commands/result`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: command.id,
      type: command.type,
      ...payload,
    }),
  });
}

async function handleCommand(command) {
  if (!command || command.type === "noop") return;
  commandCount += 1;
  lastCommandAt = new Date().toLocaleTimeString();
  setCommandCount();
  logCommand(`received ${command.type} row=${command.row || "-"} side=${command.side || "-"} id=${command.id || "-"}`);
  try {
    if (command.type === "focusRow") {
      await focusRow(command);
      await postResult(command, { ok: true });
      logCommand(`ok focusRow row=${command.row} side=${command.side} id=${command.id || "-"}`);
      log(`Focused row ${command.row} ${command.side}`);
      return;
    }
    await postResult(command, { ok: false, error: `Unknown command: ${command.type}` });
    logCommand(`error unknown command type=${command.type} id=${command.id || "-"}`);
  } catch (err) {
    await postResult(command, { ok: false, error: String(err.message || err) });
    logCommand(`error ${command.type} id=${command.id || "-"} ${err.message || err}`);
    log(`Error: ${err.message || err}`);
  }
}

async function pollLoop() {
  if (polling) return;
  polling = true;
  while (connected) {
    try {
      const res = await fetch(`${bridgeUrl}/api/commands/next?clientId=${encodeURIComponent(clientId)}`);
      const command = await res.json();
      setPing();
      await handleCommand(command);
      setStatus("Connected");
    } catch (err) {
      console.log(`[CardMakerUXP] bridge error: ${err.message || err}`);
      setStatus("Disconnected");
      log(`Bridge error: ${err.message || err}`);
      await new Promise((resolve) => setTimeout(resolve, 1200));
    }
    await new Promise((resolve) => setTimeout(resolve, 60));
  }
  polling = false;
}

function connect() {
  if (connected) {
    log("Already connected");
    return;
  }
  const input = $("bridgeUrl");
  bridgeUrl = (input ? input.value : bridgeUrl).trim().replace(/\/+$/, "");
  connected = true;
  console.log(`[CardMakerUXP] connect ${bridgeUrl}`);
  setStatus("Connecting...");
  pollLoop();
}

function runTestFocus() {
  log("Test focus clicked");
  focusRow({ row: 2, side: "front" }).catch((err) => log(err.message || String(err)));
}

function bindButton(button, handler) {
  if (!button || button._cardMakerBound) return;
  button._cardMakerBound = true;
  const wrapped = (event) => {
    if (event && event.preventDefault) event.preventDefault();
    const now = Date.now();
    if (button._cardMakerLastClick && now - button._cardMakerLastClick < 250) return;
    button._cardMakerLastClick = now;
    handler();
  };
  button.onclick = wrapped;
  button.onmousedown = wrapped;
  button.onpointerup = wrapped;
  button.addEventListener("click", wrapped);
}

function bindPanelActions() {
  const root = panelRoot || document;
  if (!root || root._cardMakerDelegated || !root.addEventListener) return;
  root._cardMakerDelegated = true;
  root.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || !target.id) return;
    if (target.id === "connectBtn") connect();
    if (target.id === "testBtn") runTestFocus();
  });
  root.addEventListener("mousedown", (event) => {
    const target = event.target;
    if (!target || !target.id) return;
    if (target.id === "connectBtn") connect();
    if (target.id === "testBtn") runTestFocus();
  });
}

function resolvePanelRoot(rootNode) {
  const candidate = rootNode && rootNode.node ? rootNode.node : rootNode;
  const details = candidate
    ? `type=${candidate.constructor?.name || typeof candidate} query=${!!candidate.querySelector} append=${!!candidate.appendChild} inner=${candidate.innerHTML !== undefined}`
    : "none";
  console.log(`[CardMakerUXP] panel root ${details}`);
  if (candidate && (candidate.querySelector || candidate.appendChild || candidate.innerHTML !== undefined)) return candidate;
  return panelRoot || document.body;
}

function setupPanel(rootNode) {
  panelRoot = resolvePanelRoot(rootNode);
  console.log("[CardMakerUXP] setup panel");
  ensurePanelDom();
  document.body.classList.add("ready");
  const connectBtn = $("connectBtn");
  const testBtn = $("testBtn");
  bindButton(connectBtn, connect);
  bindButton(testBtn, runTestFocus);
  bindPanelActions();
  setCommandCount();
  if (!panelReady) {
    panelReady = true;
    log("Panel loaded");
    setStatus("Connecting...");
    setTimeout(connect, 100);
  } else {
    setStatus(connected ? "Connected" : "Not connected");
  }
}

window.addEventListener("error", (event) => {
  setStatus("Panel error");
  log(event.message || "Unknown panel error");
});

document.addEventListener("DOMContentLoaded", () => setupPanel());
setTimeout(setupPanel, 300);

entrypoints.setup({
  panels: {
    cardmakerBridgePanel: {
      create(rootNode) {
        setupPanel(rootNode);
      },
      show(rootNode) {
        setupPanel(rootNode);
      },
    },
  },
});
