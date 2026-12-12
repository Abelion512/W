#!/usr/bin/env python3
"""Cross-platform local WebSocket bridge for Snapgent MCP servers."""

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Handshake policy (Origin allowlist, per-install token, token file handling)
# lives in bridge_auth.py; the names are re-exported here because bridge.py is the
# entry point and the tests configure auth through this module.
import activity_audit
import context_sandbox

from bridge_auth import (
    ALLOWED_ORIGIN_PREFIXES,
    AUTH_DISABLE_ENV,
    AUTH_DISABLED_VALUES,
    TOKEN_ENV,
    TOKEN_PATH_ENV,
    a2a_token_path,
    auth_disabled,
    header_value,
    host_allowed,
    load_auth_token,
    load_or_create_token,
    origin_allowed,
    presented_token,
    strict_auth,
    token_matches,
    token_path,
    token_required_for,
    write_token_file,
)

# The four below are only re-exported: Linux_Start.sh --check and the tests reach
# the auth policy through this module. Listing them keeps pyflakes (a no-dead-code
# check in CI) able to see that the imports are deliberate.
__all__ = [
    "ALLOWED_ORIGIN_PREFIXES",
    "AUTH_DISABLED_VALUES",
    "TOKEN_PATH_ENV",
    "auth_disabled",
    "strict_auth",
]

try:
    import websockets
except ImportError:
    websockets = None


if getattr(sys, "frozen", False):
    # PyInstaller build: config.json and logs live next to the .exe, not in the temp extraction dir.
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
def _context_root() -> Path:
    """Filesystem root A2A contextFiles are scoped to (the workspace, not the bridge)."""
    for key in ("ZS_WORKSPACE_ROOT", "MCP_ROOT"):
        value = os.environ.get(key)
        if value:
            return Path(value).resolve()
    return ROOT


CONFIG_PATH = Path(os.environ.get("ZS_BRIDGE_CONFIG", str(ROOT / "config.json")))
LOG_PATH = ROOT / "logs" / "bridge_debug.log"
HOST = "127.0.0.1"
PORT = int(os.environ.get("ZS_BRIDGE_PORT", "17613"))
MCP_PROTOCOL_VERSION = "2024-11-05"
# One pattern for the WebSocket handshake: all three browser extension schemes,
# each with a non-empty extension id. Reused by run() and asserted by tests.
EXTENSION_ORIGIN_PATTERN = re.compile(r"^(?:chrome|moz|safari-web)-extension://.+$")
BRIDGE_VERSION = "3.10.0"
MAX_LOG_CHARS = 1000
# Auto-recovery backoff for dead MCP subprocesses: 5s, 10s, 20s, ... capped.
RESTART_BASE_DELAY_SECONDS = 5.0
RESTART_MAX_DELAY_SECONDS = 300.0

# An unpaired extension retries every few seconds, so repeat rejections are only
# reported once per interval to keep bridge_debug.log readable.
REJECT_LOG_INTERVAL = 60.0
# Rotation must end the sessions that were authenticated with the old token, so
# every live client is closed once the new token has been sent. 1012 ("service
# restart") is a reconnect signal, not a pairing problem, so the extension does
# not flash its pairing card for it.
ROTATE_CLOSE_CODE = 1012
ROTATE_CLOSE_REASON = "bridge token rotated; reconnect with the new token"

# Large payloads serialize off the event loop so one slow frame cannot block pings.
MAX_CONCURRENT_REQUESTS = 32
# Requests that change bridge state must prove possession of the token even
# when the sender spoofs an allowed chrome-extension:// Origin.
PRIVILEGED_REQUESTS = frozenset({"add_server", "remove_server", "rotate_token", "restart_mcp"})
MAX_PENDING_FRAMES = 128
ALLOWED_PROVIDER_KEYS = frozenset({
    "deepseek", "gemini", "chatgpt", "claude", "kimi", "glm", "qwen",
    "arena", "meta", "grok", "mistral", "rudder", "ptero", "manus", "default",
})
BIG_PAYLOAD_THREAD_BYTES = 256 * 1024
# Cap a single incoming WebSocket frame so a client cannot make websockets
# buffer an unbounded JSON string. Kept equal to the transport `max_size` in
# run(); handle_client rejects at this boundary with a structured error.
MAX_REQUEST_FRAME_BYTES = 2 * 1024 * 1024
# Incoming client frames are prompts, not tool output. 2 MB keeps the same
# transport ceiling as the A2A HTTP body and stops a hostile frame before parse.
MAX_TOOL_RESULT_CHARS = 200_000

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


class _JsonLogFormatter(logging.Formatter):
    """One JSON object per line ({ts, level, message}) for log tail parsing.

    Opt-in via ZS_BRIDGE_LOG_JSON=1; the default text format is kept so
    existing `tail logs/bridge_debug.log` / grep workflows do not break.
    """

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003 - stdlib name
        return _json_line(
            {
                "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                "level": record.levelname,
                "message": record.getMessage(),
            }
        )


_log_format: Any = None
if os.environ.get("ZS_BRIDGE_LOG_JSON", "").lower() in ("1", "true", "yes"):
    _log_format = _JsonLogFormatter()
_basic_config: Dict[str, Any] = {
    "filename": str(LOG_PATH),
    "level": logging.INFO,
    "datefmt": "%Y-%m-%d %H:%M:%S",
}
if _log_format is None:
    _basic_config["format"] = "%(asctime)s %(message)s"
logging.basicConfig(**_basic_config)
try:
    LOG_PATH.chmod(0o600)  # tool output tailed back to clients; not world-readable
except OSError:
    pass
if _log_format is not None:
    for _handler in logging.getLogger().handlers:
        _handler.setFormatter(_log_format)


def log(message: str) -> None:
    logging.info(message)
    print(message, flush=True)


def _json_line(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class MCPServer:
    def __init__(self, server_id: str, config: Dict[str, Any]) -> None:
        self.server_id = server_id
        self.config = config
        self.process: Optional[asyncio.subprocess.Process] = None
        self.tools: List[Dict[str, Any]] = []
        self._next_id = 1
        self._pending: Dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._start_lock = asyncio.Lock()
        self.error: Optional[str] = None
        self.ready = False
        # Auto-recovery state (see _monitor_servers): consecutive failed
        # restarts and the monotonic time before the next attempt is due.
        self.restart_attempts = 0
        self.next_restart_at = 0.0

    def restart_delay(self) -> float:
        """Exponential backoff for the n-th consecutive failed restart."""
        exponent = min(self.restart_attempts, 10)
        return min(RESTART_BASE_DELAY_SECONDS * (2 ** exponent), RESTART_MAX_DELAY_SECONDS)

    def record_restart_failure(self) -> float:
        delay = self.restart_delay()
        self.restart_attempts += 1
        self.next_restart_at = time.monotonic() + delay
        return delay

    def record_restart_success(self) -> None:
        self.restart_attempts = 0
        self.next_restart_at = 0.0

    @property
    def alive(self) -> bool:
        reader_dead = bool(self._reader_task and self._reader_task.done())
        return bool(self.process and self.process.returncode is None and not reader_dead)

    async def start(self) -> bool:
        async with self._start_lock:
            if self.alive and self.ready:
                return True
            await self.stop()
            command = self.config.get("command")
            args = self.config.get("args", [])
            if not isinstance(command, str) or not command.strip():
                self.error = "MCP server command is missing."
                log(f"[{self.server_id}] {self.error}")
                return False
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                self.error = "MCP server args must be an array of strings."
                log(f"[{self.server_id}] {self.error}")
                return False

            env = os.environ.copy()
            server_env = self.config.get("env", {})
            if not isinstance(server_env, dict):
                self.error = "MCP server env must be an object."
                log(f"[{self.server_id}] {self.error}")
                return False
            env.update({str(key): str(value) for key, value in server_env.items()})
            try:
                self.process = await asyncio.create_subprocess_exec(
                    command,
                    *args,
                    cwd=str(ROOT),
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=128 * 1024 * 1024,
                )
            except (OSError, ValueError) as error:
                self.error = str(error)
                log(f"[{self.server_id}] failed to launch: {self.error}")
                return False

            self.tools = []
            self.error = None
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._read_stderr())
            try:
                await self._request(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "snapgent-bridge", "version": BRIDGE_VERSION},
                    },
                    timeout=30,
                )
                await self._notify("notifications/initialized")
                result = await self._request("tools/list", {}, timeout=30)
                raw_tools = result.get("tools", []) if isinstance(result, dict) else []
                if not isinstance(raw_tools, list):
                    raise RuntimeError("MCP tools/list returned an invalid tool list.")
                self.tools = [
                    tool for tool in raw_tools
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str)
                ]
                self.ready = True
                self.record_restart_success()
                log(f"[{self.server_id}] MCP server up ({len(self.tools)} tools advertised)")
                return True
            except (asyncio.TimeoutError, RuntimeError, OSError, ValueError) as error:
                self.error = str(error)
                log(f"[{self.server_id}] MCP startup failed: {self.error}")
                await self.stop()
                return False

    async def stop(self) -> None:
        process = self.process
        self.process = None
        self.tools = []
        self.ready = False
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        tasks = [task for task in (self._reader_task, self._stderr_task) if task]
        self._reader_task = None
        self._stderr_task = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError(f"{self.server_id} MCP server stopped."))
        self._pending.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not process or process.returncode is not None:
            return
        if process.stdin:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def _send(self, payload: Dict[str, Any]) -> None:
        process = self.process
        if not process or process.returncode is not None or not process.stdin:
            raise RuntimeError(f"{self.server_id} MCP server is offline.")
        data = (_json_line(payload) + "\n").encode("utf-8")
        async with self._write_lock:
            process.stdin.write(data)
            await process.stdin.drain()

    async def _request(
        self, method: str, params: Dict[str, Any], timeout: float = 30
    ) -> Any:
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
            response = await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            detail = response["error"]
            if isinstance(detail, dict):
                raise RuntimeError(str(detail.get("message") or detail))
            raise RuntimeError(str(detail))
        return response.get("result")

    async def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params or {},
            }
        )

    async def call_tool(
        self, tool_name: str, arguments: Dict[str, Any], timeout: float
    ) -> Dict[str, Any]:
        if not self.alive:
            raise RuntimeError(self.error or f"{self.server_id} MCP server is offline.")
        result = await self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout=timeout,
        )
        return result if isinstance(result, dict) else {"content": [{"text": str(result)}]}

    async def _read_stdout(self) -> None:
        process = self.process
        if not process or not process.stdout:
            return
        leftover = bytearray()
        try:
            while True:
                try:
                    nl_pos = leftover.find(b"\n")
                    if nl_pos != -1:
                        line = bytes(leftover[: nl_pos + 1])
                        del leftover[: nl_pos + 1]
                    elif leftover:
                        prefix = bytes(leftover)
                        leftover.clear()
                        tail = await process.stdout.readline()
                        line = prefix + tail
                    else:
                        line = await process.stdout.readline()
                except ValueError:
                    # Response line exceeded the stream limit. Discard the rest of
                    # this line while preserving any trailing JSON-RPC frames read
                    # in the same chunk.
                    log(f"[{self.server_id}] MCP response exceeded the buffer limit; discarding it.")
                    while True:
                        chunk = await process.stdout.read(1024 * 1024)
                        if not chunk:
                            break
                        nl = chunk.find(b"\n")
                        if nl != -1:
                            if nl + 1 < len(chunk):
                                leftover.extend(chunk[nl + 1:])
                            break
                    if self._pending:
                        request_id = next(iter(self._pending))
                        future = self._pending.pop(request_id)
                        if not future.done():
                            future.set_exception(
                                RuntimeError(
                                    f"{self.server_id} MCP response was too large (over 128 MB). "
                                    "Request a smaller range or fewer items."
                                )
                            )
                    continue
                if not line:
                    break
                try:
                    if len(line) > BIG_PAYLOAD_THREAD_BYTES:
                        message = await asyncio.to_thread(lambda raw=line: json.loads(raw.decode("utf-8")))
                    else:
                        message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    log(f"[{self.server_id}] ignored non-JSON MCP stdout.")
                    continue
                if not isinstance(message, dict):
                    log(f"[{self.server_id}] ignored non-object MCP stdout.")
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self._pending.get(request_id)
                    if future and not future.done():
                        future.set_result(message)
        except asyncio.CancelledError:
            raise
        except (ValueError, asyncio.LimitOverrunError) as error:
            log(f"[{self.server_id}] MCP stdout read failed: {error}")
        finally:
            if self.process is process and process.returncode is None:
                log(f"[{self.server_id}] MCP stdout closed.")
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(RuntimeError(f"{self.server_id} MCP server disconnected."))

    async def _read_stderr(self) -> None:
        process = self.process
        if not process or not process.stderr:
            return
        try:
            while True:
                line = await process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    log(f"[{self.server_id}] stderr: {text[:MAX_LOG_CHARS]}")
        except asyncio.CancelledError:
            raise


# Defence-in-depth for the "HARD STOP before web search" prompt rule in
# snapgent-extension/core/config.js. The prompt is advisory (the model can miss
# it); this is the enforced half. It fires only when a prompt actually intends
# a web search, so ordinary project work that mentions an email in a file is
# never blocked.
_WEB_SEARCH_INTENT = re.compile(
    r"\b(web\s*search|search\s+the\s+(web|internet)|google\s+(it|this|for)|"
    r"look\s+it\s+up\s+online|search\s+online|browse\s+the\s+web|"
    r"find\s+(?:the\s+)?(?:current|latest|recent)|look\s+up|research\s+online)\b",
    re.IGNORECASE,
)
_PII_PATTERNS = {
    "email address": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "phone number": re.compile(r"(?<!\w)(?:\+\d[\d\s().-]{7,}\d)(?!\w)"),
    "API token or key": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"(?:api[_-]?key|token|secret)\s*[:=]\s*[\w-]{12,})\b",
        re.IGNORECASE,
    ),
    "private file path": re.compile(r"(?:/home/|/Users/|[A-Za-z]:[\\/]Users[\\/])[^\s]+", re.IGNORECASE),
}


# Fenced code blocks are quoted data, not the caller's own request. A long
# review prompt that pastes source would otherwise trip the intent regex on the
# code's own comments: measured live, a pasted `web_search_pii_violations`
# literal blocked an audit prompt that asked for no web search at all. Intent is
# therefore read from the prose only; the PII scan still covers the whole prompt
# so a fenced email beside a real "search the web" request is still blocked.
# Closed blocks and an unclosed tail fence (truncated paste: everything after
# the opening fence is code to end of input). The separator is a punctuation
# char, not whitespace, so words either side of a fence can never join into
# an intent phrase (the intent regex treats any whitespace as a word join).
_FENCED_CODE_BLOCK = re.compile(r"```.*?```(?:\n)?|```.*", re.DOTALL)


def _prose(text: str) -> str:
    """Return `text` with fenced code blocks removed."""
    return _FENCED_CODE_BLOCK.sub(";", text)


# Homoglyphs (fullwidth @) and zero-width joiners/spaces let a caller spell a
# search intent or an email so the regex misses it. Normalise before matching;
# keep the original prompt for everything else.
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"), None)


def _guard_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)


def web_search_pii_violations(prompt: str, metadata: Optional[Dict[str, Any]] = None) -> List[str]:
    """Return PII categories present when a prompt asks for a web search.

    Empty list means the prompt is allowed. ``metadata.webSearch`` forces the
    guard on for callers that already know a search is involved.
    """
    if not isinstance(prompt, str) or not prompt:
        return []
    meta = metadata if isinstance(metadata, dict) else {}
    forced = bool(meta.get("webSearch") or meta.get("needsWeb") or meta.get("needs_web"))
    normalised = _guard_text(prompt)
    if not forced and not _WEB_SEARCH_INTENT.search(_prose(normalised)):
        return []
    return [name for name, pattern in _PII_PATTERNS.items() if pattern.search(normalised)]


def _write_server_config(server_id: str, remove: bool, request: Dict[str, Any]) -> None:
    """Config read-modify-write on a worker thread; raises on invalid input."""
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise RuntimeError("mcpServers must be a JSON object.")
    if remove:
        servers.pop(server_id, None)
    else:
        command = request.get("command")
        args = request.get("args", [])
        env = request.get("env", {})
        if not isinstance(command, str) or not command.strip():
            raise RuntimeError("MCP server command is required.")
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise RuntimeError("MCP server args must be an array of strings.")
        if not isinstance(env, dict) or not all(isinstance(k, str) for k in env):
            raise RuntimeError("MCP server env must be an object.")
        servers[server_id] = {"command": command, "args": args, "env": env}
    # Unique temp name per write: a leftover temp from a crash must not block
    # every later add_server, and concurrent writes must not share a temp file.
    temp_path = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.{os.getpid()}.{time.time_ns()}.tmp")
    temp_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp_path.replace(CONFIG_PATH)


class Bridge:
    def __init__(
        self,
        token: Optional[str] = None,
        disconnect_grace: float = 0.0,
        audit_log: Optional[Any] = None,
    ) -> None:
        self.servers: Dict[str, MCPServer] = {}
        self.clients = set()
        self._client_lock = asyncio.Lock()
        self._catalog: List[Dict[str, Any]] = []
        self._last_studio: Optional[bool] = None
        self.started_at = time.time()
        self.started_monotonic = time.monotonic()
        self.token = token
        self._disconnect_grace: float = max(0.0, float(disconnect_grace))
        self._reject_log: Dict[str, Tuple[float, int]] = {}
        # Pairing brute-force defence: repeated bad tokens open a short window
        # in which every handshake, valid or not, is refused.
        self._auth_failures = 0
        self._auth_cooldown_until = 0.0
        self._rotate_lock = asyncio.Lock()
        # Serializes config read-modify-write now that it runs in a worker thread.
        self._config_lock = asyncio.Lock()
        self._audit = audit_log if audit_log is not None else activity_audit.get_audit_log()
        # A2A delegation. Fan-out: one lock PER PROVIDER, so tasks pinned to
        # different chat tabs can run at the same time while two tasks for the
        # same tab still queue (a tab has only one composer).
        self._pending_prompts: Dict[str, asyncio.Future] = {}
        self._prompt_locks: Dict[str, asyncio.Lock] = {}
        # prompt_id -> authenticated socket it was delivered to. Only that socket
        # may resolve the task. `self.clients` membership requires the bridge
        # token handshake, so delivery is restricted to authenticated sockets.
        self._prompt_owners: Dict[str, Any] = {}
        self._task_to_prompt: Dict[str, str] = {}
        self._prompt_to_task: Dict[str, str] = {}
        self._prompt_audit: Dict[str, Dict[str, Any]] = {}
        self._disconnect_timers: Dict[Any, asyncio.TimerHandle] = {}
        self._a2a_server: Any = None
        # websocket -> presented a valid bridge token at handshake
        self._client_token_auth: Dict[Any, bool] = {}
        self._last_client: Any = None
        # prompt ids whose context is sandbox-only; tool calls from their owner
        # socket are rejected while they run.
        self._context_only_prompts: set = set()
        self.terminal_extensions: set = set()
        self.terminal_requests: Dict[str, Any] = {}  # relay_id -> (owner, ext)

    def _audit_fields_for_prompt(self, prompt_id: Optional[str]) -> Dict[str, Any]:
        if not isinstance(prompt_id, str) or not prompt_id:
            return {}
        entry = self._prompt_audit.get(prompt_id)
        if not entry:
            return {"prompt_id": prompt_id}
        return {k: v for k, v in entry.items() if not k.startswith("_")}

    def _record_tool_audit(
        self,
        name: Any,
        server_id: Optional[str],
        arguments: Any,
        prompt_id: Any,
        started: float,
        ok: bool,
        kind: str = "",
        error: str = "",
    ) -> None:
        pctx = self._audit_fields_for_prompt(prompt_id) if isinstance(prompt_id, str) else {}
        arg_keys = sorted(str(k) for k in arguments.keys()) if isinstance(arguments, dict) else []
        self._audit.record(
            "bridge.tool_call",
            tool_name=activity_audit.sanitize_text(name, 128),
            server_id=server_id,
            arg_keys=arg_keys,
            ok=ok,
            kind=kind,
            duration_ms=round((time.monotonic() - started) * 1000),
            error=activity_audit.sanitize_text(error) if error else "",
            **pctx,
        )

    def load_config(self) -> Dict[str, Dict[str, Any]]:
        if not CONFIG_PATH.exists():
            return {}
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read {CONFIG_PATH.name}: {error}") from error
        servers = config.get("mcpServers") if isinstance(config, dict) else None
        if not isinstance(servers, dict):
            raise RuntimeError(f"{CONFIG_PATH.name} must contain an object named mcpServers.")
        return {
            server_id: value
            for server_id, value in servers.items()
            if isinstance(server_id, str)
            and isinstance(value, dict)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", server_id)
        }

    async def start_servers(self) -> None:
        config = await asyncio.to_thread(self.load_config)
        self.servers = {
            server_id: MCPServer(server_id, server_config)
            for server_id, server_config in config.items()
        }
        async def _start_one(server: MCPServer) -> None:
            try:
                await server.start()
            except Exception as error:
                server.error = str(error)
                log(f"[{server.server_id}] unexpected startup error: {error}")
            # Publish each server as soon as it is ready so slow ones do not block the rest.
            self._rebuild_catalog()
            await self.broadcast(self._connected_message())

        await asyncio.gather(*(_start_one(server) for server in self.servers.values()))
        self._rebuild_catalog()
        self._log_health()

    async def stop_servers(self) -> None:
        await asyncio.gather(*(server.stop() for server in self.servers.values()))
        self.servers.clear()
        self._catalog = []

    def _rebuild_catalog(self) -> None:
        entries = []
        for server in self.servers.values():
            if server.alive:
                entries.extend((server.server_id, tool) for tool in server.tools)
        name_counts: Dict[str, int] = {}
        for _, tool in entries:
            name_counts[tool["name"]] = name_counts.get(tool["name"], 0) + 1
        self._catalog = []
        for server_id, tool in entries:
            bare_name = tool["name"]
            name = f"{server_id}/{bare_name}" if name_counts[bare_name] > 1 else bare_name
            self._catalog.append(
                {
                    "name": name,
                    "server": server_id,
                    "description": tool.get("description", ""),
                    "inputSchema": tool.get("inputSchema", {"type": "object", "properties": {}}),
                }
            )

    def _server_status(
        self, snapshot: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        now = time.monotonic()
        entries = self.servers if snapshot is None else snapshot
        return [
            {
                "id": server.server_id,
                # A spawned child still running initialize/tools-list has no
                # tools yet. Consumers polling `alive` alone must not act on it.
                "alive": server.alive and (server.ready or len(server.tools) > 0),
                "starting": server.alive and not server.ready,
                "ready": server.ready,
                "tools": len(server.tools) if server.alive else 0,
                "pid": server.process.pid if server.process else None,
                "error": server.error,
                "restart_attempts": server.restart_attempts,
                "next_restart_in_seconds": max(0.0, round(server.next_restart_at - now, 1))
                if server.next_restart_at > now
                else 0.0,
            }
            for server in entries.values()
        ]

    @staticmethod
    def _pid_rss_kib(pid: Optional[int]) -> Optional[int]:
        """Resident set size in KiB from /proc (Linux); None elsewhere."""
        if not pid:
            return None
        try:
            status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        except OSError:
            return None
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError):
                    return None
        return None

    def _log_tail(self, lines: int = 30) -> List[str]:
        try:
            with LOG_PATH.open("rb") as handle:
                # Read at most the last 64 KiB: the log grows without bound
                # over a long session and the extension polls this every few
                # seconds; slurping the whole file would spike RAM per poll.
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 64 * 1024))
                tail = handle.read().decode("utf-8", errors="replace").splitlines()[-lines:]
        except OSError:
            return []
        return [line[:MAX_LOG_CHARS] for line in tail]

    def get_bridge_status(
        self,
        log_tail: Optional[List[str]] = None,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Diagnostic snapshot: bridge, clients, subprocesses, RAM, log tail.

        Served as the `get_bridge_status` bridge request (not a workspace
        tool: the workspace subprocess cannot see bridge clients/PIDs).
        `snapshot` pins the server table taken on the event loop thread so a
        concurrent restart/add cannot mutate the dict mid-iteration in the
        worker thread.
        """
        now = time.monotonic()
        servers = []
        for entry in self._server_status(snapshot):
            pid = entry.get("pid")
            servers.append({**entry, "rss_kib": self._pid_rss_kib(pid)})
        return {
            "bridge_version": BRIDGE_VERSION,
            "host": HOST,
            "port": PORT,
            "uptime_seconds": round(now - self.started_monotonic, 1),
            "started_at": datetime.fromtimestamp(self.started_at, timezone.utc).isoformat(),
            "clients_connected": len(self.clients),
            "servers": servers,
            "tools_available": len(self._catalog),
            "log_tail": log_tail if log_tail is not None else self._log_tail(),
        }

    def _log_health(self) -> None:
        ids = ", ".join(self.servers) or "none"
        active = ", ".join(server.server_id for server in self.servers.values() if server.alive) or "none"
        log(f"configured {len(self.servers)} MCP server(s): {ids}  (active: {active})")
        total = len(self._catalog)
        log(f"ready {total} tools available ({len(self.servers)} MCP server(s))")

    def _connected_message(self) -> Dict[str, Any]:
        return {
            "type": "connected",
            "bridge_version": BRIDGE_VERSION,
            "mcp_alive": any(server.alive for server in self.servers.values()),
            "tools": self._catalog,
            "servers": self._server_status(),
        }

    async def broadcast(self, message: Dict[str, Any]) -> None:
        async with self._client_lock:
            clients = list(self.clients)
        if not clients:
            return
        await asyncio.gather(
            *(self._send_client(client, message) for client in clients),
            return_exceptions=True,
        )

    async def _send_client(self, client: Any, message: Dict[str, Any]) -> bool:
        """Send and report delivery so callers can fail fast.

        A dropped socket used to be swallowed here: a prompt sent to an owner
        that had just disconnected would silently never arrive and the A2A
        caller would wait out the whole timeout.
        """
        try:
            text = message.get("text") if isinstance(message, dict) else None
            heavy = bool(
                isinstance(message, dict)
                and (
                    (isinstance(text, str) and len(text) > BIG_PAYLOAD_THREAD_BYTES)
                    or message.get("images")
                )
            )
            payload = await asyncio.to_thread(_json_line, message) if heavy else _json_line(message)
            await client.send(payload)
        except Exception as error:
            log(f"send to client failed: {type(error).__name__}: {str(error)[:200]}")
            return False
        return True

    async def revoke_clients(self) -> int:
        """Close every authenticated connection so each one must re-handshake.

        Used after a token rotation: a session that was authenticated with the
        old secret must not stay open. 1012 ("service restart") tells the
        extension this is a reconnect, not a pairing problem, so it keeps the
        token it just saved and dials in again.
        """
        async with self._client_lock:
            clients = list(self.clients)
        if clients:
            await asyncio.gather(
                *(self._close_client(client) for client in clients),
                return_exceptions=True,
            )
        return len(clients)

    async def _close_client(self, client: Any) -> None:
        try:
            await client.close(code=ROTATE_CLOSE_CODE, reason=ROTATE_CLOSE_REASON)
        except Exception:
            pass

    def _log_rejection(self, key: str, message: str) -> None:
        """Log the first rejection, then at most one summary per interval."""
        now = time.monotonic()
        last, suppressed = self._reject_log.get(key, (0.0, 0))
        if last and now - last < REJECT_LOG_INTERVAL:
            self._reject_log[key] = (last, suppressed + 1)
        else:
            if suppressed:
                message = f"{message} ({suppressed} more since the last report)"
            log(message)
            self._reject_log[key] = (now, 0)
        # `key` can embed unauthenticated client data (e.g. a fresh Origin
        # header per handshake from a hostile page); cap the map so it cannot
        # grow without bound. Oldest entry first out.
        if len(self._reject_log) > 64:
            for stale in sorted(self._reject_log, key=self._reject_log.get)[: len(self._reject_log) - 64]:  # type: ignore[arg-type,union-attr]
                self._reject_log.pop(stale, None)

    def rotate_token(self, request_id: Any = None) -> Dict[str, Any]:
        """Issue and persist a fresh token; the caller revokes the live sessions.

        Rotation changes the value future handshakes must present. Once the reply
        is on the wire, `_handle_request` closes every authenticated connection, so
        no session outlives the old secret; the extension stores the new token and
        reconnects with it by itself.
        """
        response: Dict[str, Any] = {"type": "token_rotated", "id": request_id}
        if self.token is None:
            return {**response, "ok": False, "error": f"token auth is disabled ({AUTH_DISABLE_ENV})"}
        if (os.environ.get(TOKEN_ENV) or "").strip():
            return {
                **response,
                "ok": False,
                "error": f"the token is pinned by {TOKEN_ENV}; change that variable instead",
            }
        token = secrets.token_urlsafe(32)
        path = token_path()
        try:
            write_token_file(path, token)
        except OSError as error:
            log(f"could not rotate the bridge token ({error})")
            return {**response, "ok": False, "error": f"could not write {path}: {error}"}
        self.token = token
        log(f"bridge token rotated; the new token is saved to {path}")
        return {**response, "ok": True, "token": token}

    async def _reject_handshake(self, websocket: Any, reason: str) -> None:
        try:
            await websocket.close(code=1008, reason=reason)
        except Exception:
            return False
        return True

    def _fail_pending_prompts(self, reason: str, owner: Any = None) -> None:
        for prompt_id, future in list(self._pending_prompts.items()):
            if owner is not None and self._prompt_owners.get(prompt_id) is not owner:
                continue
            if not future.done():
                future.set_result({"ok": False, "error": reason})
            self._pending_prompts.pop(prompt_id, None)
            self._prompt_owners.pop(prompt_id, None)
            self._context_only_prompts.discard(prompt_id)
            task_id = self._prompt_to_task.pop(prompt_id, None)
            if task_id:
                self._task_to_prompt.pop(task_id, None)
        if owner is not None:
            timer = self._disconnect_timers.pop(owner, None)
            if timer is not None:
                timer.cancel()

    def _adopt_orphaned_prompts(self, websocket: Any) -> int:
        adopted = 0
        for old_owner, timer in list(self._disconnect_timers.items()):
            timer.cancel()
            self._disconnect_timers.pop(old_owner, None)
            for prompt_id, current_owner in list(self._prompt_owners.items()):
                if current_owner is old_owner:
                    self._prompt_owners[prompt_id] = websocket
                    adopted += 1
        return adopted

    async def cancel_task(self, task_id: str) -> bool:
        prompt_id = self._task_to_prompt.get(task_id)
        if not prompt_id:
            return False
        pctx = self._audit_fields_for_prompt(prompt_id)
        pctx.setdefault("task_id", task_id)
        pctx.setdefault("prompt_id", prompt_id)
        self._audit.record("bridge.prompt_canceled", **pctx)
        owner = self._prompt_owners.get(prompt_id)
        if owner is not None:
            try:
                await self._send_client(owner, {"type": "cancel_prompt", "id": prompt_id})
            except Exception:  # noqa: BLE001
                pass
        future = self._pending_prompts.get(prompt_id)
        if future is not None and not future.done():
            future.set_result({"ok": False, "error": "Task canceled by the caller."})
        return True

    async def submit_prompt(
        self,
        prompt: str,
        timeout: float,
        metadata: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        audit_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Delegate one prompt to the browser extension. Fan-out by provider.

        Tasks pinned to different providers use different locks and run in
        parallel against their own chat tabs. Two tasks for the same provider
        queue. The deadline covers the queue wait too: a task that waits too
        long never starts a generation the caller has given up on.
        ``metadata`` is forwarded unchanged so the extension can route the task.
        """
        base_ctx: Dict[str, Any] = dict(audit_context or {})
        if isinstance(task_id, str) and task_id:
            base_ctx.setdefault("task_id", task_id)
        if not isinstance(prompt, str) or not prompt.strip():
            self._audit.record("bridge.prompt_rejected", error="Empty prompt.", **base_ctx)
            return {"ok": False, "error": "Empty prompt."}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        timed_out = {"ok": False, "error": f"The web AI did not answer within {int(timeout)}s."}
        metadata = metadata if isinstance(metadata, dict) else {}
        violations = web_search_pii_violations(prompt, metadata)
        if violations:
            self._audit.record(
                "bridge.prompt_rejected",
                error=f"PII guard blocked: {', '.join(violations)}",
                **base_ctx,
            )
            return {
                "ok": False,
                "error": (
                    "HARD STOP: web search blocked - the prompt contains "
                    + ", ".join(violations)
                    + ". Strip them or ask the user before searching."
                ),
            }
        provider = str(metadata.get("provider") or "").strip().lower() or "default"
        # Unknown provider strings must not grow the lock map without bound.
        lock_key = provider if provider in ALLOWED_PROVIDER_KEYS else "default"
        lock = self._prompt_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            remaining = deadline - loop.time()
            if remaining <= 0:
                self._audit.record(
                    "bridge.prompt_rejected",
                    error=timed_out["error"],
                    provider_requested=provider,
                    **base_ctx,
                )
                return timed_out
            async with self._client_lock:
                if self._last_client in self.clients:
                    client = self._last_client
                else:
                    client = next(iter(self.clients), None)
                if client is None:
                    self._audit.record(
                        "bridge.prompt_rejected",
                        error="No Snapgent extension is connected.",
                        provider_requested=provider,
                        **base_ctx,
                    )
                    return {"ok": False, "error": "No Snapgent extension is connected."}
            prompt_id = f"p{uuid.uuid4().hex}"
            # Local until the prompt is actually sent: every early return below
            # (sandbox failure, unreadable files) leaves the bridge without a
            # pending prompt, so it must not leave the flag set for the NEXT
            # task either.
            context_only = bool(metadata.get("contextOnly"))
            context_files_count = 0
            requested = metadata.get("contextFiles")
            if isinstance(requested, list) and requested:
                # Only the named files go to the web chat. The copy is kept on
                # disk for audit; the prompt carries a bounded context block.
                try:
                    sandbox = await asyncio.to_thread(
                        context_sandbox.prepare,
                        requested,
                        prompt_id,
                        _context_root(),
                        Path(os.environ["ZS_CONTEXT_DIR"]).resolve()
                        if os.environ.get("ZS_CONTEXT_DIR")
                        else None,
                    )
                except Exception as error:  # noqa: BLE001 - surface any sandbox failure
                    self._audit.record(
                        "bridge.prompt_rejected",
                        prompt_id=prompt_id,
                        provider_requested=provider,
                        error=f"Context sandbox failed: {activity_audit.sanitize_text(error)}",
                        **base_ctx,
                    )
                    return {"ok": False, "error": f"Context sandbox failed: {error}"}
                if not sandbox["files"]:
                    self._audit.record(
                        "bridge.prompt_rejected",
                        prompt_id=prompt_id,
                        provider_requested=provider,
                        error="Context sandbox: none of the requested files could be read.",
                        **base_ctx,
                    )
                    return {
                        "ok": False,
                        "error": "Context sandbox: none of the requested files could be read.",
                    }
                context_files_count = len(sandbox["files"])
                note = (
                    "[TOOLS DISABLED] This task is context-only: every tool call is "
                    "rejected. Work only from the context below.\n\n"
                    if metadata.get("contextOnly")
                    else ""
                )
                prompt = note + sandbox["context"] + "\n\n" + prompt
                metadata = {
                    **metadata,
                    "context": {
                        "root": sandbox["root"],
                        "files": sandbox["files"],
                        "bytes": sandbox["bytes"],
                        "skipped": sandbox["skipped"],
                    },
                }
            elif context_only:
                prompt = (
                    "[TOOLS DISABLED] This task is context-only: every tool call is "
                    "rejected.\n\n"
                ) + prompt
            # Re-check the FINAL prompt: contextFiles content is appended above
            # and must not smuggle PII into a web-search task.
            if web_search_pii_violations(prompt, metadata):
                self._audit.record(
                    "bridge.prompt_rejected",
                    prompt_id=prompt_id,
                    provider_requested=provider,
                    error="HARD STOP: web search blocked - rendered prompt contains personal data.",
                    **base_ctx,
                )
                return {"ok": False, "error": "HARD STOP: web search blocked - the rendered prompt contains personal data."}
            future: asyncio.Future = loop.create_future()
            self._pending_prompts[prompt_id] = future
            self._prompt_owners[prompt_id] = client
            if isinstance(task_id, str) and task_id:
                self._task_to_prompt[task_id] = prompt_id
                self._prompt_to_task[prompt_id] = task_id
            if context_only:
                self._context_only_prompts.add(prompt_id)
            started_at = time.monotonic()
            prompt_ctx = {
                **base_ctx,
                "prompt_id": prompt_id,
                "provider_requested": provider,
                "lock_key": lock_key,
                "context_only": context_only,
            }
            self._prompt_audit[prompt_id] = {**prompt_ctx, "_started": started_at}
            self._audit.record(
                "bridge.prompt_dispatched",
                prompt_chars=len(prompt),
                context_files_count=context_files_count,
                **prompt_ctx,
            )
            try:
                sent = await self._send_client(
                    client,
                    {
                        "type": "submit_prompt",
                        "id": prompt_id,
                        "prompt": prompt,
                        "metadata": metadata or {},
                    },
                )
                if not sent:
                    self._audit.record(
                        "bridge.prompt_rejected",
                        error="The Snapgent extension disconnected before the prompt could be delivered.",
                        **self._audit_fields_for_prompt(prompt_id),
                    )
                    return {"ok": False, "error": "The Snapgent extension disconnected before the prompt could be delivered."}
                result = await asyncio.wait_for(future, remaining)
                duration_ms = round((time.monotonic() - started_at) * 1000)
                self._audit.record(
                    "bridge.prompt_resolved",
                    ok=bool(result.get("ok")),
                    duration_ms=duration_ms,
                    reply_chars=len(str(result.get("text") or "")),
                    error=activity_audit.sanitize_text(result.get("error")),
                    **self._audit_fields_for_prompt(prompt_id),
                )
                return result
            except asyncio.TimeoutError:
                duration_ms = round((time.monotonic() - started_at) * 1000)
                self._audit.record(
                    "bridge.prompt_timeout",
                    duration_ms=duration_ms,
                    **self._audit_fields_for_prompt(prompt_id),
                )
                # Tell the tab to stop generating. Without this the web AI keeps
                # streaming after the caller has given up, and the tab refuses
                # every later prompt until someone reloads the page by hand.
                try:
                    owner = self._prompt_owners.get(prompt_id) or client
                    await self._send_client(owner, {"type": "cancel_prompt", "id": prompt_id})
                    log(f"prompt {prompt_id} timed out; asked the extension to stop")
                except Exception:  # noqa: BLE001 - the deadline is what matters
                    pass
                return timed_out
            finally:
                self._pending_prompts.pop(prompt_id, None)
                self._prompt_owners.pop(prompt_id, None)
                self._prompt_audit.pop(prompt_id, None)
                self._context_only_prompts.discard(prompt_id)
                task_id = self._prompt_to_task.pop(prompt_id, None)
                if task_id:
                    self._task_to_prompt.pop(task_id, None)

    def _update_prompt_route_audit(self, prompt_id: str, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        entry = self._prompt_audit.get(prompt_id)
        if entry is None:
            return None
        provider = request.get("provider")
        if isinstance(provider, str) and provider.strip():
            entry["provider"] = activity_audit.sanitize_text(provider, 64)
        tab_id = request.get("tab_id")
        if isinstance(tab_id, int) and not isinstance(tab_id, bool):
            entry["tab_id"] = tab_id
        tab_url = activity_audit.sanitize_url(request.get("tab_url"))
        if tab_url:
            entry["tab_url"] = tab_url
        route = request.get("route")
        if isinstance(route, str) and route.strip():
            entry["route_tier"] = activity_audit.sanitize_text(route, 32)
        return self._audit_fields_for_prompt(prompt_id)

    async def _resolve_prompt(self, websocket: Any, request: Dict[str, Any]) -> None:
        prompt_id = request.get("prompt_id")
        # Only the socket the prompt was sent to may resolve it.
        if websocket is not self._prompt_owners.get(prompt_id):
            await self._send_client(websocket, {"type": "prompt_ack", "id": request.get("id")})
            return
        if isinstance(prompt_id, str):
            self._update_prompt_route_audit(prompt_id, request)
        future = self._pending_prompts.pop(prompt_id, None) if isinstance(prompt_id, str) else None
        if future is not None and not future.done():
            if request.get("ok"):
                future.set_result({"ok": True, "text": str(request.get("text") or "")})
            else:
                future.set_result({"ok": False, "error": str(request.get("error") or "The web AI failed.")})
        await self._send_client(websocket, {"type": "prompt_ack", "id": request.get("id")})

    async def _finalize_client(self, websocket: Any, origin: Optional[str]) -> None:
        """Drop every trace of a departing socket, even if its handler is cancelled."""
        self._client_token_auth.pop(websocket, None)
        if websocket in self.terminal_extensions:
            for relay_id, (owner, ext) in list(self.terminal_requests.items()):
                if ext is websocket:
                    await self._send_client(owner, {"type": "terminal_event", "request_id": relay_id, "event": "error", "data": "Browser extension disconnected."})
                    self.terminal_requests.pop(relay_id, None)
        self.terminal_extensions.discard(websocket)
        for key, (owner, _ext) in list(self.terminal_requests.items()):
            if owner is websocket:
                del self.terminal_requests[key]
        async with self._client_lock:
            self.clients.discard(websocket)
            remaining = bool(self.clients)
        # Fail prompts owned by the departing socket, optionally waiting
        # through a short reconnect grace window so MV3 worker restarts in
        # long sessions do not abort live browser generations.
        owns_prompts = any(owner is websocket for owner in self._prompt_owners.values())
        self._audit.record(
            "bridge.extension_disconnected",
            origin=activity_audit.sanitize_text(origin, 160),
            owns_prompts=owns_prompts,
            grace_seconds=self._disconnect_grace if (owns_prompts and self._disconnect_grace > 0) else 0,
        )
        if owns_prompts:
            if self._disconnect_grace > 0:
                loop = asyncio.get_running_loop()
                self._disconnect_timers[websocket] = loop.call_later(
                    self._disconnect_grace,
                    self._fail_pending_prompts,
                    "The extension disconnected.",
                    websocket,
                )
                log(f"extension disconnected; holding prompt(s) for {self._disconnect_grace:.0f}s reconnect grace")
            else:
                self._fail_pending_prompts("The extension disconnected.", owner=websocket)
                log("extension disconnected")
        elif not remaining and not self._disconnect_timers:
            self._fail_pending_prompts("The extension disconnected.")
            log("extension disconnected")
        else:
            log("extension disconnected")

    async def handle_client(self, websocket: Any, _path: Optional[str] = None) -> None:
        if self._auth_failures >= 20 and time.monotonic() >= self._auth_cooldown_until:
            # Cooldown is a one-shot penalty: reset the counter on expiry so a
            # single later bad token does not re-arm a permanent lockout.
            self._auth_cooldown_until = 0.0
            self._auth_failures = 0
        if time.monotonic() < self._auth_cooldown_until:
            self._log_rejection("cooldown", "rejected handshake during pairing cooldown")
            self._audit.record("bridge.handshake_rejected", reason="pairing_cooldown")
            await self._reject_handshake(websocket, "too many failed pairing attempts")
            return
        origin = header_value(websocket, "Origin")
        host = header_value(websocket, "Host")
        if not host_allowed(host):
            self._log_rejection(
                f"host:{host}", f"rejected client with unauthorized host header {host!r}"
            )
            self._audit.record(
                "bridge.handshake_rejected",
                reason="unauthorized_host",
                host=activity_audit.sanitize_text(host, 128),
                origin=activity_audit.sanitize_text(origin, 160),
            )
            await self._reject_handshake(websocket, "unauthorized host header")
            return
        if not origin_allowed(origin):
            self._log_rejection(
                f"origin:{origin}", f"rejected client from origin {origin!r}"
            )
            self._audit.record(
                "bridge.handshake_rejected",
                reason="origin_not_allowed",
                origin=activity_audit.sanitize_text(origin, 160),
            )
            await self._reject_handshake(websocket, "origin not allowed")
            return
        # Extensions are trusted on their Origin alone for ordinary prompts,
        # but privileged state-changing requests still require the token.
        presented = presented_token(websocket) if self.token else ""
        has_token = bool(presented and token_matches(presented, self.token))
        if self.token and token_required_for(origin) and not has_token:
            self._auth_failures += 1
            if self._auth_failures >= 20:
                self._auth_cooldown_until = time.monotonic() + 30.0
                self._log_rejection("cooldown", "pairing cooldown after repeated bad tokens")
            self._log_rejection(
                "token", "rejected client with a missing or invalid bridge token"
            )
            self._audit.record(
                "bridge.handshake_rejected",
                reason="bridge_token_required",
                origin=activity_audit.sanitize_text(origin, 160),
            )
            await self._reject_handshake(websocket, "bridge token required")
            return
        if has_token:
            self._auth_failures = 0
        self._client_token_auth[websocket] = has_token
        async with self._client_lock:
            self.clients.add(websocket)
            self._last_client = websocket
        adopted = self._adopt_orphaned_prompts(websocket)
        self._audit.record(
            "bridge.extension_reconnected" if adopted else "bridge.extension_connected",
            origin=activity_audit.sanitize_text(origin, 160),
            adopted_prompts=adopted,
            token_auth=has_token,
        )
        if adopted:
            log(f"extension reconnected; resumed {adopted} in-flight prompt(s)")
        else:
            log("extension connected")
        await self._send_client(websocket, self._connected_message())
        pending: set = set()
        limiter = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def _run(request: Dict[str, Any]) -> None:
            async with limiter:
                try:
                    await self._handle_request(websocket, request)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    log(f"request handler error: {error}")
                    await self._send_client(
                        websocket,
                        {
                            "type": "tool_result",
                            "id": request.get("id"),
                            "ok": False,
                            "kind": "tool_error",
                            "error": f"Bridge error: {error}",
                        },
                    )

        try:
            async for raw in websocket:
                if len(raw) > MAX_REQUEST_FRAME_BYTES:
                    await self._send_client(
                        websocket, {"type": "error", "error": "Request payload too large."}
                    )
                    continue
                try:
                    if len(raw) > BIG_PAYLOAD_THREAD_BYTES:
                        request = await asyncio.to_thread(json.loads, raw)
                    else:
                        request = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    # ValueError covers both JSONDecodeError (bad JSON) and
                    # UnicodeDecodeError (binary frame with invalid UTF-8).
                    await self._send_client(websocket, {"type": "error", "error": "Invalid JSON request."})
                    continue
                if not isinstance(request, dict):
                    await self._send_client(websocket, {"type": "error", "error": "Request must be a JSON object."})
                    continue
                if len(pending) >= MAX_PENDING_FRAMES:
                    await self._send_client(
                        websocket,
                        {"type": "error", "error": "Too many in-flight requests."},
                    )
                    continue
                task = asyncio.create_task(_run(request))
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            for task in list(pending):
                task.cancel()
            try:
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            finally:
                await self._finalize_client(websocket, origin)

    async def _terminal_relay(self, websocket: Any, request: Dict[str, Any], request_id: Any, kind: Any) -> bool:
        """CLI relay arms; False means kind is not a terminal kind."""
        if kind == "terminal_register":
            if self.token and not self._client_token_auth.get(websocket):
                await self._send_client(websocket, {"type": "error", "id": request_id, "error": "Bridge token required."})
            else:
                self.terminal_extensions.add(websocket)
                await self._send_client(websocket, {"type": "terminal_registered", "id": request_id, "ok": True})
            return True
        if kind in ("terminal_sessions", "terminal_prompt"):
            if self.token and not self._client_token_auth.get(websocket):
                await self._send_client(websocket, {"type": "error", "id": request_id, "error": "Bridge token required."})
                return True
            extensions = list(self.terminal_extensions)
            if len(extensions) != 1:
                await self._send_client(websocket, {"type": "error", "id": request_id, "error": "Expected one connected Snapgent extension. Reload the extension and chat tab."})
                return True
            if kind == "terminal_prompt" and (not isinstance(request.get("text"), str) or not request["text"].strip() or len(request["text"]) > 100000):
                await self._send_client(websocket, {"type": "error", "id": request_id, "error": "Prompt must contain 1-100000 characters."})
                return True
            relay_id = uuid.uuid4().hex
            self.terminal_requests[relay_id] = (websocket, extensions[0])
            await self._send_client(extensions[0], {"type": kind, "request_id": relay_id, "tab_id": request.get("tab_id"), "text": request.get("text")})
            return True
        if kind == "terminal_event":
            if websocket not in self.terminal_extensions:
                return True
            relay_id = request.get("request_id")
            entry = self.terminal_requests.get(relay_id)
            if entry and entry[1] is websocket:
                await self._send_client(entry[0], {"type": "terminal_event", "id": request.get("id"), "event": request.get("event"), "request_id": relay_id, "data": request.get("data")})
                if request.get("event") in ("done", "error", "sessions"):
                    self.terminal_requests.pop(relay_id, None)
            return True
        return False

    async def _handle_request(self, websocket: Any, request: Dict[str, Any]) -> None:
        request_id = request.get("id")
        kind = request.get("type")
        if kind in PRIVILEGED_REQUESTS and self.token and not self._client_token_auth.get(websocket):
            await self._send_client(
                websocket,
                {"id": request_id, "ok": False,
                 "error": "Bridge token required for this operation."},
            )
            return
        if await self._terminal_relay(websocket, request, request_id, kind):
            return
        if kind == "ping":
            await self._send_client(websocket, {"type": "pong", "id": request_id})
        elif kind == "list_tools":
            await self._send_client(
                websocket,
                {
                    **self._connected_message(),
                    "type": "tools",
                    "id": request_id,
                },
            )
        elif kind == "get_bridge_status":
            # Snapshot on the event loop thread: _server_status runs in the
            # worker thread below, where a concurrent restart/add_server could
            # mutate self.servers mid-iteration.
            status = await asyncio.to_thread(
                self.get_bridge_status, None, dict(self.servers)
            )
            await self._send_client(
                websocket,
                {"type": "bridge_status", "id": request_id, "status": status},
            )
        elif kind == "call_tool":
            await self._call_tool(websocket, request)
        elif kind == "restart_mcp":
            try:
                await self.stop_servers()
                await self.start_servers()
                response = {
                    "type": "mcp_status",
                    "id": request_id,
                    "ok": True,
                    "alive": any(server.alive for server in self.servers.values()),
                    "tools": self._catalog,
                    "servers": self._server_status(),
                }
            except (OSError, RuntimeError) as error:
                response = {"type": "mcp_status", "id": request_id, "ok": False, "alive": False, "error": str(error)}
            await self._send_client(websocket, response)
            await self.broadcast(self._connected_message())
        elif kind == "rotate_token":
            # One rotation at a time: two overlapping rotations would each
            # write a token and close sockets mid-flight, locking out the
            # client that saved the first one.
            async with self._rotate_lock:
                response = self.rotate_token(request_id)
                # Send the new token first: the client needs it before its socket
                # goes away, and the extension saves it as soon as the reply
                # arrives.
                await self._send_client(websocket, response)
                if response.get("ok"):
                    revoked = await self.revoke_clients()
                    log(f"revoked {revoked} authenticated connection(s) after the token rotation")
        elif kind == "add_server":
            await self._change_server(websocket, request, remove=False)
        elif kind == "remove_server":
            await self._change_server(websocket, request, remove=True)
        elif kind == "prompt_result":
            await self._resolve_prompt(websocket, request)
        elif kind == "prompt_routed":
            prompt_id = request.get("prompt_id")
            if isinstance(prompt_id, str) and websocket is self._prompt_owners.get(prompt_id):
                fields = self._update_prompt_route_audit(prompt_id, request)
                if fields is not None:
                    self._audit.record("bridge.prompt_routed", **fields)
        elif kind == "prompt_chunk":
            prompt_id = request.get("prompt_id")
            if isinstance(prompt_id, str) and websocket is self._prompt_owners.get(prompt_id):
                task_id = self._prompt_to_task.get(prompt_id)
                chunk_text = str(request.get("text") or "")
                if task_id and chunk_text and self._a2a_server is not None:
                    self._a2a_server.emit_chunk(task_id, chunk_text)
        else:
            await self._send_client(
                websocket,
                {"type": "error", "id": request_id, "error": f"Unknown bridge request: {kind}"},
            )

    async def _inline_restart_server(self, server: MCPServer, tool_name: str) -> bool:
        """Restart one server inline; return True when its tools are resolvable."""
        if server.next_restart_at > time.monotonic():
            return False
        log(f"[{server.server_id}] restarting before tool call {tool_name}.")
        if await server.start():
            server.next_restart_at = 0.0
            resolved, _ = self._resolve_tool(tool_name)
            return resolved is not None
        delay = server.record_restart_failure()
        log(f"[{server.server_id}] restart failed; backing off {delay:.0f}s before the next attempt.")
        return False

    async def _call_tool(self, websocket: Any, request: Dict[str, Any]) -> None:
        started = time.monotonic()
        request_id = request.get("id")
        name = request.get("name")
        arguments = request.get("arguments") or {}
        timeout = request.get("timeout", 120000)
        prompt_id = request.get("promptId")
        if not isinstance(name, str) or not isinstance(arguments, dict):
            self._record_tool_audit(
                name, None, arguments, prompt_id, started, False, "invalid", "Invalid tool call."
            )
            await self._send_client(
                websocket,
                {"type": "tool_result", "id": request_id, "ok": False, "error": "Invalid tool call."},
            )
            return
        if (isinstance(prompt_id, str) and prompt_id in self._context_only_prompts
                and self._prompt_owners.get(prompt_id) is websocket):
            self._record_tool_audit(
                name, None, arguments, prompt_id, started, False, "context_only",
                "This task is context-only; tool calls are disabled.",
            )
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": "context_only",
                    "error": "This task is context-only; tool calls are disabled. Use the provided context.",
                },
            )
            return
        try:
            timeout_seconds = max(1.0, min(float(timeout) / 1000, 300.0))
        except (TypeError, ValueError):
            timeout_seconds = 120.0
        server, tool_name = self._resolve_tool(name)
        if server is None:
            # One inline restart attempt before failing the call: a dead
            # subprocess should not surface as "unknown tool" while the
            # monitor is still backing off. Candidates: the server named in
            # "server/<name>" prefix, the extension-selected server, or -
            # for unqualified names - every configured server (usually one).
            candidates: List[MCPServer] = []
            if "/" in name:
                prefixed = self.servers.get(name.split("/", 1)[0])
                if prefixed is not None:
                    candidates.append(prefixed)
            allowed_hint = request.get("server")
            if isinstance(allowed_hint, str) and allowed_hint in self.servers:
                hinted = self.servers[allowed_hint]
                if hinted not in candidates:
                    candidates.append(hinted)
            if not candidates:
                candidates = list(self.servers.values())
            # A server can be alive but still starting (process spawned,
            # initialize/tools-list in flight, tools empty). Wait briefly
            # for it to become ready instead of failing as unknown_tool.
            for _ in range(10):
                starting = [
                    c for c in candidates if c.alive and not c.ready
                ]
                if not starting:
                    break
                await asyncio.sleep(0.5)
                server, tool_name = self._resolve_tool(name)
                if server is not None:
                    break
            for candidate in candidates:
                if candidate.alive:
                    continue
                if await self._inline_restart_server(candidate, name):
                    server, tool_name = self._resolve_tool(name)
                    if server is not None:
                        break
        # A server can be RESOLVED from cached tools yet already be dead (the
        # reader task may not have marked it dead yet). Restart it inline
        # instead of letting call_tool raise on a stale process object.
        if server is not None and not server.alive:
            if await self._inline_restart_server(server, name):
                server, tool_name = self._resolve_tool(name)
            else:
                server = None
        # Isolation: the extension states which server is selected. The bridge refuses to
        # run a tool that belongs to any other server (requests without the field keep
        # the old behaviour).
        allowed = request.get("server")
        if isinstance(allowed, str) and allowed:
            if server is None and "/" not in name:
                allowed_server = self.servers.get(allowed)
                if allowed_server and allowed_server.alive and any(t["name"] == name for t in allowed_server.tools):
                    server, tool_name = allowed_server, name
            if server is not None and server.server_id != allowed:
                err_msg = f"MCP tool not available for the selected server: {name}"
                self._record_tool_audit(
                    name, getattr(server, "server_id", None), arguments, prompt_id, started, False,
                    "unknown_tool", err_msg,
                )
                await self._send_client(
                    websocket,
                    {
                        "type": "tool_result",
                        "id": request_id,
                        "ok": False,
                        "kind": "unknown_tool",
                        "error": err_msg,
                    },
                )
                return
        if not server:
            err_msg = f"Unknown or unavailable MCP tool: {name}"
            self._record_tool_audit(
                name, None, arguments, prompt_id, started, False, "unknown_tool", err_msg
            )
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": "unknown_tool",
                    "error": err_msg,
                },
            )
            return
        server_id = getattr(server, "server_id", None)
        try:
            result = await server.call_tool(tool_name, arguments, timeout_seconds)
            text_parts = []
            images = []
            content = result.get("content", [])
            for item in content if isinstance(content, list) else []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    text_parts.append(item["text"])
                elif item.get("type") == "image" and isinstance(item.get("data"), str):
                    images.append(
                        {
                            "data": item["data"],
                            "mimeType": item.get("mimeType", "image/png"),
                        }
                    )
            structured = result.get("structuredContent")
            if not text_parts and structured is not None:
                try:
                    text_parts.append(json.dumps(structured, ensure_ascii=False))
                except (TypeError, ValueError):
                    text_parts.append(str(structured))
            text = "\n".join(text_parts)
            if len(text) > MAX_TOOL_RESULT_CHARS:
                marker = "\n[truncated]"
                text = text[:MAX_TOOL_RESULT_CHARS - len(marker)] + marker
            if result.get("isError"):
                self._record_tool_audit(
                    name, server_id, arguments, prompt_id, started, False, "tool_error",
                    text or "MCP tool failed.",
                )
                await self._send_client(
                    websocket,
                    {"type": "tool_result", "id": request_id, "ok": False, "error": text or "MCP tool failed."},
                )
            else:
                self._record_tool_audit(
                    name, server_id, arguments, prompt_id, started, True, "ok"
                )
                await self._send_client(
                    websocket,
                    {"type": "tool_result", "id": request_id, "ok": True, "text": text, "images": images},
                )
            # Never persist tool output: it can contain secrets read from the
            # workspace, and get_bridge_status tails this log back to clients.
            log(f"<- {name} (ok)")
        except (asyncio.TimeoutError, RuntimeError, OSError, ValueError) as error:
            message = str(error)
            err_kind = "timeout" if isinstance(error, asyncio.TimeoutError) else "tool_error"
            self._record_tool_audit(
                name, server_id, arguments, prompt_id, started, False, err_kind, message
            )
            await self._send_client(
                websocket,
                {
                    "type": "tool_result",
                    "id": request_id,
                    "ok": False,
                    "kind": err_kind,
                    "error": message,
                },
            )
            log(f"<- {name} ERROR: {message[:MAX_LOG_CHARS]}")

    def _resolve_tool(self, name: str) -> Tuple[Optional[MCPServer], str]:
        if "/" in name:
            server_id, bare_name = name.split("/", 1)
            server = self.servers.get(server_id)
            if server and server.alive and any(tool["name"] == bare_name for tool in server.tools):
                return server, bare_name
        matches = [
            (server, tool)
            for server in self.servers.values()
            if server.alive
            for tool in server.tools
            if tool["name"] == name
        ]
        if len(matches) == 1:
            return matches[0][0], name
        return None, name

    async def _change_server(
        self, websocket: Any, request: Dict[str, Any], remove: bool
    ) -> None:
        request_id = request.get("id")
        server_id = request.get("server_id")
        if (
            not isinstance(server_id, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", server_id)
        ):
            await self._send_client(
                websocket,
                {"type": "server_changed", "id": request_id, "ok": False, "error": "Invalid or protected MCP server id."},
            )
            return
        try:
            async with self._config_lock:
                await asyncio.to_thread(_write_server_config, server_id, remove, request)
            await self.stop_servers()
            await self.start_servers()
            await self._send_client(
                websocket,
                {"type": "server_changed", "id": request_id, "ok": True, "restarting": True},
            )
            await self.broadcast(self._connected_message())
        except (OSError, json.JSONDecodeError, RuntimeError) as error:
            await self._send_client(
                websocket,
                {"type": "server_changed", "id": request_id, "ok": False, "error": str(error)},
            )


def build_a2a_server(bridge: "Bridge", loop: asyncio.AbstractEventLoop) -> Any:
    """Return an A2A HTTP facade whose submit() runs bridge.submit_prompt."""
    import a2a_server

    try:
        port = int(os.environ.get("ZS_A2A_PORT", str(a2a_server.DEFAULT_PORT)))
    except ValueError:
        port = a2a_server.DEFAULT_PORT
    if not 0 <= port <= 65535:
        port = a2a_server.DEFAULT_PORT
    try:
        timeout_ms = int(os.environ.get("ZS_A2A_TIMEOUT_MS", str(a2a_server.DEFAULT_TIMEOUT_MS)))
    except ValueError:
        timeout_ms = a2a_server.DEFAULT_TIMEOUT_MS
    # A file next to the bridge token, so a local agent reads it instead of
    # copying the value out of the terminal.
    token = (os.environ.get("ZS_A2A_TOKEN") or "").strip()
    token_created = False
    if not token:
        token, token_created = load_or_create_token(a2a_token_path(), "A2A token", log)
        token = token or secrets.token_urlsafe(32)
        if token_created:
            # Path only, never the value: bridge_debug.log is world-readable.
            log(f"A2A token created at {a2a_token_path()}")

    server_ref: List[Any] = [None]

    def submit(
        prompt: str,
        task_timeout: float,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        srv = server_ref[0]
        tid = srv.current_task_id() if srv is not None else None
        audit_ctx = srv.current_audit_context() if srv is not None else None
        future = asyncio.run_coroutine_threadsafe(
            bridge.submit_prompt(
                prompt, task_timeout, metadata, task_id=tid, audit_context=audit_ctx
            ),
            loop,
        )
        try:
            return future.result(task_timeout + 60)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return {"ok": False, "error": "Timed out waiting for the browser bridge."}

    def on_cancel(task_id: str) -> None:
        asyncio.run_coroutine_threadsafe(bridge.cancel_task(task_id), loop)

    server = a2a_server.A2AServer(
        submit,
        host=HOST,
        port=port,
        token=token,
        base_url=f"http://{HOST}:{port}",
        timeout_ms=timeout_ms,
        on_cancel=on_cancel,
    )
    server_ref[0] = server
    bridge._a2a_server = server
    if bridge._disconnect_grace <= 0.0:
        raw_grace = (os.environ.get("ZS_DISCONNECT_GRACE_SECONDS") or "15").strip()
        try:
            bridge._disconnect_grace = max(0.0, float(raw_grace))
        except ValueError:
            bridge._disconnect_grace = 15.0
    return server


async def run() -> None:
    if websockets is None:
        raise RuntimeError(
            "The 'websockets' package is required. Install it with "
            f"'{sys.executable} -m pip install websockets'."
        )
    token, created = load_auth_token(log)
    if token is None and not auth_disabled():
        # A failed token read is not an operator choice to disable auth. Serve
        # nothing rather than an unauthenticated tool/state RPC server.
        raise SystemExit(
            "Refusing to start: the bridge token could not be loaded or created. "
            "Fix ~/.snapgent/bridge_token (or ZS_BRIDGE_TOKEN_FILE) or set "
            f"{AUTH_DISABLE_ENV}=0 only if auth is intentionally disabled."
        )
    bridge = Bridge(token)
    # Defense in depth above the token handshake: reject non-extension browser
    # origins at the WebSocket handshake itself. Any extension ID is accepted
    # (unpacked installs derive a different ID per machine); a hostile
    # extension is gated by the bridge token, not by this list.
    allowed_origins = [None, EXTENSION_ORIGIN_PATTERN]
    server = await websockets.serve(
        bridge.handle_client,
        HOST,
        PORT,
        origins=allowed_origins,
        max_size=MAX_REQUEST_FRAME_BYTES,
        max_queue=32,
        ping_interval=20,
        ping_timeout=90,
    )
    log(f"snapgent bridge v{BRIDGE_VERSION}")
    log(f"listening on ws://{HOST}:{PORT} - load the extension and open a supported AI chat")
    if token:
        if not token_required_for("chrome-extension://probe"):
            log(
                "auth: auto-pair enabled (extension origin allowlist); native "
                f"clients need the token from {token_path()}"
            )
        else:
            source = TOKEN_ENV if (os.environ.get(TOKEN_ENV) or "").strip() else str(token_path())
            log(
                f"auth: token required from every client (from {source}; "
                f"set {AUTH_DISABLE_ENV}=auto-pair to exempt extensions on a trusted host)"
            )
        if created:
            # The token itself never goes into the log: bridge_debug.log is a
            # world-readable file next to the workspace, and get_bridge_status
            # tails it back to every paired client. Extensions do not need it
            # at all; native clients read it from the file.
            log(f"bridge token created at {token_path()}")
    else:
        log(
            "WARNING: bridge token auth is disabled - any local process can call MCP tools. "
            f"Unset {AUTH_DISABLE_ENV} and restart the bridge to require a token."
        )
    loop = asyncio.get_running_loop()
    a2a = None
    if os.environ.get("ZS_A2A_DISABLE") != "1":
        try:
            a2a = build_a2a_server(bridge, loop)
            a2a.start()
            log(f"A2A agent card: http://{HOST}:{a2a.port}/.well-known/agent-card.json")
            # Printed for convenience, and kept in a 0600 file so an agent can
            # read it without copying out of the terminal. Never in the log
            # file: that one is world-readable and this token gates an RPC that
            # can write workspace files.
            print(f"A2A bearer token: {a2a.token}", flush=True)
            if not os.environ.get("ZS_A2A_TOKEN"):
                print(f"                 read it from {a2a_token_path()}", flush=True)
        except OSError as error:
            log(f"A2A server disabled: {error}")
            a2a = None
    stop_event = asyncio.Event()
    async def _startup_then_monitor() -> None:
        # Servers start in parallel after the websocket is already listening;
        # the monitor only begins once the initial startup has finished.
        try:
            await bridge.start_servers()
        except RuntimeError as error:
            log(f"config error: {error}")
        await _monitor_servers(bridge)

    monitor_task = asyncio.create_task(_startup_then_monitor())
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop_event.wait()
    finally:
        monitor_task.cancel()
        await asyncio.gather(monitor_task, return_exceptions=True)
        if a2a is not None:
            a2a.stop()
        server.close()
        await server.wait_closed()
        await bridge.stop_servers()
        log("bridge stopped")


async def _monitor_servers(bridge: Bridge) -> None:
    while True:
        await asyncio.sleep(5)
        changed = False
        for server in list(bridge.servers.values()):
            if server.alive:
                continue
            if server.next_restart_at > time.monotonic():
                continue  # backing off after consecutive failures
            log(f"[{server.server_id}] MCP server disconnected; restarting.")
            try:
                restarted = await server.start()
            except Exception as error:  # keep the monitor alive
                restarted = False
                server.error = str(error)
            if restarted:
                changed = True
            else:
                delay = server.record_restart_failure()
                log(
                    f"[{server.server_id}] restart failed; retrying in {delay:.0f}s "
                    f"(attempt {server.restart_attempts})."
                )
        if changed:
            bridge._rebuild_catalog()
            bridge._log_health()
            await bridge.broadcast(bridge._connected_message())


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (OSError, RuntimeError, ValueError) as error:
        log(f"FATAL: {error}")
        raise SystemExit(1)
