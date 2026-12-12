#!/usr/bin/env python3
"""Live Brave QA: the injected Start button must be really clickable.

Regression for the Gemini zero-state composer: it sets pointer-events:none on
.input-area-container, and the injected bar lives inside it. A DOM-only stub
test passed while a real user could not click the button.

This test reloads the unpacked extension, opens a fresh Gemini tab, verifies
hit testing with elementFromPoint, clicks with a real CDP mouse event, and
checks that the session state actually leaves standby. It closes only its own
tab and restores the operator's original tab.
"""
import asyncio
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

CDP = "http://127.0.0.1:9222"
GEMINI = "https://gemini.google.com/u/2/app"
ROOT = Path(__file__).resolve().parent.parent

MENU_GEOM = """(()=>{const m=document.querySelector('#zs-menu'),b=document.querySelector('#zs-bar'),i=document.querySelector('input-area-v2');
const R=e=>{if(!e)return null;const r=e.getBoundingClientRect();return {x:r.x,y:r.y,right:r.right,bottom:r.bottom,w:r.width,h:r.height}};
return JSON.stringify({menu:R(m),bar:R(b),input:R(i),vh:innerHeight,vw:innerWidth,hidden:m.hidden});})()"""

STATE = """(()=>{const b=document.querySelector('#zs-action');const s=document.querySelector('#zs-state');
const r=b?b.getBoundingClientRect():null;const hit=r?document.elementFromPoint(r.left+r.width/2,r.top+r.height/2):null;
return JSON.stringify({bar:!!document.querySelector('#zs-bar'),text:b?b.textContent:'',kind:b?b.dataset.kind:'',disabled:!!(b&&b.disabled),
pe:b?getComputedStyle(b).pointerEvents:'',rect:r?{x:r.x,y:r.y,w:r.width,h:r.height}:null,
hit:hit?(hit.id||hit.tagName+'.'+String(hit.className).slice(0,50)):'',hitIsButton:hit===b,
state:s?s.textContent:''});})()"""

results = {}


def http_json(url, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


async def cdp(ws_url, method, params=None, ident=1, timeout=15):
    async with websockets.connect(ws_url, max_size=None, open_timeout=8) as ws:
        await ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            if msg.get("id") == ident:
                return msg.get("result", msg.get("error"))
    raise TimeoutError(method)


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {str(detail)[:200]}", flush=True)
    results[name] = {"ok": bool(cond), "detail": str(detail)[:400]}
    return cond


async def main():
    tabs = http_json(f"{CDP}/json/list")
    original = next((t for t in tabs if t.get("type") == "page"
                     and "gemini.google.com" in t.get("url", "")), None)
    if not original:
        # The profile is logged in; a fresh tab is enough to restore focus at
        # the end. Do not abort the QA just because the user closed all tabs.
        created = http_json(f"{CDP}/json/new?{urllib.parse.quote(GEMINI, safe='')}", method="PUT")
        original = next((t for t in http_json(f"{CDP}/json/list")
                         if t.get("id") == created["id"]), created)
        print("no Gemini tab open; created one as the restore target", flush=True)

    # Find this repo's unpacked extension worker and force a CSS reload.
    worker = None
    for t in tabs:
        if t.get("type") not in ("service_worker", "worker"):
            continue
        try:
            version = await cdp(t["webSocketDebuggerUrl"], "Runtime.evaluate",
                                {"expression": "chrome.runtime.getManifest().version",
                                 "returnByValue": True})
            value = (version.get("result") or {}).get("value") if isinstance(version, dict) else None
            if value and value.startswith("3."):
                worker = t
                print(f"extension worker v{value} reloaded", flush=True)
                await cdp(t["webSocketDebuggerUrl"], "Runtime.evaluate",
                          {"expression": "chrome.runtime.reload()"})
                break
        except Exception:
            pass
    if not worker:
        print("FATAL: snapgent service worker not found", flush=True)
        return 2
    # After runtime.reload() the worker restarts and content scripts in old
    # tabs are invalidated. Give it time before booting a fresh tab.
    await asyncio.sleep(10)

    tab = http_json(f"{CDP}/json/new?{urllib.parse.quote(GEMINI, safe='')}", method="PUT")
    ws = tab["webSocketDebuggerUrl"]
    print(f"fresh tab {tab['id'][:12]}", flush=True)
    await cdp(ws, "Page.bringToFront")

    state = None
    for index in range(45):
        await asyncio.sleep(2)
        if index and index % 15 == 0:
            # A reload after an extension restart sometimes re-injects the
            # content script when the first navigation raced the restart.
            await cdp(ws, "Page.reload", {"ignoreCache": True})
        raw = await cdp(ws, "Runtime.evaluate", {"expression": STATE, "returnByValue": True})
        value = (raw.get("result") or {}).get("value") if isinstance(raw, dict) else None
        if value:
            state = json.loads(value)
            if state.get("bar") or state.get("text"):
                break
        if index % 10 == 0:
            print(f"waiting for bar: {str(state)[:160]}", flush=True)
    # A freshly injected bar can report its label before Gemini finishes the
    # mobile/desktop composer layout; wait for real geometry before hit-testing.
    for _ in range(20):
        if state and state.get("rect") and state["rect"]["w"] > 40:
            break
        await asyncio.sleep(1)
        raw = await cdp(ws, "Runtime.evaluate", {"expression": STATE, "returnByValue": True})
        value = (raw.get("result") or {}).get("value") if isinstance(raw, dict) else None
        if value:
            state = json.loads(value)

    check("bar injected with a clickable Start label",
          bool(state and state.get("text")), state)
    if not state or not state.get("text"):
        try:
            with urllib.request.urlopen(f"{CDP}/json/close/{tab['id']}", timeout=10) as resp:
                resp.read()
        except Exception:
            pass
        return 1

    # The extension re-injects before the bridge status frame arrives, so the
    # first sample can legitimately be "repo unavailable" + disabled. Wait for
    # the status-driven repaint before judging the enabled gate.
    for _ in range(20):
        if state and state.get("disabled") is False and "Ready" in state.get("state", ""):
            break
        await asyncio.sleep(1)
        raw = await cdp(ws, "Runtime.evaluate", {"expression": STATE, "returnByValue": True})
        value = (raw.get("result") or {}).get("value") if isinstance(raw, dict) else None
        if value:
            state = json.loads(value)

    check("Start button passes pointer-events (Gemini click-through composer)",
          state.get("pe") == "auto", {"pointerEvents": state.get("pe")})
    check("elementFromPoint resolves to the Start button",
          state.get("hitIsButton") is True,
          {"hit": state.get("hit"), "rect": state.get("rect")})
    check("Start is enabled on a fresh chat",
          state.get("disabled") is False and state.get("kind") == "start",
          {"disabled": state.get("disabled"), "kind": state.get("kind")})

    # Menu must open inside the viewport and above the composer, never over
    # the input bar or the site sidebar.
    await cdp(ws, "Runtime.evaluate",
              {"expression": "document.querySelector('#zs-switch').click();true",
               "returnByValue": True})
    await asyncio.sleep(0.4)
    raw = await cdp(ws, "Runtime.evaluate", {"expression": MENU_GEOM, "returnByValue": True})
    geom = json.loads((raw.get("result") or {}).get("value") or "{}")
    menu, inp, bar = geom.get("menu"), geom.get("input"), geom.get("bar")
    inside = bool(menu and menu["y"] >= 0 and menu["bottom"] <= geom["vh"] + 2
                  and menu["x"] >= 0 and menu["right"] <= geom["vw"] + 2)
    clear = bool(menu and inp and (menu["bottom"] <= inp["y"] + 2
                                   or menu["y"] >= inp["bottom"] - 2))
    check("Switch-AI menu opens inside viewport, clear of the composer",
          inside and clear and geom.get("hidden") is False,
          {"menu": menu, "input": inp, "bar": bar, "inside": inside, "clear": clear})
    await cdp(ws, "Runtime.evaluate",
              {"expression": "document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));true",
               "returnByValue": True})
    await asyncio.sleep(0.2)

    # Site sidebar/drawer: the band and its halo must not paint over it.
    # Gemini's hamburger is a zero-size Angular control that ignores a DOM
    # click from the page world; set the same drawer state class the site uses
    # so we test our overlay detection against the real DOM/CSS.
    await cdp(ws, "Runtime.evaluate",
              {"expression": "document.querySelector('.mat-drawer-backdrop').classList.add('mat-drawer-shown');true",
               "returnByValue": True})
    await asyncio.sleep(0.6)
    drawer_state = await cdp(ws, "Runtime.evaluate", {"expression": STATE, "returnByValue": True})
    drawer_geom = json.loads((drawer_state.get("result") or {}).get("value") or "{}")
    visible = await cdp(ws, "Runtime.evaluate", {"expression": """JSON.stringify({
      glow:getComputedStyle(document.querySelector('#zs-composer-glow')).display,
      bar:getComputedStyle(document.querySelector('#zs-bar')).display,
      drawer:!!document.querySelector('.mat-drawer-shown')})""", "returnByValue": True})
    v = json.loads((visible.get("result") or {}).get("value") or "{}")
    check("sidebar drawer hides toolbar and lighting",
          v.get("drawer") is True and v.get("glow") == "none" and v.get("bar") == "none", v)
    await cdp(ws, "Runtime.evaluate",
              {"expression": "document.querySelector('.mat-drawer-backdrop').classList.remove('mat-drawer-shown');true",
               "returnByValue": True})
    rv = {}
    for _ in range(10):
        await asyncio.sleep(0.6)
        restored = await cdp(ws, "Runtime.evaluate", {"expression": """JSON.stringify({
          glow:getComputedStyle(document.querySelector('#zs-composer-glow')).display,
          bar:getComputedStyle(document.querySelector('#zs-bar')).display})""", "returnByValue": True})
        rv = json.loads((restored.get("result") or {}).get("value") or "{}")
        if rv.get("glow") == "block" and rv.get("bar") == "flex":
            break
    check("closing drawer restores toolbar and lighting",
          rv.get("glow") == "block" and rv.get("bar") == "flex", rv)

    r = state["rect"]
    x, y = r["x"] + r["w"] / 2, r["y"] + r["h"] / 2
    await cdp(ws, "Input.dispatchMouseEvent",
              {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    await cdp(ws, "Input.dispatchMouseEvent",
              {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})

    after = None
    for _ in range(20):
        await asyncio.sleep(1)
        raw = await cdp(ws, "Runtime.evaluate", {"expression": STATE, "returnByValue": True})
        value = (raw.get("result") or {}).get("value") if isinstance(raw, dict) else None
        if value:
            after = json.loads(value)
            if "Starting" in after.get("state", "") or "Active" in after.get("state", ""):
                break
    check("real mouse click starts the session",
          bool(after and ("Starting" in after["state"] or "Active" in after["state"])),
          {"before": state.get("state"), "after": after and after.get("state")})

    try:
        async with websockets.connect(original["webSocketDebuggerUrl"], max_size=None) as ows:
            await ows.send(json.dumps({"id": 1, "method": "Page.bringToFront"}))
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"{CDP}/json/close/{tab['id']}", timeout=10) as resp:
            resp.read()
    except Exception:
        pass

    out = ROOT / "artifacts" / "live_start_button_e2e.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    passed = sum(1 for v in results.values() if v["ok"])
    print(f"\n{passed}/{len(results)} live checks passed; evidence {out}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
