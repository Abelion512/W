// SPDX-License-Identifier: GPL-3.0-or-later
// Hard stability/performance tests. Node, zero npm deps. Stub-DOM/vm pattern
// copied from test-runtime-stability.js. RED-only discovery: no production edits.
// Covers: build/destroy cycles + rAF teardown, theme debounce race, hostile
// bridge frames, reconnect storm, and placeBarNow per-frame cost.
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");
const realSetTimeout = setTimeout;
const realClearTimeout = clearTimeout;
const wait = (ms) => new Promise((r) => realSetTimeout(r, ms));

const unhandledRejections = [];
process.on("unhandledRejection", (error) => unhandledRejections.push(error));

let passed = 0;
let failed = 0;
function check(name, cond, detail) {
  if (cond) { passed++; console.log("PASS  " + name); }
  else { failed++; console.error("FAIL  " + name, detail === undefined ? "" : detail); }
}

function loadCoreGlobal(filename, globalName, extraSandbox) {
  const full = path.join(ROOT, "core", filename);
  const code = fs.readFileSync(full, "utf8") + `\n;globalThis.${globalName} = ${globalName};`;
  const sandbox = Object.assign({ console, setTimeout: realSetTimeout, clearTimeout: realClearTimeout, Date }, extraSandbox || {});
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox, { filename: full }); // NOSONAR own local source
  return sandbox[globalName];
}

// ── Rich stub element: tracks listeners so we can count and dispatch them ───
function makeElement(tag, counters) {
  const listeners = new Map();
  const classes = new Set();
  const attributes = {};
  const children = [];
  const toggles = {};
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    id: "", className: "", title: "", textContent: "", hidden: false, disabled: false,
    value: "", readOnly: false, checked: false, type: "", placeholder: "",
    dataset: {}, children, options: children, selectedIndex: 0, parentElement: null,
    isConnected: true, offsetHeight: 36, offsetWidth: 400, clientWidth: 1280, clientHeight: 800,
    scrollTop: 0, scrollHeight: 200, replaceChildrenCount: 0,
    classList: {
      add: (...n) => n.forEach((x) => classes.add(x)),
      remove: (...n) => n.forEach((x) => classes.delete(x)),
      contains: (x) => classes.has(x),
      toggle: (name, force) => {
        const on = force === undefined ? !classes.has(name) : !!force;
        if (on) classes.add(name); else classes.delete(name);
        toggles[name] = (toggles[name] || 0) + 1;
        return on;
      },
    },
    toggles,
    style: { cssText: "", setProperty() {}, removeProperty() {} },
    setAttribute: (k, v) => { attributes[k] = v; },
    getAttribute: (k) => (k in attributes ? attributes[k] : null),
    addEventListener(type, fn, opts) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push({ fn, opts });
    },
    removeEventListener(type, fn, opts) {
      const arr = listeners.get(type) || [];
      const i = arr.findIndex((e) => e.fn === fn && e.opts === opts);
      if (i >= 0) arr.splice(i, 1);
    },
    dispatch(type, event) {
      const ev = event || { stopPropagation() {}, target: node };
      for (const entry of (listeners.get(type) || []).slice()) entry.fn(ev);
    },
    listenerCount(type) { return (listeners.get(type) || []).length; },
    appendChild(child) { if (child) { child.parentElement = node; children.push(child); } return child; },
    replaceChildren(...nodes) {
      node.replaceChildrenCount++;
      children.length = 0;
      nodes.forEach((c) => node.appendChild(c));
    },
    insertBefore(child) { return node.appendChild(child); },
    remove() {
      if (!node.parentElement) return;
      const s = node.parentElement.children;
      const i = s.indexOf(node);
      if (i >= 0) s.splice(i, 1);
      node.parentElement = null;
      node.isConnected = false;
    },
    querySelector(sel) {
      if (!sel || !sel.startsWith("#")) return null;
      const want = sel.slice(1);
      const walk = (cur) => {
        if (cur.id === want) return cur;
        for (const c of (cur.children || [])) {
          const hit = walk(c);
          if (hit) return hit;
        }
        return null;
      };
      return walk(node);
    },
    querySelectorAll: () => [],
    contains: () => false,
    closest: () => null,
    getBoundingClientRect: () => ({ left: 100, top: 600, width: 500, height: 40, right: 600, bottom: 640 }),
    getClientRects: () => [],
    focus() {}, click() {}, select() {},
    get nextElementSibling() { return null; },
  };
  if (counters) counters.creates++;
  return node;
}

const BASE_DEPS = () => ({
  state: { bridge: { servers: [] } },
  provider: { id: "gemini", displayName: "Gemini", getEditor: () => null, isFreshChat: () => true, chatIsEmpty: () => true },
  aiSites: [], githubUrl: "https://example.invalid", skillMaxBytes: 20480,
  targetStorageKey: "zsTarget", getSelectedTargetId: () => "repo", setSelectedTargetId: () => {},
  getBackgroundSessions: () => false, setBackgroundSessions: () => false,
  getAllSkills: () => [], getGlobalSkills: () => ({}), activeTools: () => [],
  bareToolName: (n) => n, bg: async () => ({}), ensureTools: async () => [],
  importSkillText: async () => ({ ok: true }), isMcpEnabled: () => true, isSkillEnabled: () => true,
  loadWorkspaceSkills: async () => {}, refreshActiveToolNames: () => {}, removeGlobalSkill: () => {},
  saveGlobalSkill: () => ({ ok: true }), scrollSuppressed: () => false, setMcpEnabled: () => {},
  setSkillEnabled: () => {}, startSession: () => {}, stopLoop: () => {}, syncSessionState: () => {},
  validateSkillText: () => ({ ok: true }),
});

// ── UI harness with rAF/timer/listener instrumentation ──────────────────────
function makeUi(options) {
  const opts = options || {};
  const counters = { creates: 0 };
  const documentElement = makeElement("html", counters);
  const body = makeElement("body", counters);
  documentElement.appendChild(body);

  const frames = new Map(); let rafId = 0;
  const timers = new Map(); let timerId = 0;
  const observers = [];
  const docStats = { add: 0, remove: 0, live: [] };
  const winStats = { add: 0, remove: 0, live: [] };

  class StubMutationObserver {
    constructor(fn) { this.fn = fn; this.disconnects = 0; this.observes = 0; observers.push(this); }
    observe() { this.observes++; }
    disconnect() { this.disconnects++; }
  }
  class StubDOMRect { constructor(x, y, w, h) { Object.assign(this, { x, y, width: w, height: h }); } }
  class StubEvent { constructor(type) { this.type = type; this.target = null; } }

  const chromeStub = {
    storage: { local: {
      get: (_k, cb) => { if (cb) cb({}); return Promise.resolve({}); },
      set: (_o, cb) => { if (cb) cb(); return Promise.resolve(); },
      remove: (_k, cb) => { if (cb) cb(); return Promise.resolve(); },
    } },
  };

  const frameEl = makeElement("div", counters);
  frameEl.parentElement = documentElement;
  const deps = BASE_DEPS();
  if (opts.richProvider) {
    deps.provider = Object.assign({}, deps.provider, { composerFrame: () => frameEl });
  }

  const sandbox = {
    console, Date, chrome: chromeStub,
    MutationObserver: StubMutationObserver,
    DOMRect: StubDOMRect,
    Event: StubEvent,
    performance: { now: () => Number(process.hrtime.bigint()) / 1e6 },
    getComputedStyle: () => ({ backgroundColor: "rgb(20, 20, 20)", borderRadius: "12px" }),
    requestAnimationFrame: (fn) => { const id = ++rafId; frames.set(id, fn); return id; },
    cancelAnimationFrame: (id) => { frames.delete(id); },
    setTimeout: (fn, ms) => { const id = ++timerId; timers.set(id, { fn, delay: ms }); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    document: {
      documentElement, body, hidden: false,
      createElement: (t) => makeElement(t, counters),
      createElementNS: (_ns, t) => makeElement(t, counters),
      createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
      getElementById: (id) => documentElement.querySelector("#" + id),
      addEventListener(type, fn, o) { docStats.add++; docStats.live.push({ type, fn, o }); },
      removeEventListener(type, fn, o) {
        docStats.remove++;
        const i = docStats.live.findIndex((e) => e.fn === fn && e.type === type && e.o === o);
        if (i >= 0) docStats.live.splice(i, 1);
      },
    },
    window: {
      innerWidth: 1280, innerHeight: 800,
      addEventListener(type, fn, o) { winStats.add++; winStats.live.push({ type, fn, o }); },
      removeEventListener(type, fn, o) {
        winStats.remove++;
        const i = winStats.live.findIndex((e) => e.fn === fn && e.type === type && e.o === o);
        if (i >= 0) winStats.live.splice(i, 1);
      },
      matchMedia: () => ({ addEventListener() {}, removeEventListener() {} }),
      open() {},
    },
  };
  const ZSUiController = loadCoreGlobal("ui-controller.js", "ZSUiController", sandbox);
  return {
    create: () => ZSUiController.createUiController(deps),
    rootCount: () => documentElement.children.filter((c) => c.id === "zs-root").length,
    find: (sel) => documentElement.querySelector(sel),
    documentElement, body, observers,
    activeFrames: () => frames.size,
    activeTimers: () => timers.size,
    timerSnapshot: () => [...timers.values()],
    fireTimers: () => { const t = [...timers.values()]; timers.clear(); t.forEach((x) => x.fn()); },
    flushFrames: () => { const f = [...frames.values()]; frames.clear(); f.forEach((fn) => fn(0)); },
    docStats, winStats, counters,
    dispatchWindow(type, ev) { for (const e of winStats.live.slice()) if (e.type === type) e.fn(ev); },
  };
}

// ── Background harness (handleBridgeMessage / reconnect) ────────────────────
const ZSPairing = new Function(read("core/pairing.js") + "\n; return ZSPairing;")(); // NOSONAR own source
const ZSGuard = new Function(read("core/guard.js") + "\n; return ZSGuard;")(); // NOSONAR own source
const backgroundSource = read("background.js");
const BG_TAIL = "\n; return { handleBridgeMessage, scheduleReconnect, connect, pending, statusObj, broadcastStatus };";

function makeBg(randomFn) {
  const created = [];
  const timerCalls = [];
  const listeners = { onMessage: [], onStartup: [], onInstalled: [] };
  const noEvent = { addListener: (fn) => listeners.onStartup.push(fn) };

  class StubWebSocket {
    constructor(url) { this.url = url; this.readyState = 0; this.onopen = this.onmessage = this.onclose = this.onerror = null; created.push(this); }
    send() {}
    close() { this.readyState = 3; }
  }
  StubWebSocket.CONNECTING = 0; StubWebSocket.OPEN = 1; StubWebSocket.CLOSING = 2; StubWebSocket.CLOSED = 3;

  const chrome = {
    runtime: {
      sendMessage: () => Promise.resolve(),
      onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
      onStartup: { addListener: (fn) => listeners.onStartup.push(fn) },
      onInstalled: { addListener: (fn) => listeners.onInstalled.push(fn) },
      get lastError() { return null; },
    },
    storage: { local: {
      get: (k, cb) => { const v = {}; if (cb) cb(v); return Promise.resolve(v); },
      set: (_o, cb) => { if (cb) cb(); return Promise.resolve(); },
      remove: (_k, cb) => { if (cb) cb(); return Promise.resolve(); },
    }, session: { get: (_k, cb) => { if (cb) cb({}); return Promise.resolve({}); }, set: () => Promise.resolve() } },
    tabs: {
      query: (_i, cb) => { if (cb) cb([]); return Promise.resolve([]); },
      sendMessage: (_id, _m, cb) => { if (cb) cb(); return Promise.resolve(); },
      update: () => Promise.resolve({}),
      onRemoved: { addListener() {} }, onUpdated: { addListener() {} }, onActivated: { addListener() {} },
    },
    alarms: { create() {}, onAlarm: { addListener() {} }, clear() {} },
  };
  function trackedSetTimeout(fn, delay) { const h = realSetTimeout(fn, delay); timerCalls.push({ fn, delay, cleared: false, handle: h }); return h; }
  function trackedClearTimeout(h) { const e = timerCalls.find((x) => x.handle === h); if (e) e.cleared = true; return realClearTimeout(h); }
  const mathStub = Object.create(Math);
  mathStub.random = randomFn || (() => 0.5);

  const api = new Function( // NOSONAR own local source
    "chrome", "WebSocket", "ZSPairing", "ZSGuard", "setTimeout", "clearTimeout", "Math", "console",
    backgroundSource + BG_TAIL
  )(chrome, StubWebSocket, ZSPairing, ZSGuard, trackedSetTimeout, trackedClearTimeout, mathStub, { log() {} });

  const dials = () => timerCalls.filter((e) => !e.cleared && /connect\(\)\.catch/.test(String(e.fn)));
  return {
    api, created, StubWebSocket,
    lastDial: () => { const d = dials(); return d[d.length - 1]; },
    pendingDials: () => dials(),
  };
}

// ── 1. build()/destroy() cycles, listener counts, rAF cancellation ───────────
function testBuildDestroyCycles() {
  const h = makeUi();
  const baseRoot = h.rootCount();
  for (let i = 0; i < 25; i++) {
    const c = h.create();
    c.destroy();
    c.destroy(); // idempotent
  }
  check("25 build/destroy cycles leave zero #zs-root nodes", h.rootCount() === baseRoot, h.rootCount());
  check("document listeners balanced after 25 cycles", h.docStats.add === h.docStats.remove && h.docStats.live.length === 0,
    { add: h.docStats.add, remove: h.docStats.remove, live: h.docStats.live.length });
  check("window listeners balanced after 25 cycles", h.winStats.add === h.winStats.remove && h.winStats.live.length === 0,
    { add: h.winStats.add, remove: h.winStats.remove, live: h.winStats.live.length });
  check("zero active rAF callbacks after 25 cycles", h.activeFrames() === 0, h.activeFrames());
  check("zero pending timers after 25 cycles", h.activeTimers() === 0, h.activeTimers());
  check("25 observers each disconnected exactly once",
    h.observers.length === 25 && h.observers.every((o) => o.disconnects === 1),
    { total: h.observers.length, leaked: h.observers.filter((o) => o.disconnects !== 1).length });
}

// ── 1b. targetTick rAF loop must die on destroy (deeper probe) ──────────────
function testTargetTickCancelled() {
  const h = makeUi();
  const c = h.create();
  const btn = h.find("#zs-target-btn");
  btn.dispatch("click", { stopPropagation() {}, target: btn });
  check("opening target menu arms a second rAF loop (targetTick)", h.activeFrames() === 2, h.activeFrames());
  c.destroy();
  check("destroy cancels targetTick rAF loop too", h.activeFrames() === 0, h.activeFrames());
  h.flushFrames();
  check("orphan targetTick stops re-arming after destroy", h.activeFrames() === 0, h.activeFrames());
}

// ── 2. theme MutationObserver + setTimeout debounce ─────────────────────────
function testThemeDebounce() {
  const h = makeUi();
  const c = h.create();
  const obs = h.observers[0];
  const html = h.documentElement;
  const before = html.toggles["zs-light"] || 0; // build() calls applyTheme once
  check("theme observer watches html and body", obs && obs.observes >= 2, obs && obs.observes);
  obs.fn([{ type: "attributes", target: html }]);
  check("a mutation arms the 150ms debounce timer", h.activeTimers() === 1, h.activeTimers());
  const queued = h.timerSnapshot()[0];
  c.destroy();
  check("destroy disconnects the theme observer", obs.disconnects === 1, obs.disconnects);
  check("destroy clears the pending debounce timer", h.activeTimers() === 0, h.activeTimers());
  queued.fn(); // race: callback already queued when clearTimeout ran
  check("mutation queued before destroy never calls applyTheme afterwards",
    (html.toggles["zs-light"] || 0) === before, { before, after: html.toggles["zs-light"] || 0 });
  obs.fn([{ type: "attributes", target: html }]);
  check("post-destroy mutation cannot re-arm a timer", h.activeTimers() === 0, h.activeTimers());
}

// ── 3. hostile / malformed / oversized bridge frames ───────────────────────
async function testHostileFrames() {
  const bg = makeBg(() => 0.5);
  await wait(20);
  const before = bg.api.statusObj();
  const giant = "A".repeat(5 * 1024 * 1024); // 5 MB DoS probe
  const frames = [
    null, undefined, 42, "a bare string", [], [1, 2, 3], {},
    { type: "connected", servers: giant, tools: giant, mcp_alive: giant },
    { type: "tools", tools: null, servers: undefined, id: null },
    { type: "studio_status", studio: "yes", id: {} },
    { type: "pong", id: [] },
    { type: "tool_result", id: null, text: giant, ok: "yes", images: giant },
    { type: "error", id: {}, error: giant },
    { type: "bridge_status", status: giant, id: null },
    { type: "token_rotated", token: giant, id: null },
    { type: "server_changed", restarting: giant, id: null },
    { type: "mcp_status", alive: giant, tools: giant, servers: giant, id: null },
    { type: "unknown_frame", servers: giant },
  ];
  let threw = 0;
  for (const f of frames) { try { bg.api.handleBridgeMessage(f); } catch (_) { threw++; } }
  check("hostile/malformed/5MB frames never throw", threw === 0, threw);
  const after = bg.api.statusObj();
  check("5MB servers string ignored (never cached)", typeof after.servers !== "string" && after.servers.length === before.servers.length,
    { type: typeof after.servers, len: after.servers.length });
  check("wrong-type studio value ignored", after.studio === before.studio, { before: before.studio, after: after.studio });
  for (let i = 0; i < 500; i++) bg.api.handleBridgeMessage({ type: "tool_result", id: "x" + i, text: giant, ok: true });
  check("pending map stays bounded after 500 result frames", bg.api.pending.size === 0, bg.api.pending.size);
  check("hostile frames cause no unhandled rejections", unhandledRejections.length === 0, unhandledRejections.map(String));
}

// ── 4. reconnect storm: bounded backoff, one timer, reset on connect ────────
async function testReconnectStorm() {
  const bg = makeBg(() => 0.5);
  await wait(20);
  const delays = [];
  for (let i = 0; i < 6; i++) { bg.api.scheduleReconnect(); delays.push(bg.lastDial().delay); }
  check("backoff escalates and caps at RECONNECT_MAX",
    delays[0] === 1000 && delays[1] === 1700 && delays[5] === 5000 && delays.every((d) => d <= 5000), delays);
  for (let i = 0; i < 20; i++) bg.api.scheduleReconnect();
  check("storm of 20 triggers leaves exactly one pending dial", bg.pendingDials().length === 1, bg.pendingDials().length);
  const socket = bg.created[0];
  socket.readyState = bg.StubWebSocket.OPEN;
  socket.onopen();
  bg.api.scheduleReconnect();
  const reset = bg.lastDial().delay;
  check("successful connect resets backoff to floor", reset >= 800 && reset <= 1200, reset);
  for (const r of [0, 1]) {
    const b = makeBg(() => r);
    await wait(15);
    b.api.scheduleReconnect();
    const d = b.lastDial().delay;
    check(`jitter at random=${r} stays within +/-20%`, d >= 800 && d <= 1200, d);
  }
}

// ── 5. placeBarNow per-frame cost: no O(n^2) DOM rebuild ────────────────────
function testPlaceBarPerf() {
  const h = makeUi({ richProvider: true });
  const c = h.create();
  const root = h.find("#zs-root");
  const bar = h.find("#zs-bar");
  const baseReplaces = root.replaceChildrenCount;
  const baseCreates = h.counters.creates;
  const times = [];
  for (let i = 0; i < 500; i++) {
    const t0 = process.hrtime.bigint();
    h.dispatchWindow("resize", { stopPropagation() {}, target: null });
    times.push(Number(process.hrtime.bigint() - t0) / 1e6);
  }
  times.sort((a, b) => a - b);
  const median = times[250];
  check("bar element identity reused across 500 geometry passes", h.find("#zs-bar") === bar && bar.parentElement === root);
  check("no replaceChildren in per-frame path", root.replaceChildrenCount === baseReplaces,
    { before: baseReplaces, after: root.replaceChildrenCount });
  check("no element creation in per-frame path", h.counters.creates === baseCreates,
    { before: baseCreates, after: h.counters.creates });
  check(`placeBarNow median under 5 ms (${median.toFixed(4)} ms)`, median < 5, median);
  c.destroy();
}

(async () => {
  testBuildDestroyCycles();
  testTargetTickCancelled();
  testThemeDebounce();
  await testHostileFrames();
  await testReconnectStorm();
  testPlaceBarPerf();
  console.log(`\n${passed} passed, ${failed} failed`);
  process.exitCode = failed ? 1 : 0;
})().catch((error) => { console.error(error); process.exitCode = 1; });
