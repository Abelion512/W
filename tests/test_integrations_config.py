"""Guards for the two client integrations: OpenCode MCP and Hermes A2A.

Live evidence lives in `artifacts/`; these tests keep the wiring honest so a
config edit cannot silently break either client.
"""

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_opencode_workspace_mcp_is_registered():
    config = json.loads((ROOT / "opencode.json").read_text(encoding="utf-8"))
    server = config["mcp"]["servers"]["workspace"]
    assert server["type"] == "local"
    command = server["command"]
    assert Path(command[0]).exists()
    assert Path(command[1]).resolve() == (ROOT / "workspace_mcp.py").resolve()
    root = server["environment"]["ZS_WORKSPACE_ROOT"]
    assert Path(root).resolve() == ROOT.resolve()


def _load_a2a_call():
    path = ROOT / "scripts" / "a2a_call.py"
    spec = importlib.util.spec_from_file_location("a2a_call_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hermes_reference_client_always_sends_routing_metadata():
    module = _load_a2a_call()
    captured = {}

    def fake_rpc(url, token, method, params, rpc_id=1):
        captured.update(method=method, params=params)
        return {"result": {"id": "task-x", "status": {"state": "TASK_STATE_SUBMITTED"}}}

    module.rpc = fake_rpc
    module.token_from_args_or_env = lambda _arg: "token"
    old_argv = sys.argv
    sys.argv = ["a2a_call.py", "Review docs/a2a.md", "--provider", "gemini",
                "--tier", "deep"]
    try:
        rc = module.main()
    finally:
        sys.argv = old_argv
    assert rc == 0
    assert captured["method"] == "SendMessage"
    meta = captured["params"]["metadata"]
    assert meta["provider"] == "gemini"
    assert meta["modelTier"] == "deep"
    assert "timeoutMs" in meta
