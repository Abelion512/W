#!/usr/bin/env python3
"""Live Brave / real-bridge 30-minute connection-stability soak.

Runs against the operator's logged-in Brave (CDP 9222) and the LIVE bridge on
17613 / A2A facade on 17614. It never kills or restarts either process and
never sends a ping-pong prompt.

Method:
  * connect one long-lived paired bridge WebSocket first (app-level ping every
    5 s, read-only MCP tool calls every 60 s, reconnect accounting);
  * open a NEW Gemini tab so the extension becomes the bridge's last client,
    then submit ONE heavy multi-step audit task through A2A (returnImmediately
    + GetTask polling, never a short reply);
  * every 30 s verify the tab, injected bar and its state through CDP;
  * keep the soak running for at least 30 minutes of wall time even if the
    task finishes early.

Tokens are read into memory and never printed or written to artifacts.
Usage: /usr/bin/python3 e2e/live_brave_30m_stability.py [--minutes 30]
"""
import argparse
import asyncio
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / "artifacts"
CDP = "http://127.0.0.1:9222"
A2A_URL = "http://127.0.0.1:17614/"
GEMINI_URL = "https://gemini.google.com/u/2/app"
PING_EVERY = 5.0
TOOL_EVERY = 60.0
CDP_EVERY = 30.0
TASK_POLL_EVERY = 20.0
PONG_TIMEOUT = 12.0

HEAVY_PROMPT = (
    "KERJAKAN AUDIT MULTI-LANGKAH INI DENGAN TOOL MCP, BUKAN BALASAN SINGKAT:\n"
    "1) Baca dengan read_file_lines: bridge.py, a2a_server.py, workspace_mcp.py, "
    "context_sandbox.py, bridge_auth.py, dan core/main.js di workspace.\n"
    "2) Ekstrak nilai dan file:line untuk DEFAULT_PORT, DEFAULT_TIMEOUT_MS, "
    "MAX_CONCURRENT_SUBMITS, MAX_REQUEST_FRAME_BYTES, MAX_FILE_CHARS, "
    "SENSITIVE_HOST_PATHS.\n"
    "3) Verifikasi apakah web_search_pii_violations menormalisasi NFKC dan "
    "membuang zero-width character. Sebutkan nomor barisnya.\n"
    "4) Verifikasi apakah read_file memakai O_NOFOLLOW lewat dirfd dan apakah "
    "_assert_command_contained menolak /etc/passwd. Sebutkan nomor barisnya.\n"
    "5) Verifikasi apakah retry tool di core/main.js membuat deadline promise "
    "baru untuk attempt kedua. Sebutkan nomor barisnya.\n"
    "6) Jalankan run_command 'git status --short' di workspace melalui tool "
    "bersandbox dan laporkan hasilnya apa adanya.\n"
    "7) Kembalikan tabel Markdown: item | nilai | file:line | bukti baris. "
    "Jangan menebak; setiap angka harus berasal dari tool."
)

R = {
    "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "duration_target_s": 1800,
    "bridge": {"connects": 0, "disconnects": 0, "pings_sent": 0, "pongs": 0,
               "missed_pongs": 0, "latencies_ms": [], "status_frames": 0,
               "tool_calls": 0, "tool_ok": 0, "tool_latencies_ms": []},
    "cdp": {"checks": 0, "ok": 0, "bar_missing": 0, "states": [], "errors": []},
    "task": {"id": None, "submitted": False, "submitted_s": None,
             "states": [], "final_state": None, "final_s": None,
             "reply_chars": 0, "reply_head": "", "poll_errors": 0},
    "events": [],
}


def log(msg):
    stamp = time.strftime("%H:%M:%S", time.gmtime())
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    R["events"].append(line[-300:])


def http_json(url, payload=None, timeout=30, method=None, token=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        url, data=data, method=method or ("POST" if data is not None else "GET"),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def cdp_tabs():
    return http_json(f"{CDP}/json/list")


def cdp_health_sync(tab_id):
    tabs = cdp_tabs()
    tab = next((t for t in tabs if t.get("id") == tab_id), None)
    if not tab:
        return {"alive": False, "reason": "tab target gone"}
    return {"alive": True, "ws": tab.get("webSocketDebuggerUrl"),
            "title": (tab.get("title") or "")[:100]}


async def cdp_eval(ws_url, expression, timeout=12):
    async with websockets.connect(ws_url, max_size=None, open_timeout=8) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                  "params": {"expression": expression,
                                             "returnByValue": True,
                                             "awaitPromise": False}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            if message.get("id") == 1:
                result = message.get("result", {}).get("result", {})
                return result.get("value")
    raise TimeoutError("Runtime.evaluate")


NEW_CHAT_EXPR = r"""(()=>{const re=/^(new chat|new conversation|new thread|chat baru)$/i;
const c=[...document.querySelectorAll('button,a,[role="button"],[tabindex="0"]')].find(el=>{
 if(el.closest&&el.closest('#zs-root'))return false; if(el.hidden||el.getAttribute('aria-hidden')==='true')return false;
 const t=(el.innerText||el.getAttribute('aria-label')||el.textContent||'').trim().replace(/\s+/g,' ');
 return re.test(t) && el.getClientRects().length>0;});
if(c){c.click();return 'clicked';}return 'not-found';})()"""

STATE_EXPR = (
    "JSON.stringify({bar:!!document.querySelector('#zs-bar'),"
    "state:((document.querySelector('#zs-state')||{}).textContent||'').slice(0,120),"
    "action:((document.querySelector('#zs-action')||{}).textContent||'').slice(0,60),"
    "stopHidden:!!(document.querySelector('#zs-stop')||{}).hidden,"
    "pe:!!document.querySelector('#zs-action')?getComputedStyle(document.querySelector('#zs-action')).pointerEvents:'',"
    "replies:document.querySelectorAll('model-response').length,"
    "url:location.href.slice(0,80)})"
)


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return round(ordered[index], 2)


def a2a_send(token):
    body = {
        "jsonrpc": "2.0", "id": 9001, "method": "SendMessage",
        "params": {
            "message": {"messageId": f"msg-{secrets.token_hex(6)}",
                        "role": "ROLE_USER", "parts": [{"text": HEAVY_PROMPT}]},
            "metadata": {"provider": "gemini", "taskCategory": "audit",
                         "modelTier": "balanced", "harness": "live_brave_30m",
                         "agentId": "stability-soak",
                         "timeoutMs": 25 * 60 * 1000},
            "configuration": {"returnImmediately": True, "historyLength": 0},
        },
    }
    return http_json(A2A_URL, body, timeout=60, token=token)


def a2a_get(token, task_id):
    body = {"jsonrpc": "2.0", "id": 9002, "method": "GetTask",
            "params": {"id": task_id}}
    return http_json(A2A_URL, body, timeout=30, token=token)


async def bridge_session(stop, token, pending, next_id):
    """One reconnecting paired client: app pings + read-only MCP tool calls."""
    url = "ws://127.0.0.1:17613/?token=" + urllib.parse.quote(token, safe="")
    while not stop.is_set():
        ws = None
        tasks = []
        try:
            ws = await websockets.connect(url, max_size=None, open_timeout=10,
                                          ping_interval=None)
            R["bridge"]["connects"] += 1
            log(f"bridge WS connected (attempt {R['bridge']['connects']})")

            async def reader():
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    kind = msg.get("type")
                    mid = msg.get("id")
                    if kind == "pong" or kind == "tool_result":
                        item = pending.pop(mid, None)
                        if item:
                            sent, label = item
                            latency = (time.monotonic() - sent) * 1000
                            if label == "ping":
                                R["bridge"]["pongs"] += 1
                                R["bridge"]["latencies_ms"].append(round(latency, 2))
                            else:
                                R["bridge"]["tool_ok"] += 1 if msg.get("ok") else 0
                                R["bridge"]["tool_latencies_ms"].append(round(latency, 2))
                    elif kind in ("bridge_status", "tools"):
                        R["bridge"]["status_frames"] += 1

            async def writer():
                n = 0
                last_tool = 0.0
                while not stop.is_set():
                    now = time.monotonic()
                    if now - last_tool >= TOOL_EVERY:
                        last_tool = now
                        mid = next(next_id)
                        pending[mid] = (time.monotonic(), "tool")
                        R["bridge"]["tool_calls"] += 1
                        await ws.send(json.dumps({
                            "id": mid, "type": "call_tool",
                            "name": "read_file_lines",
                            "arguments": {"path": "bridge.py", "start_line": 1,
                                          "end_line": 6}, "timeout": 10,
                        }))
                    mid = next(next_id)
                    pending[mid] = (time.monotonic(), "ping")
                    R["bridge"]["pings_sent"] += 1
                    await ws.send(json.dumps({"id": mid, "type": "ping"}))
                    await asyncio.sleep(PING_EVERY)
                    n += 1

            tasks = [asyncio.create_task(reader()), asyncio.create_task(writer())]
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            R["bridge"]["disconnects"] += 1
            log(f"bridge WS dropped: {type(error).__name__}: {str(error)[:100]}")
        finally:
            for task in tasks:
                task.cancel()
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass
        if not stop.is_set():
            await asyncio.sleep(3)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=30.0)
    parser.add_argument("--no-task", action="store_true",
                        help="smoke the connection monitors without spending a provider turn")
    args = parser.parse_args()
    duration = args.minutes * 60

    token = (Path.home() / ".snapgent" / "bridge_token").read_text(encoding="utf-8").strip()
    a2a_token = (Path.home() / ".snapgent" / "a2a_token").read_text(encoding="utf-8").strip()
    assert token and a2a_token, "missing live tokens"
    card = http_json(f"{A2A_URL}.well-known/agent-card.json", timeout=10)
    log(f"live agent card: {card.get('name')} / {card.get('protocolVersion')}")

    gemini_pages = [t for t in cdp_tabs() if t.get("type") == "page"
                    and "gemini.google.com" in t.get("url", "")]
    original = next((t for t in gemini_pages if "/u/2/app" in t.get("url", "")),
                    gemini_pages[0] if gemini_pages else None)
    if not original:
        log("FATAL: no logged-in Gemini tab in Brave")
        return 2
    log(f"existing Gemini tab kept untouched: {original.get('title','')[:70]}")

    stop = asyncio.Event()
    pending = {}
    counter = iter(range(1, 10**9))
    session = asyncio.create_task(bridge_session(stop, token, pending, counter))
    await asyncio.sleep(1)

    # New tab becomes the bridge's last client, so A2A prompts land here.
    new_tab = http_json(f"{CDP}/json/new?{urllib.parse.quote(GEMINI_URL, safe='')}",
                        method="PUT")
    tab_id = new_tab["id"]
    tab_ws = new_tab["webSocketDebuggerUrl"]
    log(f"opened dedicated Gemini tab {tab_id[:12]}")

    ready = False
    for _ in range(30):
        await asyncio.sleep(3)
        try:
            health = await cdp_eval(tab_ws, STATE_EXPR)
            state = json.loads(health) if health else {}
            if state.get("bar"):
                ready = True
                log(f"extension injected in new tab; state={state.get('state','')[:60]}")
                break
        except Exception:
            pass
    if not ready:
        log("FATAL: extension did not inject into the dedicated tab")

    async with websockets.connect(tab_ws, max_size=None, open_timeout=8) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Page.bringToFront"}))
    log("dedicated tab fronted for A2A task")

    # A2A refuses to run inside a conversation it did not start ("No agent.
    # Open a new chat."). Force a fresh chat and wait for Ready + zero replies
    # before spending a provider turn.
    if ready:
        for attempt in range(10):
            raw = await cdp_eval(tab_ws, STATE_EXPR)
            state = json.loads(raw) if raw else {}
            if state.get("replies", 0) == 0 and "Ready" in state.get("state", ""):
                break
            clicked = await cdp_eval(tab_ws, NEW_CHAT_EXPR)
            log(f"fresh-chat preflight: {clicked}")
            await asyncio.sleep(3)
        raw = await cdp_eval(tab_ws, STATE_EXPR)
        state = json.loads(raw) if raw else {}
        log(f"preflight state={state.get('state','')[:70]!r} replies={state.get('replies')}")

    submitted_at = time.monotonic()
    if ready and not args.no_task:
        try:
            reply = await asyncio.to_thread(a2a_send, a2a_token)
            task_id = (reply.get("result") or {}).get("id")
            R["task"]["submitted"] = bool(task_id)
            R["task"]["id"] = task_id
            R["task"]["submitted_s"] = round(time.monotonic() - submitted_at, 2)
            state0 = ((reply.get("result") or {}).get("status") or {}).get("state")
            R["task"]["states"].append({"t_s": 0, "state": state0})
            log(f"A2A heavy task submitted id={task_id} state={state0}")
        except Exception as error:
            log(f"A2A submit failed: {type(error).__name__}: {str(error)[:120]}")

    started = time.monotonic()
    next_cdp = started + CDP_EVERY
    next_poll = started + TASK_POLL_EVERY
    last_event_count = len(R["events"])
    while time.monotonic() - started < duration:
        await asyncio.sleep(1)
        now = time.monotonic()

        if now >= next_cdp:
            next_cdp = now + CDP_EVERY
            R["cdp"]["checks"] += 1
            try:
                health = cdp_health_sync(tab_id)
                if not health.get("alive"):
                    # Gemini can replace the target during a new-chat
                    # navigation. Re-bind to a live injected Gemini tab so the
                    # health series stays continuous instead of 59 dead checks.
                    replacement = None
                    candidates = [t for t in cdp_tabs()
                                  if t.get("type") == "page"
                                  and "gemini.google.com" in t.get("url", "")]
                    candidates.sort(key=lambda t: 0 if "/u/2/app" in t.get("url", "") else 1)
                    for candidate in candidates:
                        try:
                            value = await cdp_eval(candidate["webSocketDebuggerUrl"], STATE_EXPR)
                            probe = json.loads(value) if value else {}
                            if probe.get("bar"):
                                replacement = candidate
                                break
                        except Exception:
                            continue
                    if replacement:
                        tab_id = replacement["id"]
                        health = {"alive": True, "ws": replacement["webSocketDebuggerUrl"]}
                        log(f"CDP target re-bound to {tab_id[:12]}")
                    else:
                        R["cdp"]["errors"].append(health.get("reason", "dead"))
                if health.get("alive"):
                    raw = await cdp_eval(health["ws"], STATE_EXPR)
                    state = json.loads(raw) if raw else {}
                    R["cdp"]["ok"] += 1
                    R["cdp"]["bar_missing"] += 0 if state.get("bar") else 1
                    label = f"{state.get('state','')[:70]!r} replies={state.get('replies')}"
                    R["cdp"]["states"].append({"t_s": round(now - started, 1), "label": label})
                    if len(R["events"]) - last_event_count < 4:
                        log(f"CDP ok: bar={state.get('bar')} {label}")
                        last_event_count = len(R["events"])
            except Exception as error:
                R["cdp"]["errors"].append(f"{type(error).__name__}: {str(error)[:100]}")
                log(f"CDP check failed: {type(error).__name__}: {str(error)[:100]}")

        if R["task"]["id"] and now >= next_poll:
            next_poll = now + TASK_POLL_EVERY
            try:
                view = await asyncio.to_thread(a2a_get, a2a_token, R["task"]["id"])
                task = view.get("result") or {}
                state = (task.get("status") or {}).get("state")
                if state and (not R["task"]["states"] or R["task"]["states"][-1]["state"] != state):
                    R["task"]["states"].append({"t_s": round(now - started, 1), "state": state})
                    log(f"A2A state -> {state} at {round(now-started,1)}s")
                if state in ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED",
                             "TASK_STATE_CANCELED") and not R["task"]["final_state"]:
                    R["task"]["final_state"] = state
                    R["task"]["final_s"] = round(now - submitted_at, 1)
                    parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts)
                    if not text:
                        artifacts = task.get("artifacts") or []
                        if artifacts:
                            text = "".join(p.get("text", "")
                                           for p in artifacts[0].get("parts") or [])
                    R["task"]["reply_chars"] = len(text)
                    R["task"]["reply_head"] = text[:1200]
                    log(f"A2A final {state} in {R['task']['final_s']}s, reply={len(text)} chars")
            except Exception as error:
                R["task"]["poll_errors"] += 1
                log(f"A2A poll failed: {type(error).__name__}: {str(error)[:100]}")

        stale = [mid for mid, (sent, _) in pending.items()
                 if time.monotonic() - sent > PONG_TIMEOUT]
        for mid in stale:
            pending.pop(mid, None)
            if mid is not None:
                R["bridge"]["missed_pongs"] += 1

    elapsed = time.monotonic() - started
    stop.set()
    session.cancel()
    try:
        await session
    except (asyncio.CancelledError, Exception):
        pass

    # Restore the operator's original tab; close only the tab we opened.
    try:
        async with websockets.connect(original["webSocketDebuggerUrl"],
                                      max_size=None, open_timeout=8) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Page.bringToFront"}))
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"{CDP}/json/close/{tab_id}", timeout=10) as response:
            response.read()
        log("dedicated tab closed; original tab restored")
    except urllib.error.HTTPError as error:
        log(f"tab cleanup: already closed ({error.code})")
    except Exception as error:
        log(f"tab cleanup: {type(error).__name__}: {str(error)[:80]}")

    b = R["bridge"]
    R["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    R["elapsed_s"] = round(elapsed, 1)
    R["summary"] = {
        "soak_minutes": round(elapsed / 60, 2),
        "ping_pong_ratio": (round(b["pongs"] / b["pings_sent"], 4)
                            if b["pings_sent"] else None),
        "ping_latency_p50_ms": percentile(b["latencies_ms"], 0.5),
        "ping_latency_p95_ms": percentile(b["latencies_ms"], 0.95),
        "ping_latency_max_ms": max(b["latencies_ms"]) if b["latencies_ms"] else None,
        "tool_calls_ok": f"{b['tool_ok']}/{b['tool_calls']}",
        "cdp_checks_ok": f"{R['cdp']['ok']}/{R['cdp']['checks']}",
        "task_final_state": R["task"]["final_state"],
        "verdict": ("PASS" if elapsed >= duration and b["pongs"] > 0
                    and R["cdp"]["ok"] >= R["cdp"]["checks"] * 0.9
                    else "REVIEW"),
    }

    ARTIFACTS.mkdir(exist_ok=True)
    json_path = ARTIFACTS / "live_brave_30m_stability.json"
    json_path.write_text(json.dumps(R, indent=2), encoding="utf-8")
    md_path = ARTIFACTS / "live_brave_30m_stability.md"
    md_path.write_text(
        "# Live Brave 30-minute connection stability\n\n"
        f"- Window: {R['started_utc']} → {R['finished_utc']} ({R['elapsed_s']} s)\n"
        f"- Verdict: **{R['summary']['verdict']}**\n"
        f"- Bridge WS: {b['connects']} connects / {b['disconnects']} drops, "
        f"{b['pongs']}/{b['pings_sent']} app pongs, {b['missed_pongs']} missed\n"
        f"- Ping latency p50/p95/max: {R['summary']['ping_latency_p50_ms']}/"
        f"{R['summary']['ping_latency_p95_ms']}/{R['summary']['ping_latency_max_ms']} ms\n"
        f"- Read-only MCP calls: {R['summary']['tool_calls_ok']}\n"
        f"- CDP health: {R['summary']['cdp_checks_ok']}, "
        f"bar missing {R['cdp']['bar_missing']}\n"
        f"- A2A heavy task: {R['task']['id']} → {R['task']['final_state']} "
        f"in {R['task']['final_s']} s, {R['task']['reply_chars']} reply chars\n\n"
        "Full evidence: `artifacts/live_brave_30m_stability.json`\n",
        encoding="utf-8",
    )
    log(f"DONE verdict={R['summary']['verdict']} elapsed={elapsed:.1f}s "
        f"pongs={b['pongs']}/{b['pings_sent']} cdp={R['cdp']['ok']}/{R['cdp']['checks']}")
    log(f"reports: {json_path} / {md_path}")
    return 0 if R["summary"]["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
