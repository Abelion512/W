"""Hard guards for the remaining audit backlog items.

Covers: fast A2A backpressure, status 'starting' gating, inline restart when a
resolved MCP server is already dead, and tab pin routing hints.
"""

import inspect
from pathlib import Path

import a2a_server
import bridge

ROOT = Path(__file__).resolve().parents[1]


def test_a2a_slot_wait_fails_fast_by_default():
    default = inspect.signature(a2a_server.A2AServer.__init__).parameters[
        "slot_wait_seconds"
    ].default
    assert default <= 2.0, default


def test_bridge_status_distinguishes_starting_from_ready():
    source = (ROOT / "bridge.py").read_text(encoding="utf-8")
    assert '"starting":' in source
    # alive must not be advertised while initialize/tools-list is in flight.
    assert '"alive": server.alive and (server.ready or len(server.tools) > 0)' in source


def test_resolved_dead_server_gets_inline_restart_attempt():
    source = (ROOT / "bridge.py").read_text(encoding="utf-8")
    assert "not server.alive" in source
    assert "await self._inline_restart_server(server, name)" in source


def test_background_route_honours_tab_pin_hints():
    source = (ROOT / "snapgent-extension" / "background.js").read_text(encoding="utf-8")
    assert "m.tabId" in source and "m.tabUrl" in source


def test_read_file_lines_end_line_is_inclusive(tmp_path, monkeypatch):
    monkeypatch.setenv("ZS_WORKSPACE_ROOT", str(tmp_path))
    target = tmp_path / "sample.txt"
    target.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    text = bridge_module().read_file_lines("sample.txt", 1, 3)
    assert text.splitlines() == ["1: one", "2: two", "3: three"], text


def bridge_module():
    import workspace_mcp
    return workspace_mcp


def test_hermes_plugin_builds_a_metadata_object():
    plugin = Path.home() / ".hermes/hermes-agent/plugins/platforms/a2a/tools.py"
    if not plugin.exists():
        return
    source = plugin.read_text(encoding="utf-8")
    assert 'rpc_body["params"]["metadata"] = routing' in source
    assert 'args.get("metadata")' in source
