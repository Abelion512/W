#!/usr/bin/env python3
"""Live: Hermes A2A plugin must route a hard task to the pinned Brave tab.

Uses the PATCHED Hermes plugin (`plugins/platforms/a2a/tools.py`) and sends
metadata {provider, tabId, tabUrl} so the new routeFor pin hints are exercised.
Verifies the task lands on that exact tab and reaches a terminal state.
"""
import asyncio
import json
import secrets
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

CDP = "http://127.0.0.1:9222"
GEMINI = "https://gemini.google.com/u/2/app"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, "/home/abelion/.hermes/hermes-agent")
from plugins.platforms.a2a import tools  # noqa: E402

STATE = """(()=>{const s=document.querySelector('#zs-state'),b=document.querySelector('#zs-action');
return JSON.stringify({state:s?s.textContent:'',action:b?b.textContent:'',
replies:document.querySelectorAll('model-response').length,
bar:!!document.querySelector('#zs-bar')});})()"""


def http_json(url, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


async def cdp(ws_url, method, params=None, ident=1):
    async with websockets.connect(ws_url, max_size=None, open_timeout=8) as ws:
        await ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
            if msg.get("id") == ident:
                return msg.get("result", msg.get("error"))
    raise TimeoutError(method)


async def state(ws_url):
    raw = await cdp(ws_url, "Runtime.evaluate",
                    {"expression": STATE, "returnByValue": True})
    value = (raw.get("result") or {}).get("value") if isinstance(raw, dict) else None
    return json.loads(value) if value else {}


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {str(detail)[:220]}", flush=True)
    return bool(ok)


async def numeric_tab_id(marker):
    tabs = json.load(urllib.request.urlopen(f"{CDP}/json/list"))
    for t in tabs:
        if t.get("type") != "service_worker" or not str(t.get("url", "")).endswith("/background.js"):
            continue
        expr = ("new Promise(res=>chrome.tabs.query({url:'https://gemini.google.com/*'},"
                f" ts=>{{const t=ts.find(x=>(x.url||'').includes('{marker}'));res(t?t.id:-1)}}))")
        async with websockets.connect(t["webSocketDebuggerUrl"], max_size=None, open_timeout=8) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                      "params": {"expression": expr, "awaitPromise": True,
                                                 "returnByValue": True}}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if msg.get("id") == 1:
                    value = (msg.get("result", {}).get("result") or {}).get("value")
                    return int(value) if value and int(value) > 0 else None
    return None


async def main():
    marker = "ZSPIN" + secrets.token_hex(4).upper()
    url = GEMINI + "#" + marker
    req = urllib.request.Request(f"{CDP}/json/new?{urllib.parse.quote(url, safe='')}",
                                 method="PUT")
    tab = json.loads(urllib.request.urlopen(req).read())
    tab_id = tab["id"]
    ws_url = tab["webSocketDebuggerUrl"]
    chrome_tab_id = None
    for _ in range(15):
        await asyncio.sleep(1)
        chrome_tab_id = await numeric_tab_id(marker)
        if chrome_tab_id:
            break
    print(f"CDP target {tab_id[:12]} -> Chrome tab id {chrome_tab_id}", flush=True)
    await cdp(ws_url, "Page.bringToFront")
    ready = None
    for _ in range(30):
        await asyncio.sleep(2)
        s = await state(ws_url)
        if s.get("bar") and "Ready" in s.get("state", ""):
            ready = s
            break
    check("pinned tab booted fresh and Ready", bool(ready), ready)
    if not ready:
        return 1

    prompt = (
        "TUGAS AUDIT VIA MCP (bukan balasan singkat): 1) baca bridge.py dan "
        "snapgent-extension/core/main.js dengan read_file_lines; 2) sebutkan "
        "file:line untuk MAX_REQUEST_FRAME_BYTES dan watchdog retry; 3) jalankan "
        "run_command 'git rev-parse --abbrev-ref HEAD'; 4) kembalikan tabel "
        "Markdown: item | nilai | file:line. Jangan menebak."
    )
    metadata = {"provider": "gemini", "modelTier": "balanced",
                "tabId": chrome_tab_id, "tabUrl": marker,
                "timeoutMs": 420000}
    print(f"submitting pinned task to tab {tab_id[:12]} metadata={metadata}", flush=True)
    started = time.monotonic()
    reply = await asyncio.to_thread(
        tools.a2a_call,
        {"agent": "webmcp", "message": prompt, "metadata": metadata},
    )
    elapsed = round(time.monotonic() - started, 1)
    print(reply[:600], flush=True)
    final = await state(ws_url)
    ok = check("task completed and pinned tab shows work",
               reply.startswith("[webmcp") and "completed" in reply.splitlines()[0]
               and final.get("replies", 0) > 0,
               {"elapsed_s": elapsed, "final": final})
    check("reply contains real file:line evidence",
          "bridge.py:" in reply and "main.js:" in reply, reply[:300])

    out = ROOT / "artifacts" / "hermes_a2a_pinned_live.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "tab_id": tab_id, "metadata": metadata, "elapsed_s": elapsed,
        "reply": reply[:4000], "final_state": final, "ok": ok,
    }, indent=2), encoding="utf-8")
    print(f"evidence: {out}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
