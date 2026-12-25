"""Hardening checks from the 2026-12-13 audit."""

import json
import logging
import logging.handlers
import stat
import tracemalloc
from pathlib import Path
from unittest.mock import patch

import bridge
import workspace_mcp
from activity_audit import ActivityAuditLog

ROOT = Path(__file__).resolve().parents[1]


def test_audit_tail_bounded_and_finds_recent(tmp_path):
    import activity_audit

    assert activity_audit.TAIL_READ_BYTES == 1024 * 1024
    path = tmp_path / "audit.jsonl"
    pad = {"event": "pad", "session_id": "other", "blob": "x" * 900}
    with path.open("w", encoding="utf-8") as fh:
        for _ in range(3000):
            fh.write(json.dumps(pad) + "\n")
        fh.write(json.dumps({"event": "target", "session_id": "s1"}) + "\n")
    assert path.stat().st_size > 1024 * 1024
    audit = ActivityAuditLog(path)
    got = audit.tail(limit=5, session_id="s1")
    assert [e["event"] for e in got] == ["target"]


def test_read_file_memory_bounded(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "big.txt"
    big.write_text("y" * 5_000_000, encoding="utf-8")
    with patch.object(workspace_mcp, "get_root", return_value=ws):
        tracemalloc.start()
        try:
            out = workspace_mcp.read_file("big.txt")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert out.endswith("\n[truncated]")
    assert len(out) == workspace_mcp.MAX_FILE_CHARS + len("\n[truncated]")
    assert peak < 2 * 1024 * 1024, peak


def test_bridge_log_handler_rotates_and_is_private():
    handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert len(handlers) == 1
    assert handlers[0].maxBytes == 5 * 1024 * 1024
    assert handlers[0].backupCount == 3
    assert stat.S_IMODE(bridge.LOG_PATH.stat().st_mode) == 0o600


def test_write_server_config_is_private(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(bridge, "CONFIG_PATH", cfg)
    bridge._write_server_config(
        "repo", False, {"command": "python3", "args": ["x.py"], "env": {"K": "v"}}
    )
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["repo"]["command"] == "python3"
    assert not list(tmp_path.glob("*.tmp"))
    bridge._write_server_config("repo", True, {})
    assert "repo" not in json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert not list(tmp_path.glob("*.tmp"))


def test_a2a_main_does_not_print_token():
    source = (ROOT / "a2a_server.py").read_text(encoding="utf-8")
    assert "token: {_token}" not in source
    assert 'print(f"A2A endpoint:' not in source or "token" not in source.split('print(f"A2A endpoint:')[1].split("\n")[0]


def test_rate_hits_evicts_stale_ips():
    import a2a_server

    srv = a2a_server.A2AServer(lambda *a, **k: {}, port=0, token="t", rate_limit=2)
    for i in range(2000):
        srv.allow_request(f"10.0.0.{i % 256}.{i}")
    assert len(srv._rate_hits) <= 1024
