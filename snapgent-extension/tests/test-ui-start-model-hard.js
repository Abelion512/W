// SPDX-License-Identifier: GPL-3.0-or-later
// HARD UI/UX contract tests for the floating bar: Start placement/lifecycle,
// MCP target menu + persistence + stale-list refresh, Switch AI menu mutual
// exclusion, and accessibility/touch sizing. Node, zero dependencies.
// Own local source is read from disk and loaded in a vm/new Function sandbox;
// no user input is ever evaluated.
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");

let passed = 0;
let failed = 0;
function check(name, cond, detail) {
  if (cond) {
    passed++;
    console.log("PASS  " + name);
  } else {
    failed++;
    console.error("FAIL  " + name, detail === undefined ? "" : detail);
  }
}

// ── minimal stub DOM with real parent links, listeners and event dispatch ──
function makeNode(tag) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const children = [];
  const style = {
    setProperty(key, value) { this[key] = value; },
    removeProperty(key) { delete this[key]; },
  };
  const matches = (sel, node) => {
    const part = sel.trim();
    if (part.startsWith("#")) return node.id === part.slice(1);
    if (part.startsWith(".")) return node.classList.contains(part.slice(1));
    const m = part.match(/^([a-zA-Z]+)\.([-\w]+)$/);
    if (m) return node.tagName.toLowerCase() === m[1].toLowerCase() && node.classList.contains(m[2]);
    return node.tagName.toLowerCase() === part.toLowerCase();
  };
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    id: "", textContent: "", hidden: false, disabled: false,
    value: "", type: "", dataset: {}, children, options: children, selectedIndex: 0,
    parentElement: null, isConnected: true, offsetHeight: 36, offsetWidth: 200,
    scrollTop: 0, scrollHeight: 100, clientWidth: 1280, clientHeight: 800,
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      toggle: (c, f) => { if (f === undefined ? !classes.has(c) : !!f) classes.add(c); else classes.delete(c); },
      contains: (c) => classes.has(c),
    },
    style,
    listeners,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(t, fn) { (listeners[t] || (listeners[t] = [])).push(fn); },
    removeEventListener(t, fn) {
      const arr = listeners[t] || [];
      const i = arr.indexOf(fn);
      if (i >= 0) arr.splice(i, 1);
    },
    appendChild(c) {
      if (c) { c.parentElement = node; if (!children.includes(c)) children.push(c); }
      return c;
    },
    replaceChildren(...cs) { children.length = 0; cs.forEach((c) => node.appendChild(c)); },
    insertBefore(c) { return node.appendChild(c); },
    remove() {
      if (!node.parentElement) return;
      const arr = node.parentElement.children;
      const i = arr.indexOf(node);
      if (i >= 0) arr.splice(i, 1);
      node.parentElement = null;
    },
    contains(other) {
      let cur = other;
      while (cur) { if (cur === node) return true; cur = cur.parentElement; }
      return false;
    },
    getBoundingClientRect() {
      return node._rect || ({ left: 0, top: 0, width: 200, height: 36, right: 200, bottom: 36 });
    },
    getClientRects() { const r = node.getBoundingClientRect(); return r.width ? [r] : []; },
    _query(sel, first) {
      const parts = sel.split(",").map((s) => s.trim());
      const found = [];
      const walk = (parent) => {
        for (const child of (parent.children || [])) {
          if (parts.some((p) => matches(p, child))) {
            found.push(child);
            if (first) return true;
          }
          if (walk(child) && first) return true;
        }
        return false;
      };
      walk(node);
      return first ? (found[0] || null) : found;
    },
    querySelector(sel) { return node._query(sel, true); },
    querySelectorAll(sel) { return node._query(sel, false); },
    dispatchEvent(ev) {
      if (!ev.target) ev.target = node;
      for (const fn of (listeners[ev.type] || []).slice()) fn(ev);
      return true;
    },
  };
  // className and classList must be two views of the same set, as in a real DOM.
  Object.defineProperty(node, "className", {
    get() { return [...classes].join(" "); },
    set(value) {
      classes.clear();
      String(value || "").split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
  });
  return node;
}

function makeUi(opts) {
  const o = opts || {};
  const documentElement = makeNode("html");
  const body = makeNode("body");
  documentElement.appendChild(body);
  const store = Object.assign({}, o.store || {});
  const docListeners = {};
  const winListeners = {};
  const rafQueue = [];
  let reloads = 0;
  let starts = 0;
  let stops = 0;
  let selectedId = o.selectedId || "roblox";
  const setTargetCalls = [];
  const state = {
    bridge: { servers: [], connected: false },
    starting: false, started: false, stopping: false, running: false,
    parked: false, staleExtension: false,
  };

  const editor = makeNode("textarea");
  editor.id = "site-input";
  editor._rect = { left: 100, top: 600, width: 500, height: 46, right: 600, bottom: 646 };
  documentElement.appendChild(editor);

  const sandbox = {
    console, Date, Math, JSON,
    setTimeout, clearTimeout, setInterval, clearInterval,
    performance: { now: () => 1000 },
    DOMRect: class { constructor(x, y, w, h) { Object.assign(this, { x, y, width: w, height: h }); } },
    Event: class { constructor(type) { this.type = type; this.target = null; } stopPropagation() {} preventDefault() {} },
    MutationObserver: class { observe() {} disconnect() {} },
    getComputedStyle: () => ({ backgroundColor: "rgb(20,20,20)", borderRadius: "12px", colorScheme: "dark" }),
    requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
    cancelAnimationFrame: () => {},
    location: { reload() { reloads++; } },
    chrome: {
      storage: {
        local: {
          get(key, cb) {
            const values = typeof key === "string" ? { [key]: store[key] } : Object.assign({}, store);
            if (cb) cb(values);
          },
          set(obj, cb) { Object.assign(store, obj); if (cb) cb(); },
        },
      },
    },
    document: {
      documentElement, body, hidden: false,
      createElement: (tag) => makeNode(tag),
      createElementNS: (_ns, tag) => makeNode(tag),
      createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
      getElementById: (id) => documentElement._query("#" + id, true),
      addEventListener: (t, fn) => { (docListeners[t] || (docListeners[t] = [])).push(fn); },
      removeEventListener: (t, fn) => {
        const arr = docListeners[t] || [];
        const i = arr.indexOf(fn);
        if (i >= 0) arr.splice(i, 1);
      },
    },
    window: {
      innerWidth: 1280, innerHeight: 800,
      addEventListener: (t, fn) => { (winListeners[t] || (winListeners[t] = [])).push(fn); },
      removeEventListener: () => {},
      matchMedia: () => ({ addEventListener() {}, removeEventListener() {} }),
    },
  };

  const code = read("core/ui-controller.js") + "\n;globalThis.ZSUiController = ZSUiController;";
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox, { filename: path.join(ROOT, "core/ui-controller.js") }); // NOSONAR own local source
  const ZSUiController = sandbox.ZSUiController;

  const provider = Object.assign({
    id: "gemini", displayName: "Gemini",
    isFreshChat: () => true, chatIsEmpty: () => true,
    getEditor: () => editor,
    barAnchor: () => editor, // anchored mode: bar hugs the composer's top edge
  }, o.provider || {});

  const deps = {
    state, provider,
    aiSites: o.aiSites || [],
    githubUrl: "https://example.invalid",
    skillMaxBytes: 20480,
    targetStorageKey: "zsTarget",
    getSelectedTargetId: () => selectedId,
    setSelectedTargetId: (id) => { setTargetCalls.push(id); selectedId = id; },
    getBackgroundSessions: () => false,
    setBackgroundSessions: () => {},
    getAllSkills: () => [],
    getGlobalSkills: () => ({}),
    activeTools: () => [],
    bareToolName: (n) => n,
    bg: async () => ({}),
    ensureTools: async () => [],
    importSkillText: async () => ({ ok: true }),
    isMcpEnabled: () => true,
    isSkillEnabled: () => true,
    loadWorkspaceSkills: async () => {},
    refreshActiveToolNames: () => {},
    removeGlobalSkill: () => {},
    saveGlobalSkill: () => ({ ok: true }),
    scrollSuppressed: () => false,
    setMcpEnabled: () => {},
    setSkillEnabled: () => {},
    startSession() {
      starts++;
      if (o.startSetsStarting) {
        state.starting = true;
        if (ctrl) ctrl.setStarting();
      }
    },
    stopLoop() { stops++; },
    syncSessionState: () => {},
    validateSkillText: () => ({ ok: true }),
  };

  let ctrl = null;
  ctrl = ZSUiController.createUiController(deps);

  const q = (id) => documentElement._query("#" + id, true);
  function fireClick(node) {
    const ev = {
      type: "click", target: node, _stopped: false,
      stopPropagation() { this._stopped = true; },
      preventDefault() {},
    };
    for (const fn of (docListeners.click || []).slice()) { if (ev._stopped) break; fn(ev); }
    if (!ev._stopped) for (const fn of (node.listeners.click || []).slice()) fn(ev);
    return ev;
  }
  function fireDocClick(node) {
    const ev = {
      type: "click", target: node, _stopped: false,
      stopPropagation() { this._stopped = true; }, preventDefault() {},
    };
    for (const fn of (docListeners.click || []).slice()) { if (ev._stopped) break; fn(ev); }
  }
  return {
    ctrl, q, state, deps, store, editor, documentElement,
    fireClick, fireDocClick, rafQueue,
    stats: () => ({ reloads, starts, stops, selectedId, setTargetCalls: setTargetCalls.slice() }),
    setSelected: (id) => { selectedId = id; },
  };
}

// ── 1. Start action: placement, fresh-chat state, single click ─────────────
function testStartPlacementAndClick() {
  const ui = makeUi({ startSetsStarting: true, selectedId: "roblox" });
  ui.ctrl.setStatus({ connected: true, servers: [{ id: "roblox", alive: true, tools: 12 }] });
  ui.ctrl.updateStartGate();
  const bar = ui.q("zs-bar");
  const action = ui.q("zs-action");
  check("T1a #zs-action lives in the #zs-bar toolbar",
    !!bar && bar.getAttribute("role") === "toolbar" && !!action && action.parentElement === bar,
    { bar: !!bar, role: bar && bar.getAttribute("role"), parent: action && action.parentElement && action.parentElement.id });

  check("T1b bar anchored above composer: top hugs composer, action not inside site input",
    !!bar && bar.style.top === "600px" && !ui.editor.contains(action) && !ui.editor.contains(bar),
    { top: bar && bar.style.top, inputContainsAction: ui.editor.contains(action) });

  check("T1c fresh empty chat -> dataset.kind=start, enabled",
    !!action && action.dataset.kind === "start" && action.disabled === false,
    action && { kind: action.dataset.kind, disabled: action.disabled, text: action.textContent });

  ui.fireClick(action);
  const afterFirst = ui.stats().starts;
  ui.fireClick(action); // rapid second click before any other re-render
  check("T1d click calls startSession exactly once; rapid double click does not double-start",
    afterFirst === 1 && ui.stats().starts === 1 && action.dataset.kind === "starting" && action.disabled === true,
    { afterFirst, afterSecond: ui.stats().starts, kind: action.dataset.kind, disabled: action.disabled });
}

// ── 2. Start -> busy -> Stop -> stopping -> idle/new-turn lifecycle ────────
function testStopLifecycle() {
  const ui = makeUi({ selectedId: "roblox" });
  ui.ctrl.setStatus({ connected: true, servers: [{ id: "roblox", alive: true, tools: 8 }] });
  const action = ui.q("zs-action");
  const stop = ui.q("zs-stop");

  ui.state.starting = true;
  ui.ctrl.setStarting();
  check("T2a setStarting renders visible kind=starting button, disabled with 'Starting…'",
    action.dataset.kind === "starting" && action.disabled === true &&
    action.textContent === "Starting…" && action.style.display !== "none",
    { kind: action.dataset.kind, disabled: action.disabled, text: action.textContent, display: action.style.display });

  ui.state.starting = false;
  ui.state.started = true;
  ui.ctrl.setStarted();
  ui.ctrl.showStop(true);
  check("T2b showStop(true) reveals a fresh clickable #zs-stop",
    stop.hidden === false && stop.disabled === false && stop.textContent === "■ Stop" && !!stop.dataset.state === false,
    { hidden: stop.hidden, disabled: stop.disabled, text: stop.textContent, state: stop.dataset.state });

  ui.fireClick(stop);
  check("T2c clicking Stop calls stopLoop exactly once", ui.stats().stops === 1, ui.stats().stops);

  ui.state.stopping = true;
  ui.ctrl.markStopping();
  check("T2d markStopping disables with '⏳ Stopping…' and dataset.state=stopping",
    stop.disabled === true && stop.textContent === "⏳ Stopping…" && stop.dataset.state === "stopping",
    { disabled: stop.disabled, text: stop.textContent, state: stop.dataset.state });

  ui.state.stopping = false;
  ui.ctrl.showStop(false);
  ui.state.stopping = false;
  ui.ctrl.showStop(true); // a new turn starts -> reset branch must run
  check("T2e new-turn showStop(true) resets stopping state to clickable '■ Stop'",
    stop.hidden === false && stop.disabled === false && stop.textContent === "■ Stop" && stop.dataset.state === undefined,
    { hidden: stop.hidden, disabled: stop.disabled, text: stop.textContent, state: stop.dataset.state });
  ui.fireClick(stop);
  check("T2f restored Stop is clickable again (stopLoop called twice)",
    ui.stats().stops === 2, ui.stats().stops);
}

// ── 3. Target menu: live server list, persistence, stale-list refresh ──────
function testTargetMenu() {
  const ui = makeUi({ selectedId: "vscode" });
  const btn = ui.q("zs-target-btn");
  const menu = ui.q("zs-target-menu");
  const ids = () => menu.querySelectorAll(".zs-target-opt").map((b) => b.dataset.id);

  check("T3a target button has popup semantics",
    !!btn && btn.getAttribute("aria-haspopup") === "listbox" && !!btn.getAttribute("aria-label"),
    btn && { haspopup: btn.getAttribute("aria-haspopup"), label: btn.getAttribute("aria-label") });

  ui.fireClick(btn);
  check("T3b target button toggles #zs-target-menu open", menu.hidden === false, menu.hidden);
  const staleIds = ids();
  check("T3c first open lists pre-bridge defaults (stale list)",
    staleIds.includes("roblox") && staleIds.includes("vscode") && staleIds.includes("effectcraft"),
    staleIds);

  // Bridge status arrives AFTER the first menu open.
  ui.ctrl.setStatus({ connected: true, servers: [
    { id: "vscode", alive: true, tools: 4 },
    { id: "blender", alive: true, tools: 9 },
  ] });
  ui.fireDocClick(ui.editor); // click on the site's input = outside the menu
  check("T3d outside click closes target menu", menu.hidden === true, menu.hidden);
  ui.fireClick(btn); // reopen -> must reflect live bridge list
  const liveIds = ids();
  check("T3e reopened menu drops stale defaults and shows live servers",
    !liveIds.includes("roblox") && !liveIds.includes("effectcraft") &&
    liveIds.includes("vscode") && liveIds.includes("blender"),
    { staleIds, liveIds });

  const blender = menu.querySelectorAll(".zs-target-opt").find((b) => b.dataset.id === "blender");
  ui.fireClick(blender);
  const s = ui.stats();
  check("T3f non-current option sets target, persists to chrome.storage.local, reloads once",
    s.selectedId === "blender" && s.setTargetCalls.includes("blender") &&
    ui.store.zsTarget === "blender" && s.reloads === 1,
    { selectedId: s.selectedId, setTargetCalls: s.setTargetCalls, stored: ui.store.zsTarget, reloads: s.reloads });
  check("T3g option click closes the menu", menu.hidden === true, menu.hidden);
}

// ── 4. Switch AI menu: opens at top, outside-click, mutual exclusion ───────
function testSwitchMenu() {
  const ui = makeUi({ selectedId: "vscode" });
  const sw = ui.q("zs-switch");
  const menu = ui.q("zs-menu");
  const tBtn = ui.q("zs-target-btn");
  const tMenu = ui.q("zs-target-menu");

  ui.fireClick(sw);
  check("T4a Switch AI button opens #zs-menu", menu.hidden === false, menu.hidden);
  // The position must be committed synchronously. Relying on the next rAF
  // leaves the menu at its static position (measured live: y=804 with a
  // 798px viewport) whenever the geometry loop is stale.
  check("T4f menu is positioned on open, not on the next animation frame",
    typeof menu.style.bottom === "string" || typeof menu.style.top === "string",
    { top: menu.style.top, bottom: menu.style.bottom });
  const before = ui.rafQueue.length;
  const openCb = ui.rafQueue[before - 1];
  menu.scrollTop = 500;
  if (typeof openCb === "function") openCb();
  check("T4b fresh open scrolls menu to top (scrollTop=0)", menu.scrollTop === 0, menu.scrollTop);

  ui.fireDocClick(ui.editor);
  check("T4c outside click closes #zs-menu", menu.hidden === true, menu.hidden);

  ui.fireClick(tBtn);
  ui.fireClick(sw);
  check("T4d opening Switch AI menu closes target menu (never both open)",
    menu.hidden === false && tMenu.hidden === true,
    { menuHidden: menu.hidden, targetMenuHidden: tMenu.hidden });

  ui.fireClick(tBtn);
  check("T4e opening target menu closes Switch AI menu",
    tMenu.hidden === false && menu.hidden === true,
    { menuHidden: menu.hidden, targetMenuHidden: tMenu.hidden });
}

// ── 5. Accessibility + touch target size ───────────────────────────────────
function cssRules(css) {
  // Linear scan instead of a backtracking regex: this harness parses the
  // local overlay.css only, but the old regex was super-linear on long bodies.
  // Strip comments first so selectors/token names compare cleanly.
  let clean = "";
  for (let i = 0; i < css.length;) {
    const open = css.indexOf("/*", i);
    if (open === -1) { clean += css.slice(i); break; }
    clean += css.slice(i, open);
    const close = css.indexOf("*/", open + 2);
    i = close === -1 ? css.length : close + 2;
  }
  const out = [];
  for (const chunk of clean.split("}")) {
    const open = chunk.indexOf("{");
    if (open === -1) continue;
    const sel = chunk.slice(0, open).trim();
    if (sel && !sel.startsWith("@")) out.push({ sel, body: chunk.slice(open + 1) });
  }
  return out;
}
function pxOf(decl, tokens) {
  let value = decl;
  const varOpen = decl.indexOf("var(");
  if (varOpen !== -1) {
    const varClose = decl.indexOf(")", varOpen);
    const varName = decl.slice(varOpen + 4, varClose).trim();
    if (tokens[varName]) value = tokens[varName];
  }
  const pxAt = value.indexOf("px");
  if (pxAt === -1) return Number.NaN;
  const numText = value.slice(0, pxAt).trim().split(/\s+/).pop();
  const num = Number(numText);
  return Number.isFinite(num) ? num : Number.NaN;
}
function testAccessibilityAndTouch() {
  const ui = makeUi({ selectedId: "roblox" });
  ui.ctrl.setStatus({ connected: true, servers: [{ id: "roblox", alive: true, tools: 5 }] });
  ui.ctrl.updateStartGate();
  const action = ui.q("zs-action");
  const target = ui.q("zs-target-btn");
  const sw = ui.q("zs-switch");
  const accessibleName = (el) => (el.getAttribute("aria-label") || "").trim() || (el.textContent || "").trim();
  check("T5a all three controls are native buttons with an accessible name",
    [action, target, sw].every((el) => el && el.tagName === "BUTTON" && accessibleName(el).length > 0),
    { action: accessibleName(action), target: accessibleName(target), sw: accessibleName(sw) });
  check("T5b target/switch carry explicit aria-label + popup/switch semantics",
    target.getAttribute("aria-label") === "Choose MCP target" &&
    target.getAttribute("aria-haspopup") === "listbox" &&
    sw.getAttribute("aria-label") === "Switch AI and options",
    { target: target.getAttribute("aria-label"), sw: sw.getAttribute("aria-label") });

  const css = read("overlay.css");
  const rules = cssRules(css);
  const tokens = {};
  for (const r of rules) {
    for (const decl of r.body.split(";")) {
      const colon = decl.indexOf(":");
      if (colon === -1) continue;
      const name = decl.slice(0, colon).trim();
      if (name.startsWith("--")) tokens[name] = decl.slice(colon + 1).trim();
    }
  }
  const actionRule = rules.find((r) => r.sel.split(",").map((s) => s.trim()).includes("#zs-action"));
  const sizeDecl = actionRule ? actionRule.body.split(";").map((s) => s.trim()).find((s) => s.startsWith("height:") || s.startsWith("min-height:")) : undefined;
  const sizePx = sizeDecl ? pxOf(sizeDecl, tokens) : Number.NaN;
  check("T5c CSS gives #zs-action a >=24px touch target (via --zs-control-h)",
    sizePx >= 24, { sizeDecl, tokens: { h: tokens["--zs-control-h"] }, sizePx });

  // Live Gemini sets pointer-events:none on .input-area-container. The bar is
  // injected INSIDE that container, so it must opt back in or Start is visible
  // but impossible to click (elementFromPoint lands on the site's input).
  const peRules = rules.filter((r) => /(?:^|,)\s*#zs-bar[\s.,:[{]/.test(r.sel) &&
    /pointer-events:\s*auto/.test(r.body));
  check("T5e injected bar re-enables pointer events inside a click-through composer",
    peRules.length > 0, { rules: peRules.map((r) => r.sel) });

  ui.fireClick(target);
  const targetExpanded = target.getAttribute("aria-expanded");
  ui.fireDocClick(ui.editor);
  ui.fireClick(sw);
  const switchExpanded = sw.getAttribute("aria-expanded");
  check("T5d menu triggers expose aria-expanded state when their popup is open",
    targetExpanded === "true" && switchExpanded === "true",
    { targetExpanded, switchExpanded });
}

// ── 6. Sidebar/drawer must not receive our band or its halo ─────────────────
function testDrawerHidesBandAndGlow() {
  let frameEl = null;
  const ui = makeUi({ provider: {
    overlayBlocking: () => true,
    composerFrame: () => frameEl,
  } });
  const bar = ui.q("zs-bar");
  const glow = ui.q("zs-composer-glow");
  const menu = ui.q("zs-menu");
  frameEl = ui.q("zs-target-btn"); // stub rect: 200x36, a valid composer frame
  const frame = ui.rafQueue[0];
  if (typeof frame === "function") frame();
  check("T6a open host drawer hides the toolbar",
    bar.style.display === "none", { display: bar.style.display });
  check("T6b open host drawer hides the composer glow",
    !!glow && glow.style.display === "none", { display: glow && glow.style.display });
  check("T6c open host drawer closes any menu", menu.hidden === true, menu.hidden);
}

(async () => {
  testStartPlacementAndClick();
  testStopLifecycle();
  testTargetMenu();
  testSwitchMenu();
  testAccessibilityAndTouch();
  testDrawerHidesBandAndGlow();
  console.log(`\n${passed} passed, ${failed} failed`);
  process.exitCode = failed ? 1 : 0;
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
