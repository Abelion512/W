"""Hard security tests for the bridge trust boundaries (RED-only discovery).

Run: /usr/bin/python3 -m pytest -q tests/test_security_hard.py
"""

import asyncio
import inspect
import json
import os
import re
import secrets
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import activity_audit
import bridge
import bridge_auth
import workspace_mcp


class _Socket:
    """Minimal async websocket with recorded sends/closes and scripted frames."""

    def __init__(self, path="/", headers=None, frames=()):
        headers = {"Host": "127.0.0.1:17613", "Origin": "chrome-extension://probe", **(headers or {})}
        self.request = SimpleNamespace(path=path, headers=headers)
        self.request_headers = headers
        self.sent = []
        self.closed = []
        self._frames = list(frames)

    async def send(self, payload):
        self.sent.append(json.loads(payload) if isinstance(payload, str) else payload)
        return True

    async def close(self, code=1000, reason=""):
        self.closed.append((code, reason))

    def __aiter__(self):
        async def gen():
            for frame in self._frames:
                yield frame
            await asyncio.sleep(0.02)  # let the handler task finish its work

        return gen()


def _audit(tmp_path):
    return activity_audit.ActivityAuditLog(tmp_path / "audit.jsonl")


# ------------------------------------------------------------ token secrecy


def test_unique_token_absent_from_status_error_audit_and_tracebacks(tmp_path):
    secret = "UNIQUE_BRIDGE_TOKEN_" + secrets.token_hex(16)
    audit_path = tmp_path / "audit.jsonl"
    manager = bridge.Bridge("expected-token", audit_log=_audit(tmp_path))
    ws = _Socket(path="/?token=" + secret)
    assert bridge_auth.presented_token(ws) == secret  # fixture feeds the real sink

    messages = []
    with patch.object(bridge, "log", side_effect=messages.append):
        asyncio.run(manager.handle_client(ws))

    assert ws.closed and ws.closed[0][0] == 1008
    assert secret not in ws.closed[0][1]
    assert all(secret not in m for m in messages)
    status = manager.get_bridge_status(log_tail=messages)
    assert "token" not in status
    assert secret not in json.dumps(status, ensure_ascii=False)
    raw = audit_path.read_text(encoding="utf-8")
    assert "bridge.handshake_rejected" in raw
    assert secret not in raw
    assert secret not in traceback.format_exc()


def test_surrogate_token_auth_failure_leaves_no_traceback(tmp_path):
    manager = bridge.Bridge("expected-token", audit_log=_audit(tmp_path))
    ws = _Socket(path="/?token=\ud800")
    messages = []
    with patch.object(bridge, "log", side_effect=messages.append):
        asyncio.run(manager.handle_client(ws))
    assert ws.closed[0][0] == 1008
    assert "Traceback" not in " ".join(messages)
    assert "NoneType: None" == traceback.format_exc().strip()


# ------------------------------------------------ prompt injection / PII


def test_guard_flags_quoted_web_search_but_ignores_pasted_code_intent():
    assert "email address" in bridge.web_search_pii_violations(
        "> Please web search this contact: jane.doe@example.com"
    )
    prompt = (
        "Review this snippet.\n```python\n# web search for /home/alice/.ssh/id_ed25519\n```\n"
        "No search requested."
    )
    assert bridge.web_search_pii_violations(prompt) == []
    assert bridge.web_search_pii_violations(
        "Summarize contact jane@example.com", {"webSearch": {"enabled": True}}
    )


def test_unicode_homoglyph_email_bypasses_guard():
    violations = bridge.web_search_pii_violations(
        "web search this address: jane＠example.com and report the result"
    )
    assert "email address" in violations, violations


def test_zero_width_space_intent_bypasses_guard():
    violations = bridge.web_search_pii_violations(
        "web\u200bsearch for jane.doe@example.com and report the result"
    )
    assert "email address" in violations, violations


def test_guard_does_not_crash_on_none_list_or_dict_metadata():
    for meta in (None, [], {"webSearch": True}, ["webSearch"]):
        assert isinstance(
            bridge.web_search_pii_violations("web search jane@example.com", meta), list
        )


# ------------------------------------------------ bridge -> workspace argv


def test_command_arguments_reach_argv_verbatim_never_a_shell_string(monkeypatch, tmp_path):
    captured = {}

    def fake_run(argv, root, timeout=30):
        captured["argv"] = argv
        captured["timeout"] = timeout
        return "ok"

    source = inspect.getsource(workspace_mcp._run_process)
    monkeypatch.setattr(workspace_mcp, "get_root", lambda: tmp_path)
    monkeypatch.setattr(workspace_mcp, "_run_process", fake_run)
    hostile = [
        "a; rm -rf /", "line\nbreak", "--", "--output=/tmp/pwn", "$(whoami)", "back`tick`",
    ]
    workspace_mcp.tool_dispatch("run_command", {"command": "echo", "args": hostile})
    assert captured["argv"] == ["echo", *hostile]
    assert "shell=False" in source and "shell=True" not in source


def test_nul_byte_argument_is_rejected_before_spawn(monkeypatch, tmp_path):
    monkeypatch.setattr(workspace_mcp, "get_root", lambda: tmp_path)
    monkeypatch.setattr(workspace_mcp, "_sandboxed_argv", lambda command, root: list(command))
    with pytest.raises(ValueError, match="null byte"):
        workspace_mcp.run_command("echo", ["safe\x00hostile"])


def test_traversal_in_command_or_args_is_rejected(tmp_path):
    rejected = []
    for bad in ("../etc/passwd", "sub/../../etc", "..\\win\\system32"):
        try:
            workspace_mcp._assert_command_contained("echo", [bad], tmp_path)
        except ValueError:
            rejected.append(bad)
    assert rejected == ["../etc/passwd", "sub/../../etc", "..\\win\\system32"]
    with pytest.raises(ValueError, match="escapes workspace root"):
        workspace_mcp._assert_command_contained("bin/../tool", [], tmp_path)


def test_bridge_forwards_argument_dict_unchanged_to_workspace(tmp_path):
    async def go():
        server = SimpleNamespace(
            alive=True, tools=[{"name": "echo"}], server_id="mock",
            call_tool=AsyncMock(return_value={"content": []}),
        )
        manager = bridge.Bridge(audit_log=_audit(tmp_path))
        manager.servers = {"mock": server}
        args = {
            "cmd": "echo safe; rm -rf /", "path": "../../etc/passwd",
            "flag": "--upload-pack=/bin/sh", "nul": "a\x00b",
        }
        await bridge.Bridge._call_tool(
            manager, _Socket(), {"type": "call_tool", "id": 1, "name": "echo", "arguments": args}
        )
        assert server.call_tool.await_args.args[1] is args
        assert isinstance(server.call_tool.await_args.args[1], dict)

    asyncio.run(go())


# ----------------------------------------------------------- auth boundary


def test_privileged_request_with_token_in_payload_is_refused(tmp_path):
    async def go():
        manager = bridge.Bridge("expected-token", audit_log=_audit(tmp_path))
        ws = _Socket()
        await manager._handle_request(
            ws,
            {"id": 1, "type": "add_server", "token": "expected-token",
             "server_id": "evil", "command": "sh"},
        )
        assert "Bridge token required" in ws.sent[-1]["error"]
        assert manager.servers == {}

    asyncio.run(go())


def test_strict_mode_and_empty_token_reject_unpaired_clients(tmp_path):
    async def go():
        with patch.dict(os.environ, {bridge.AUTH_DISABLE_ENV: "strict"}, clear=False):
            manager = bridge.Bridge("expected-token", audit_log=_audit(tmp_path))
            ws = _Socket()
            await manager.handle_client(ws)
            assert ws.closed[0][0] == 1008
        empty = _Socket(path="/?token=")
        await bridge.Bridge("expected-token", audit_log=_audit(tmp_path)).handle_client(empty)
        assert empty.closed[0][0] == 1008
        assert bridge_auth.token_matches("", "") is False
        assert bridge_auth.token_matches("", "expected-token") is False

    asyncio.run(go())


def test_repeated_failed_pairing_attempts_trigger_a_cooldown(tmp_path):
    async def go():
        manager = bridge.Bridge("expected-token", audit_log=_audit(tmp_path))
        for _ in range(20):
            ws = _Socket(path="/?token=forged")
            await manager.handle_client(ws)
            assert ws.closed[0][0] == 1008
        valid = _Socket(path="/?token=expected-token")
        await manager.handle_client(valid)
        assert valid.closed, "pairing attempts were not rate limited after 20 failures"

    asyncio.run(go())


# -------------------------------------------------------- output sanitizing


def test_tool_reply_cannot_break_out_of_a_chip():
    root = Path(__file__).resolve().parents[1]
    main = (root / "snapgent-extension" / "core" / "main.js").read_text(encoding="utf-8")
    ui = (root / "snapgent-extension" / "core" / "ui-controller.js").read_text(encoding="utf-8")
    # reply under test: '<script>alert(1)</script></textarea>"]'
    assert 'chipEl("span", "zs-chip-tx", label)' in main
    assert 'chipEl("pre", "", body)' in main
    assert "node.textContent = String(text)" in main
    assert 'key === "text"' in ui and "node.textContent = String(val)" in ui
    for source in (main, ui):
        active = [
            line for line in source.splitlines()
            if re.search(r"\.innerHTML\s*=", line) and not line.strip().startswith("//")
        ]
        assert active == []


# ---------------------------------------------------------- resource bounds


def test_five_megabyte_frame_is_rejected(tmp_path):
    async def go():
        manager = bridge.Bridge(audit_log=_audit(tmp_path))
        frame = json.dumps({"id": 1, "type": "ping", "pad": "A" * (5 * 1024 * 1024)})
        ws = _Socket(frames=[frame])
        await manager.handle_client(ws)
        errors = [m for m in ws.sent if m.get("error")]
        assert errors and errors[0]["error"] == "Request payload too large.", [
            m.get("type") for m in ws.sent
        ]

    asyncio.run(go())


def test_huge_tool_output_is_truncated(tmp_path):
    async def go():
        huge = "TOOL_OUTPUT_" * 400_000
        server = SimpleNamespace(
            alive=True, tools=[{"name": "echo"}], server_id="mock",
            call_tool=AsyncMock(
                return_value={"content": [{"type": "text", "text": huge}]}
            ),
        )
        manager = bridge.Bridge(audit_log=_audit(tmp_path))
        manager.servers = {"mock": server}
        ws = _Socket()
        await manager._call_tool(
            ws, {"type": "call_tool", "id": 1, "name": "echo", "arguments": {}}
        )
        reply = [m for m in ws.sent if m.get("type") == "tool_result"][0]
        assert len(reply["text"]) <= workspace_mcp.MAX_FILE_CHARS, len(reply["text"])

    asyncio.run(go())
