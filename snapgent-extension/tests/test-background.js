// Node smoke test for background.js (run: node test-background.js). Not shipped.
//
// Why this exists: the review of PR #3 asked for one specific guarantee that
// cannot be checked by reading the diff - a retried call_tool must never repeat
// a side effect that already happened. `send()` therefore reports whether the
// frame actually left the extension:
//
//   sent: false - it never reached the bridge (failed while waiting for the
//                 socket, or ws.send threw), so re-sending is safe.
//   sent: true  - the frame went out; the bridge may have executed the tool,
//                 so the caller must NOT silently retry a write.
//
// These tests drive the REAL send()/failAllPending() against a stub WebSocket,
// so the behaviour is pinned to the code that ships rather than a copy of it.
const fs = require("fs");

const ok = (name, cond, detail) => {
  console.log((cond ? "PASS" : "FAIL") + "  " + name, cond ? "" : (detail ?? ""));
  if (!cond) process.exitCode = 1;
};

// ── Minimal chrome + WebSocket stubs ───────────────────────────────────────
const listeners = [];
const createdAlarms = [];
const alarmListeners = [];
const noEvent = { addListener: () => {} };
// Map-backed local storage; seeded cadence slot must be in place BEFORE
// background.js evaluates below so cadenceReady hydrates it (see section 7).
const store = new Map([["zsSendNextAt", { rudder: Date.now() + 20000 }]]);
let storageSetThrows = false;
global.chrome = {
  runtime: {
    onMessage: { addListener: (fn) => listeners.push(fn) },
    onStartup: noEvent,
    onInstalled: noEvent,
    sendMessage: () => Promise.resolve(),
  },
  tabs: { query: (_f, cb) => cb && cb([]), sendMessage: () => Promise.resolve() },
  storage: { local: {
    get: (k, cb) => {
      const v = typeof k === "string" ? { [k]: store.get(k) }
        : Array.isArray(k) ? Object.fromEntries(k.map((x) => [x, store.get(x)]))
          : Object.fromEntries(store);
      if (cb) cb(v);
      return Promise.resolve(v);
    },
    set: (obj, cb) => {
      if (storageSetThrows) throw new Error("storage set boom");
      for (const [k, v] of Object.entries(obj || {})) store.set(k, v);
      if (cb) cb();
      return Promise.resolve();
    },
  } },
  alarms: {
    create: (name, info) => createdAlarms.push({ name, info }),
    onAlarm: { addListener: (fn) => alarmListeners.push(fn) },
    clear: () => {},
  },
};

// A WebSocket that never opens and never delivers: lets us exercise the
// "waiting for a connection" path deterministically.
class DeadSocket {
  static OPEN = 1;
  constructor() {
    this.readyState = 0;
    DeadSocket.last = this;
  }
  send() {
    throw new Error("send on a closed socket");
  }
  close() {}
  addEventListener() {}
}
global.WebSocket = DeadSocket;

// background.js runs as an IIFE-less module body; evaluate it and grab the
// internals we need through a trailing export hook.
//
// ZSGuard is injected here exactly as the worker gets it via importScripts, so
// the heartbeat in the test runs the same rule the service worker runs.
const guardSrc = fs.readFileSync(__dirname + "/../core/guard.js", "utf8");
const ZSGuard = (0, eval)(guardSrc + "\n; ZSGuard;"); // NOSONAR test only: own local guard.js read from disk, no external input
// background.js loads core/pairing.js for the handshake URL and close
// classification; inject it here so no importScripts is needed in Node.
const pairingSrc = fs.readFileSync(__dirname + "/../core/pairing.js", "utf8");
const ZSPairing = (0, eval)(pairingSrc + "\n; ZSPairing;"); // NOSONAR test only: own local pairing.js read from disk, no external input
const src = fs.readFileSync(__dirname + "/../background.js", "utf8");
const internals = new Function( // NOSONAR test only: own local background.js read from disk, no external input
  "chrome",
  "WebSocket",
  "ZSGuard",
  "ZSPairing",
  src + "\n; return { send, failAllPending, pending, routeFor, markProviderLimited, isProviderLimited, limitCooldownMs, setConnected: (v) => { connected = v; }, setWs: (w) => { ws = w; } };"
)(global.chrome, global.WebSocket, ZSGuard, ZSPairing);

const { send, failAllPending, pending, routeFor, markProviderLimited, isProviderLimited,
  limitCooldownMs } = internals;

(async () => {
  // ── 1. Nothing connected: the request never left ─────────────────────────
  // waitForConnection runs for CONNECT_WAIT_MS, so keep this short by using a
  // fast probe type (CONNECT_WAIT_MS is 2500, well inside a test budget).
  {
    const t0 = Date.now();
    const r = await send({ type: "ping" }, 2000);
    ok("unconnected socket reports disconnected", r.ok === false && r.kind === "disconnected");
    ok("unconnected socket is NOT marked sent", r.sent === false);
    ok("the wait is bounded by CONNECT_WAIT_MS", Date.now() - t0 < 6000);
  }

  // ── 2. Frame went out, then the socket died ──────────────────────────────
  // This is the dangerous case: the bridge may already have run the tool.
  {
    const live = { readyState: 1, send: () => {}, close: () => {} };
    internals.setConnected(true);
    internals.setWs(live);
    const p = send({ type: "call_tool", name: "write_file", arguments: { path: "a.txt" } }, 5000);
    // Let send() register the pending entry before failing it.
    await new Promise((r) => setTimeout(r, 10));
    ok("a delivered request is pending", pending.size === 1);
    const [entry] = [...pending.values()];
    ok("the pending entry records that it was sent", entry.sent === true);
    failAllPending("connection lost");
    const r = await p;
    ok("dropped mid-flight reports disconnected", r.kind === "disconnected");
    ok("dropped mid-flight IS marked sent (no blind retry)", r.sent === true);
  }

  // ── 3. ws.send throws: nothing reached the bridge ────────────────────────
  {
    const throwing = {
      readyState: 1,
      send: () => { throw new Error("boom"); },
      close: () => {},
    };
    internals.setConnected(true);
    internals.setWs(throwing);
    const r = await send({ type: "call_tool", name: "list_dir", arguments: {} }, 5000);
    ok("a failed ws.send reports disconnected", r.kind === "disconnected");
    ok("a failed ws.send is NOT marked sent (safe to retry)", r.sent === false);
    ok("the failed entry is cleaned out of pending", pending.size === 0);
  }

  // ── 3b. Usage-limit aware routing ───────────────────────────────────────
  {
    ok("a plain error does not mark a provider limited",
      markProviderLimited("deepseek", "bridge offline") === false);
    ok("a stated seconds cooldown is honoured",
      limitCooldownMs("Rate limit reached. You can send your next request in 31 s.") === 31000);
    ok("a stated minutes cooldown is honoured",
      limitCooldownMs("try again in 2 minutes") === 120000);
    ok("a stated compound minutes+seconds cooldown is summed",
      limitCooldownMs("You can send your next request in 2 min 30 s") === 150000);
    ok("a stated compound cooldown wins over the ptero hourly branch",
      limitCooldownMs("Hourly token limit reached. You can send your next request in 2 min 30 s.", "ptero") === 150000);
    ok("compound stated cooldowns over the old 5-min config cap are honoured (bg no cap)",
      limitCooldownMs("try again in 7 min 9 s") === 429000 &&
      limitCooldownMs("try again in 21 min 6 s") === 1266000);
    ok("a stated hours cooldown is honoured uncapped in background",
      limitCooldownMs("reset in 4 hours") === 14400000 &&
      limitCooldownMs("try again in 1 hour 30 min") === 5400000);
    ok("stated cooldown sums only the first adjacent cluster (restated duration not double-counted)",
      limitCooldownMs("You can send your next request in 2 min 30 s. You can send your next request in 2 min 30 s.") === 150000 &&
      limitCooldownMs("try again in 2 min, and 30 s") === 150000);
    ok("a cooldown with no stated time defaults to one hour",
      limitCooldownMs("quota exceeded") === 60 * 60 * 1000);
    ok("a rate-limit error marks the provider limited",
      markProviderLimited("deepseek", "429 Too Many Requests") === true);
    ok("limited provider is flagged",
      isProviderLimited("deepseek") === true);
    const routed = routeFor({ modelTier: "light" });
    ok("limited provider is dropped from the tier chain",
      routed && !routed.providers.includes("deepseek"));
    ok("another provider remains in the chain",
      routed && routed.providers.includes("gemini"));
    const pinned = routeFor({ provider: "deepseek" });
    ok("a limited pinned provider fails fast (empty chain, no submit)",
      pinned && pinned.providers.length === 0);
    const pinnedTab = routeFor({ provider: "gemini", tabId: 42, tabUrl: "/u/2/app" });
    ok("tab pin hints survive routing to tabForRoute",
      pinnedTab && pinnedTab.tabId === 42 && pinnedTab.tabUrl === "/u/2/app", pinnedTab);
    // ── 3b2. Rudder treated like others; Ptero sideline until next hour ──
    ok("rudder is marked limited after a limit-shaped error (no exemption)",
      markProviderLimited("rudder", "429 Too Many Requests: quota exceeded") === true &&
      isProviderLimited("rudder") === true);
    ok("rudder is dropped from the light chain after a limit-shaped error",
      !routeFor({ modelTier: "light" }).providers.includes("rudder"));
    ok("ptero hourly error marks ptero limited",
      markProviderLimited("ptero", "Hourly token limit reached (1,000,000 tokens per hour).") === true &&
      isProviderLimited("ptero") === true);
    const pteroNow = Date.now();
    const pteroCd = limitCooldownMs("Hourly token limit reached (1,000,000 tokens per hour).", "ptero");
    const pteroInto = pteroNow % 3600000;
    const pteroExpected = pteroInto === 0 ? 1000 : 3600000 - pteroInto + 1000;
    ok("ptero first-hit sideline is untilNextHour (no 10s start, no 5-min cap)",
      Math.abs(pteroCd - pteroExpected) < 10000, { pteroCd, pteroExpected });
    ok("ptero pinned route fails fast while limited",
      routeFor({ provider: "ptero" }).providers.length === 0);
    for (const id of ["gemini", "qwen", "glm", "mistral"]) markProviderLimited(id, "quota exceeded");
    ok("all-limited light chain fails fast (empty, original chain not kept)",
      routeFor({ modelTier: "light" }).providers.length === 0);
  }

  // ── 4. Ping has a real case in the dispatcher ────────────────────────────
  // Before the fix, bg({type:"ping"}) fell through to `default:` and answered
  // {ok:false,error:"unknown message"}, which every caller reads as "bridge
  // down" even though a manual ping answered in 1 ms.
  {
    ok("the dispatcher registered a listener", listeners.length > 0);
    const handler = listeners[0];
    const reply = await new Promise((resolve) => {
      // Bridge is disconnected: the honest answer is ok:false with a kind, NOT
      // an "unknown message" error from the default branch.
      handler({ type: "ping" }, {}, resolve);
      setTimeout(() => resolve({ timedOut: true }), 9000);
    });
    ok("ping is a known message type", !(reply && reply.error === "unknown message"));
    ok("ping answers a structured failure when the bridge is down",
      reply && (reply.ok === true || typeof reply.kind === "string"));
  }

  // ── 5. MV3 keepalive alarm (zs-keepalive, 30s) ───────────────────────────
  {
    const ka = createdAlarms.find((a) => a.name === "zs-keepalive");
    ok("zs-keepalive alarm is registered on startup", !!ka);
    ok("zs-keepalive alarm fires every 30 seconds (0.5 min)",
      ka && ka.info && ka.info.periodInMinutes === 0.5);
    ok("chrome.alarms.onAlarm listener is registered", alarmListeners.length > 0);
    const sent = [];
    const live = { readyState: 1, send: (s) => sent.push(JSON.parse(s)), close: () => {} };
    internals.setConnected(true);
    internals.setWs(live);
    alarmListeners[0]({ name: "unrelated" });
    ok("unrelated alarm does not send a keepalive ping", sent.length === 0);
    alarmListeners[0]({ name: "zs-keepalive" });
    ok("zs-keepalive alarm sends a ping frame when connected",
      sent.length === 1 && sent[0].type === "ping" && typeof sent[0].id === "string" && sent[0].id.startsWith("ka-"));
  }

  // ── 6. a2a_chunk forwarding to bridge ────────────────────────────────────
  {
    const handler = listeners[0];
    const sent = [];
    const live = { readyState: 1, send: (s) => sent.push(JSON.parse(s)), close: () => {} };
    internals.setConnected(true);
    internals.setWs(live);
    const reply = await new Promise((resolve) => {
      handler({ type: "a2a_chunk", promptId: "p-chunk-1", text: "hello delta" }, {}, resolve);
    });
    ok("a2a_chunk replies ok:true", reply && reply.ok === true);
    ok("a2a_chunk forwards a prompt_chunk frame to the bridge",
      sent.length === 1 &&
      sent[0].type === "prompt_chunk" &&
      sent[0].prompt_id === "p-chunk-1" &&
      sent[0].text === "hello delta");

    sent.length = 0;
    const emptyReply = await new Promise((resolve) => {
      handler({ type: "a2a_chunk", promptId: "p-chunk-1", text: "" }, {}, resolve);
    });
    ok("empty a2a_chunk still replies ok:true", emptyReply && emptyReply.ok === true);
    ok("empty a2a_chunk does not emit a bridge frame", sent.length === 0);
  }

  // ── 7. Global per-provider send cadence gate ─────────────────────────────
  // Rudder is seeded (now+20000 at harness setup) so its first acquire pins
  // hydration; the simultaneous pair therefore runs on ptero. Both providers
  // exercise the same synchronous stamp path.
  {
    const handler = listeners[0];
    const acquire = (provider) => new Promise((resolve) => {
      handler({ type: "zs-acquire-send-slot", provider }, {}, resolve);
    });

    const t0 = Date.now();
    const seeded = await acquire("rudder");
    ok("hydrate: seeded rudder slot delays first acquire (waitMs>10000)",
      seeded && seeded.ok === true && seeded.waitMs > 10000, seeded);
    ok("acquire reports gapMs in [5000,15000] and slotEpoch = start + waitMs",
      seeded && seeded.gapMs >= 5000 && seeded.gapMs <= 15000 &&
      seeded.slotEpoch - t0 >= seeded.waitMs && seeded.slotEpoch - t0 < seeded.waitMs + 1000,
      seeded);

    const p1 = acquire("ptero");
    const p2 = acquire("ptero");
    const pair = await Promise.all([p1, p2]);
    const waits = pair.map((r) => r && r.waitMs).sort((a, b) => a - b);
    ok("simultaneous acquires: first waitMs≈0 (<1000), second in [5000,15000]",
      pair.every((r) => r && r.ok === true) && waits[0] < 1000 && waits[1] >= 5000 && waits[1] <= 15000,
      pair);
    ok("independence: ptero first acquire ≈0 despite rudder stamp",
      pair.every((r) => r && r.ok === true) && waits[0] < 1000, pair);
    const persisted = store.get("zsSendNextAt") || {};
    ok("acquire persists zsSendNextAt for gated providers",
      typeof persisted.rudder === "number" && typeof persisted.ptero === "number", persisted);

    const ungated = await acquire("deepseek");
    ok("deepseek acquire is not gated", ungated && ungated.ok === false && ungated.error === "not gated", ungated);

    storageSetThrows = true;
    const afterThrow = await acquire("rudder");
    storageSetThrows = false;
    ok("storage set throws: still ok:true with correct waitMs (seeded slot + gap)",
      afterThrow && afterThrow.ok === true &&
      afterThrow.waitMs >= seeded.waitMs + 4000 && afterThrow.waitMs <= seeded.waitMs + seeded.gapMs + 1000,
      afterThrow);
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
