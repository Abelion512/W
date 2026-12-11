#!/usr/bin/env python3
import fnmatch
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

IGNORED_DIRECTORIES = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".next", "dist", "build",
}
MAX_RESULTS = 500
MAX_FILE_CHARS = 200_000
# Compiled once: outlines scan every line of a source file.
_OUTLINE_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)",
    r"^\s*class\s+([A-Za-z_]\w*)",
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)",
))
SAFE_PROJECT_SCRIPTS = {"build", "check", "format", "lint", "test", "typecheck"}
# Defense-in-depth, NOT a security boundary: this tool is RCE by design (it
# already runs arbitrary workspace commands), so a denylist can be bypassed
# via another interpreter (python -c, node -e, ...). It only stops the most
# common footguns from a confused agent: privilege escalation and raw-disk
# destruction. Deny is checked before any execution (approval-gate rule 1).
# Absolute arguments are normally left to bwrap (e.g. `ls /home` is a valid
# sandbox check), but well-known host secret files must never be readable even
# through the read-only root bind.
SENSITIVE_HOST_PATHS = (
    "/etc/passwd", "/etc/shadow", "/etc/sudoers", "/etc/ssh/",
    "/root/.ssh/", "/root/.snapgent/", "/.ssh/",
)

BLOCKED_COMMANDS = {
    "sudo", "su", "doas", "pkexec",
    "dd", "mkfs", "mkfs.ext4", "mkfs.xfs", "mkfs.btrfs", "mkfs.vfat",
    "fdisk", "parted", "shutdown", "reboot", "halt", "poweroff", "init",
}
# The default branch is never pushed or used as a PR head: every change goes
# through a feature branch and a pull request.
DEFAULT_BRANCHES = ("main", "master")
MAX_COMMAND_TIMEOUT = 300
MIN_COMMAND_TIMEOUT = 5
DEFAULT_COMMAND_TIMEOUT = 30


def get_root() -> Path:
    env_root = os.environ.get("ZS_WORKSPACE_ROOT") or os.environ.get("MCP_ROOT")
    if not env_root:
        raise RuntimeError(
            "Configured workspace root is not set. Set ZS_WORKSPACE_ROOT to the "
            "project folder."
        )
    candidate = Path(env_root).expanduser().resolve()
    if not candidate.is_dir():
        raise RuntimeError(f"Configured workspace root does not exist: {env_root}")
    return candidate


def normalize_target(rel_or_abs: str, root: Path) -> Path:
    path = Path(rel_or_abs or ".")
    if not path.is_absolute():
        path = root / path
    target = path.resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError(f"Path escapes workspace root: {rel_or_abs}") from error
    return target


def _parent_fd(target: Path, root: Path) -> int:
    """Open the validated parent as a dirfd so writes/deletes cannot follow a
    symlink swapped in after normalize_target validated the string."""
    parent = target.parent
    if not _inside_root(parent, root):
        raise ValueError(f"Path escapes workspace root: {parent}")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(parent, flags)
    try:
        real = Path(os.readlink(f"/proc/self/fd/{descriptor}")).resolve()
    except OSError:
        real = parent.resolve()
    if not _inside_root(real, root):
        os.close(descriptor)
        raise ValueError(f"Path escapes workspace root: {parent}")
    return descriptor


def _write_text_at(target: Path, root: Path, content: str, exclusive: bool = False) -> None:
    descriptor = _parent_fd(target, root)
    try:
        mode = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        mode |= os.O_EXCL if exclusive else os.O_TRUNC
        handle = os.open(target.name, mode, 0o666, dir_fd=descriptor)
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
    finally:
        os.close(descriptor)


def _relative(path: Path, root: Path) -> str:
    # Walkers build entries under an already-resolved root: a prefix slice avoids
    # pathlib's per-component parsing on every file in a large tree.
    root_text = str(root)
    text = str(path)
    prefix = root_text + os.sep
    if text.startswith(prefix):
        return text[len(prefix):].replace(os.sep, "/") or "."
    return path.relative_to(root).as_posix() or "."


def _inside_root(path: Path, root: Path) -> bool:
    """True iff the fully resolved path lives under the workspace root.

    Lexical containment is not enough: a symlink inside the workspace can
    point anywhere on disk, so every traversal must resolve before trusting
    the entry (symlink-traversal guard; hardening-patterns: destructive
    operations on derived paths).
    """
    try:
        path.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def _prune_dirs(dirs: List[str], current: Path, root: Path) -> List[str]:
    kept = []
    for name in dirs:
        if name in IGNORED_DIRECTORIES:
            continue
        candidate = current / name
        # Never descend into (or list) a symlinked dir that escapes the root.
        if candidate.is_symlink() and not _inside_root(candidate, root):
            continue
        kept.append(name)
    return sorted(kept)


def _iter_files(base: Path, root: Path) -> Iterable[Path]:
    if base.is_file():
        if _inside_root(base, root):
            yield base
        return
    for current, dirs, names in os.walk(base, followlinks=False):
        dirs[:] = _prune_dirs(dirs, Path(current), root)
        for name in sorted(names):
            candidate = Path(current) / name
            # Only symlinked files can escape the root: os.walk starts from a
            # resolved, validated base and _prune_dirs drops escaping dir
            # symlinks. Skipping resolve() for plain files removes a syscall
            # per entry, which dominates large trees.
            if candidate.is_symlink() and not _inside_root(candidate, root):
                continue
            yield candidate


def _sandbox_network_enabled() -> bool:
    value = os.environ.get("ZS_SANDBOX_NETWORK", "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _allow_unsandboxed() -> bool:
    """Explicit operator override for the fail-closed sandbox (default off)."""
    value = os.environ.get("ZS_ALLOW_UNSANDBOXED", "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


_SECURE_DEVNULL: Optional[str] = None


def _secure_devnull() -> Optional[str]:
    """Return a path to a regular, non-symlinkable /dev/null stand-in."""
    global _SECURE_DEVNULL
    if _SECURE_DEVNULL and os.path.isfile(_SECURE_DEVNULL) and not os.path.islink(
        _SECURE_DEVNULL
    ):
        # Every sandboxed command's >/dev/null lands in this file; reset it
        # per bind so a long-lived server cannot fill the host disk.
        try:
            open(_SECURE_DEVNULL, "w").close()
        except OSError:
            pass
        return _SECURE_DEVNULL
    try:
        fd, path = tempfile.mkstemp(prefix=".snapgent-devnull-", dir="/tmp")
    except OSError as exc:
        sys.stderr.write(
            "workspace_mcp: could not create sandbox /dev/null stand-in "
            f"({exc}); running command unsandboxed\n"
        )
        return None
    os.close(fd)
    _SECURE_DEVNULL = path
    return path


_BWRAP_USABLE: Optional[bool] = None


def _bwrap_usable() -> bool:
    global _BWRAP_USABLE
    if _BWRAP_USABLE is not None:
        return _BWRAP_USABLE
    bwrap = shutil.which("bwrap")
    if not bwrap:
        _BWRAP_USABLE = False
        return False
    try:
        # Probe the real flag set, not just --ro-bind: a host can pass the
        # trivial probe and still fail on user namespaces or --cap-drop.
        result = subprocess.run(
            [
                bwrap,
                "--die-with-parent",
                # Probe the namespaces actually used by _sandboxed_argv. Using
                # --unshare-all here would also require --unshare-net, so hosts
                # without netns support would fail the probe even though the
                # real command can run with network isolation left out.
                "--unshare-user",
                "--unshare-ipc",
                "--unshare-pid",
                "--unshare-uts",
                "--unshare-cgroup",
                "--cap-drop", "ALL",
                "--new-session",
                "--ro-bind", "/", "/",
                "--", "/bin/true",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _BWRAP_USABLE = False
        return False
    _BWRAP_USABLE = result.returncode == 0
    return _BWRAP_USABLE


_UNSHARE_NET_SUPPORTED: Optional[bool] = None


def _bwrap_supports_unshare_net() -> bool:
    global _UNSHARE_NET_SUPPORTED
    if _UNSHARE_NET_SUPPORTED is not None:
        return _UNSHARE_NET_SUPPORTED
    if not _bwrap_usable():
        _UNSHARE_NET_SUPPORTED = False
        return False
    bwrap = shutil.which("bwrap")
    if not bwrap:
        _UNSHARE_NET_SUPPORTED = False
        return False
    try:
        result = subprocess.run(
            [bwrap, "--unshare-net", "--ro-bind", "/", "/", "--", "/bin/true"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _UNSHARE_NET_SUPPORTED = False
        return False
    _UNSHARE_NET_SUPPORTED = result.returncode == 0
    return _UNSHARE_NET_SUPPORTED


def _fail_or_unsandboxed(command: List[str], warn: str, fatal: str) -> List[str]:
    if _allow_unsandboxed():
        sys.stderr.write(f"workspace_mcp: {warn}; running command unsandboxed\n")
        return list(command)
    raise RuntimeError(f"SECURITY FATAL: {fatal} Set ZS_ALLOW_UNSANDBOXED=1 to override.")


def _worktree_git_dir(root: Path) -> Optional[Path]:
    """Return the resolved common .git directory when root is a Git worktree."""
    dot_git = root / ".git"
    if dot_git.is_symlink():
        raise ValueError(
            f"Refusing symlinked .git in workspace root: {dot_git}"
        )
    if not dot_git.is_file():
        return None
    try:
        first_line = dot_git.read_text(encoding="utf-8", errors="strict").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    if not first_line.startswith("gitdir:"):
        return None
    raw_target = first_line[len("gitdir:"):].strip()
    if not raw_target:
        return None
    gitdir = Path(raw_target)
    if not gitdir.is_absolute():
        gitdir = (root / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    if not gitdir.is_dir() or not (gitdir / "HEAD").is_file():
        return None
    common_file = gitdir / "commondir"
    if common_file.is_file():
        try:
            common_rel = common_file.read_text(encoding="utf-8", errors="strict").strip()
            relative = Path(common_rel)
            if relative.is_absolute() or "\x00" in common_rel:
                return None
            if any(part not in ("..", ".") for part in relative.parts):
                return None
            common = (gitdir / relative).resolve()  # NOSONAR relative path restricted to '..' and checked against the parent git dir
            # Only a real worktree of THIS workspace may expose its parent .git
            # to the sandbox. Workspace file content controls gitdir, so do not
            # accept an arbitrary host path that merely has worktree layout.
            expected_common = (root.parent / ".git").resolve()
            if common != expected_common or gitdir.parent != expected_common / "worktrees":
                return None
            if not _inside_root(gitdir, root.parent):
                return None
            if common.is_dir() and (common / "HEAD").is_file() and common.name == ".git":
                return common
        except (OSError, UnicodeDecodeError):
            return None
    return gitdir if gitdir.name == ".git" else None


def _sandboxed_argv(command: List[str], root: Path) -> List[str]:
    """Wrap a command in bubblewrap (OpenAI/Anthropic-style OS sandbox).

    Filesystem: the host root is mounted read-only and only the workspace
    root (plus an ephemeral /tmp and, for Git worktrees, the parent .git dir)
    is writable; /home and /root are masked with tmpfs so user secrets
    outside the workspace are not readable.
    Network: disabled by default (ZS_SANDBOX_NETWORK=1 to allow).
    Namespace: user, IPC, PID, UTS and cgroup namespaces are unshared, all
    capabilities are dropped, and the session is detached from the parent.
    Fail closed: a missing or unusable bubblewrap raises RuntimeError. Set
    ZS_ALLOW_UNSANDBOXED=1 to fall back to an unsandboxed command instead.
    """
    root = Path(root)  # callers at the CLI/test boundary pass a str
    if os.name == "nt":
        return list(command)
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return _fail_or_unsandboxed(
            command,
            "bubblewrap not found",
            "bubblewrap (bwrap) not found; unsandboxed execution is disabled.",
        )
    if not _bwrap_usable():
        return _fail_or_unsandboxed(
            command,
            "bubblewrap unusable in this environment",
            "bubblewrap is unusable in this environment (user namespaces disabled or restricted).",
        )
    # A writable (regular-file) /dev/null: bwrap's --dev mount is nodev, so
    # device nodes cannot be opened O_RDWR, which breaks git and others.
    # Create it with O_EXCL|O_NOFOLLOW via mkstemp so a pre-existing symlink
    # in the world-writable /tmp cannot redirect the bind to an arbitrary
    # host file.
    devnull_path = _secure_devnull()
    if not devnull_path:
        return _fail_or_unsandboxed(
            command,
            "no secure /dev/null stand-in",
            "could not create the sandbox /dev/null stand-in.",
        )
    # Explicit namespaces instead of --unshare-all: the network namespace is
    # the one operators may need to opt back in (ZS_SANDBOX_NETWORK=1), so it
    # is added conditionally rather than implied.
    argv: List[str] = [
        bwrap,
        "--die-with-parent",
        "--unshare-user",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-cgroup",
        "--cap-drop", "ALL",
        "--new-session",
    ]
    if _sandbox_network_enabled():
        sys.stderr.write(
            "workspace_mcp: ZS_SANDBOX_NETWORK=1; network not isolated\n"
        )
    elif _bwrap_supports_unshare_net():
        argv.append("--unshare-net")
    else:
        sys.stderr.write(
            "workspace_mcp: bwrap --unshare-net unsupported; "
            "network not isolated\n"
        )
    argv += [
        # Mount order matters: the read-only host root must bind FIRST. Fresh
        # /proc and /dev mounts placed before it would be shadowed by the host
        # root bind, leaking host PIDs and devices into the sandbox.
        "--ro-bind", "/", "/",
        "--proc", "/proc",
        "--dev", "/dev",
        "--bind", devnull_path, "/dev/null",
        # Commands here never need runtime state or spool files, so hide the
        # host /run and /var (logs, sockets, package databases) entirely.
        "--tmpfs", "/run",
        "--tmpfs", "/var",
        # tmpfs /tmp first, then bind the workspace into it.
        "--tmpfs", "/tmp",
        "--dir", "/tmp/workspace",
        # Bind the workspace before masking /home, /root, /mnt, /media so a
        # workspace that lives under one of those directories is not hidden
        # by the empty tmpfs mounts. The source path is resolved against the
        # already-mounted host root (read-only at /), so it stays reachable.
        "--bind", str(root), "/tmp/workspace",
        "--tmpfs", "/home",
        "--tmpfs", "/root",
        "--tmpfs", "/mnt",
        "--tmpfs", "/media",
    ]
    worktree_git = _worktree_git_dir(root)
    if worktree_git is not None:
        argv += ["--bind", str(worktree_git), str(worktree_git)]
    argv += [
        "--chdir", "/tmp/workspace",
        # Only an explicit allowlist reaches the command: the server process
        # carries bridge/API secrets in its environment that must not leak
        # into sandboxed subprocess output.
        "--clearenv",
        "--setenv", "HOME", "/tmp",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
        "--setenv", "TERM", os.environ.get("TERM", "dumb"),
        "--setenv", "ZS_WORKSPACE_ROOT", "/tmp/workspace",
        "--",
    ]
    argv += list(command)
    return argv


def _run_process(command: List[str], root: Path, timeout: int = 30) -> str:
    """Run a sandboxed command and return at most MAX_FILE_CHARS of output.

    stdout/stderr are drained in capped chunks instead of being buffered whole,
    so a runaway command cannot exhaust memory before the cap is applied.
    """
    root = Path(root)  # callers at the CLI/test boundary pass a str
    sandboxed = _sandboxed_argv(list(command), root)
    process = subprocess.Popen(
        sandboxed,
        cwd=str(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    lock = threading.Lock()
    stored = {"bytes": 0}
    stdout_chunks: List[bytes] = []
    stderr_chunks: List[bytes] = []

    def drain(stream: Any, sink: List[bytes]) -> None:
        descriptor = stream.fileno()
        while True:
            try:
                data = os.read(descriptor, 65536)
            except OSError:
                return
            if not data:
                return
            with lock:
                if stored["bytes"] >= MAX_FILE_CHARS:
                    # Keep draining so the child cannot block on a full pipe.
                    continue
                keep = data[: MAX_FILE_CHARS - stored["bytes"]]
                sink.append(keep)
                stored["bytes"] += len(keep)

    readers = [
        threading.Thread(target=drain, args=(process.stdout, stdout_chunks), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr_chunks), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.wait()
        raise RuntimeError(f"Command timed out after {timeout}s") from error
    finally:
        for reader in readers:
            reader.join(timeout=5)
    # No unsandboxed retry here, ever: bwrap has already passed its
    # _bwrap_usable() probe by the time we get here, so a nonzero exit below
    # is the command's own result (an attacker-controlled stderr can say
    # "bwrap:" just as easily as a real setup failure can). Retrying outside
    # the sandbox would execute a failed command with full host access.
    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    output = stdout or stderr or "(no output)"
    if returncode:
        # On failure stderr carries the actual cause even when stdout has
        # partial output; keep both so the error is diagnosable.
        detail = "\n".join(part for part in (stdout, stderr) if part) or "(no output)"
        raise RuntimeError(
            f"Command exited with status {returncode}:\n{detail[:MAX_FILE_CHARS]}"
        )
    return output[:MAX_FILE_CHARS]



def get_workspace_info() -> Dict[str, Any]:
    root = get_root()
    return {
        "name": root.name,
        "path": str(root),
        "is_git_repository": (root / ".git").exists(),
    }


def get_project_info() -> Dict[str, Any]:
    root = get_root()
    info: Dict[str, Any] = {"workspace": root.name, "manifests": []}
    for filename in ("package.json", "pyproject.toml", "Cargo.toml", "go.mod", "pom.xml", "*.sln"):
        candidates = sorted(root.glob(filename))[:10]
        for candidate in candidates:
            if candidate.is_symlink() and not _inside_root(candidate, root):
                continue
            entry: Dict[str, Any] = {"path": _relative(candidate, root)}
            if candidate.name == "package.json":
                try:
                    package = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as error:
                    entry["error"] = str(error)
                else:
                    entry["name"] = package.get("name")
                    entry["scripts"] = package.get("scripts", {})
            info["manifests"].append(entry)
    return info


def list_dir(path: str = ".") -> List[Dict[str, str]]:
    root = get_root()
    target = normalize_target(path, root)
    if not target.exists():
        raise FileNotFoundError(f"Directory not found: {path}")
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")
    return [
        {
            "name": child.name,
            "path": _relative(child, root),
            "type": "directory" if child.is_dir() else "file",
        }
        for child in sorted(target.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
        if not child.is_symlink() or _inside_root(child, root)
    ]


def list_tree(path: str = ".", max_depth: int = 3) -> List[Dict[str, Any]]:
    root = get_root()
    target = normalize_target(path, root)
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")
    depth_limit = max(0, min(int(max_depth), 8))
    result: List[Dict[str, Any]] = []
    for current, dirs, files in os.walk(target, followlinks=False):
        current_path = Path(current)
        depth = len(current_path.relative_to(target).parts)
        dirs[:] = _prune_dirs(dirs, current_path, root)
        # os.walk already classified each name; no per-entry is_dir() stat needed.
        for names, entry_type in ((sorted(dirs), "directory"), (sorted(files), "file")):
            for name in names:
                entry_path = current_path / name
                if entry_path.is_symlink() and not _inside_root(entry_path, root):
                    continue
                result.append({
                    "path": _relative(entry_path, root),
                    "type": entry_type,
                })
                if len(result) >= MAX_RESULTS:
                    return result
        if depth >= depth_limit:
            dirs[:] = []
    return result


def find_files(path: str = ".", pattern: str = "*") -> List[str]:
    root = get_root()
    base = normalize_target(path, root)
    if not base.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if not base.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")
    matches: List[str] = []
    for file_path in _iter_files(base, root):
        if fnmatch.fnmatch(file_path.name, pattern) or fnmatch.fnmatch(
            _relative(file_path, base), pattern
        ):
            matches.append(_relative(file_path, root))
            if len(matches) >= MAX_RESULTS:
                break
    return matches


def search_files(path: str, query: str, file_pattern: str = "*", case_sensitive: bool = False) -> List[Dict[str, Any]]:
    root = get_root()
    target = normalize_target(path, root)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if not query.strip():
        raise ValueError("Search query cannot be empty.")
    needle = query if case_sensitive else query.lower()
    # A query containing a newline cannot match after per-line rstrip; keep the
    # old stripped compare for that rare case instead of matching the terminator.
    strip_lines = "\n" in needle or "\r" in needle
    matches: List[Dict[str, Any]] = []
    files = [target] if target.is_file() else _iter_files(target, root)
    for file_path in files:
        if not fnmatch.fnmatch(file_path.name, file_pattern):
            continue
        try:
            # Stream the file: a full read_text() copies every file into memory
            # even when the first line already matches.
            handle = file_path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line_number, line in enumerate(handle, start=1):
                # Match against the raw line: stripping every line costs two
                # allocations per line in a full-tree scan. Trim only hits.
                haystack = line.rstrip("\r\n") if strip_lines else line
                haystack = haystack if case_sensitive else haystack.lower()
                if needle in haystack:
                    matches.append({
                        "path": _relative(file_path, root),
                        "line": line_number,
                        "text": line.rstrip("\r\n")[:500],
                    })
                    if len(matches) >= MAX_RESULTS:
                        return matches
    return matches


def read_file(path: str) -> str:
    root = get_root()
    target = normalize_target(path, root)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    # Open through the validated parent dirfd with O_NOFOLLOW: a final
    # component swapped for an escaping symlink after validation cannot be
    # read. Compare the opened inode path to the validated target as well.
    descriptor = _parent_fd(target, root)
    handle = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            handle = os.open(target.name, flags, dir_fd=descriptor)
        except OSError:
            # The final component became a symlink after validation. Refuse to
            # follow it; an empty result is safer than leaking the target.
            return ""
        opened = Path(os.readlink(f"/proc/self/fd/{handle}")).resolve()
        if opened != target:
            raise ValueError(f"Path escapes workspace root: {path}")
        with os.fdopen(handle, "r", encoding="utf-8", errors="replace") as stream:
            handle = None
            content = stream.read()
    finally:
        if handle is not None:
            os.close(handle)
        os.close(descriptor)
    if len(content) > MAX_FILE_CHARS:
        return content[:MAX_FILE_CHARS] + "\n[truncated]"
    return content


def read_files(paths: List[str]) -> List[Dict[str, str]]:
    if len(paths) > 50:
        raise ValueError("Read at most 50 files per request.")
    return [{"path": path, "content": read_file(path)} for path in paths]


def _iter_file_lines(path: str, start: int = 1, stop: Optional[int] = None):
    """Yield (line number, text) straight from disk, without read_file's cap.

    Bounds are applied to the stream itself: a range near EOF must not rstrip
    and discard every preceding line.
    """
    target = normalize_target(path, get_root())
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    with target.open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(islice(stream, start - 1, stop), start=start):
            yield number, line.rstrip("\r\n")


def read_file_lines(path: str, start_line: int = 1, end_line: int = 200) -> str:
    if start_line < 1 or end_line < start_line:
        raise ValueError("Line numbers must be positive, and end_line must be >= start_line.")
    if end_line - start_line > 999:
        raise ValueError("Read at most 1000 lines per request.")
    selected = []
    used = 0
    for number, text in _iter_file_lines(path, start_line, end_line):
        if used + len(text) > MAX_FILE_CHARS:
            selected.append(f"{number}: {text[:max(0, MAX_FILE_CHARS - used)]}")
            selected.append("[truncated]")
            break
        selected.append(f"{number}: {text}")
        used += len(text) + len(str(number)) + 2
    return "\n".join(selected)


def get_file_info(path: str) -> Dict[str, Any]:
    root = get_root()
    target = normalize_target(path, root)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    stat = target.stat()
    return {
        "path": _relative(target, root),
        "type": "directory" if target.is_dir() else "file",
        "size_bytes": stat.st_size,
        "modified": stat.st_mtime,
        "suffix": target.suffix,
    }


def get_file_outline(path: str) -> List[Dict[str, Any]]:
    result = []
    for line_number, line in _iter_file_lines(path):
        for pattern in _OUTLINE_PATTERNS:
            match = pattern.search(line)
            if match:
                result.append({"name": match.group(1), "line": line_number})
                break
    return result[:MAX_RESULTS]


def create_file(path: str, content: str = "") -> str:
    root = get_root()
    target = normalize_target(path, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write_text_at(target, root, content, exclusive=True)
    except FileExistsError as error:
        raise FileExistsError(f"File already exists: {path}") from error
    return f"Created {_relative(target, root)}"


def write_file(path: str, content: str) -> str:
    root = get_root()
    target = normalize_target(path, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_text_at(target, root, content)
    return f"Saved {_relative(target, root)}"


def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    if not old_text:
        raise ValueError("old_text cannot be empty.")
    root = get_root()
    target = normalize_target(path, root)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    content = target.read_text(encoding="utf-8", errors="replace")
    occurrences = content.count(old_text)
    if occurrences == 0:
        raise ValueError("The exact old_text was not found.")
    if not replace_all and occurrences != 1:
        raise ValueError(f"old_text occurs {occurrences} times; provide a unique snippet or set replace_all.")
    updated = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
    _write_text_at(target, root, updated)
    return f"Updated {_relative(target, root)} ({occurrences if replace_all else 1} replacement(s))"


def create_directory(path: str) -> str:
    root = get_root()
    target = normalize_target(path, root)
    target.mkdir(parents=True, exist_ok=True)
    return f"Directory ready: {_relative(target, root)}"


def move_file(source: str, destination: str) -> str:
    root = get_root()
    source_path = normalize_target(source, root)
    destination_path = normalize_target(destination, root)
    if not source_path.is_file():
        raise FileNotFoundError(f"File not found: {source}")
    if destination_path.exists():
        raise FileExistsError(f"Destination already exists: {destination}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.rename(destination_path)
    return f"Moved {_relative(source_path, root)} to {_relative(destination_path, root)}"


def copy_file(source: str, destination: str) -> str:
    root = get_root()
    source_path = normalize_target(source, root)
    destination_path = normalize_target(destination, root)
    if not source_path.is_file():
        raise FileNotFoundError(f"File not found: {source}")
    if destination_path.exists():
        raise FileExistsError(f"Destination already exists: {destination}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, destination_path)
    return f"Copied {_relative(source_path, root)} to {_relative(destination_path, root)}"


def git_status() -> str:
    root = get_root()
    return _run_process(["git", "status", "--short", "--branch"], root)


def git_diff(path: str = "") -> str:
    root = get_root()
    command = ["git", "diff", "--"]
    if path:
        command.append(_relative(normalize_target(path, root), root))
    return _run_process(command, root)


def git_log(limit: int = 10) -> str:
    if limit < 1 or limit > 50:
        raise ValueError("limit must be between 1 and 50.")
    return _run_process(["git", "log", f"-{limit}", "--oneline", "--decorate"], get_root())


def git_branches() -> str:
    return _run_process(
        ["git", "branch", "--format=%(refname:short)"],
        get_root(),
    )


def delete_file(path: str) -> str:
    root = get_root()
    target = normalize_target(path, root)
    if target == root or ".git" in target.relative_to(root).parts:
        raise ValueError(f"Refusing to delete protected path: {path}")
    if target.is_dir():
        raise IsADirectoryError(f"Not a file (directories are not deleted): {path}")
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    descriptor = _parent_fd(target, root)
    try:
        os.unlink(target.name, dir_fd=descriptor)
    finally:
        os.close(descriptor)
    return f"Deleted {_relative(target, root)}"


def apply_patch(path: str, edits: List[Dict[str, Any]]) -> str:
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list.")
    root = get_root()
    target = normalize_target(path, root)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    content = target.read_text(encoding="utf-8", errors="replace")
    for index, edit in enumerate(edits, start=1):
        if not isinstance(edit, dict):
            raise ValueError(f"Edit {index} must be an object with old_text and new_text.")
        old_text = edit.get("old_text")
        new_text = edit.get("new_text")
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ValueError(f"Edit {index} needs a non-empty old_text and a string new_text.")
        occurrences = content.count(old_text)
        if occurrences != 1:
            raise ValueError(f"Edit {index}: old_text occurs {occurrences} times; it must match exactly once. No changes were written.")
        content = content.replace(old_text, new_text, 1)
    _write_text_at(target, root, content)
    return f"Patched {_relative(target, root)} ({len(edits)} edit(s))"


def git_add(paths: List[str]) -> str:
    if not isinstance(paths, list) or not paths:
        raise ValueError("paths must be a non-empty list.")
    root = get_root()
    relatives = [_relative(normalize_target(item, root), root) for item in paths]
    if "." in relatives:
        raise ValueError("Stage specific paths, not the whole workspace.")
    _run_process(["git", "add", "--", *relatives], root)
    return f"Staged {len(relatives)} path(s): " + ", ".join(relatives)


def git_commit(message: str) -> str:
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Commit message cannot be empty.")
    return _run_process(["git", "commit", "-m", message.strip()], get_root(), timeout=120)


def _host_process(command: List[str], timeout: int = 120) -> str:
    """Run a command on the HOST with the operator's environment (unsandboxed).

    Privileged path for the two operations the bubblewrap sandbox cannot do:
    pushing to a remote and opening a pull request both need network egress and
    the user's git/gh credentials, which the sandbox removes (--unshare-net,
    HOME on a tmpfs). Only the git push/PR helpers call this.
    """
    root = get_root()
    result = subprocess.run(
        command,
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=timeout,
        check=False,
    )
    stdout = result.stdout.strip()
    stderr = result.stderr.strip()
    output = stdout or stderr or "(no output)"
    if result.returncode:
        detail = "\n".join(part for part in (stdout, stderr) if part) or "(no output)"
        raise RuntimeError(
            f"Command exited with status {result.returncode}:\n{detail[:MAX_FILE_CHARS]}"
        )
    return output[:MAX_FILE_CHARS]


def _current_branch() -> str:
    return _host_process(["git", "rev-parse", "--abbrev-ref", "HEAD"]).strip()


def _has_upstream(branch: str) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{branch}@{{u}}"],
        cwd=str(get_root()),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.returncode == 0


def _require_feature_branch(branch: str) -> None:
    if branch in DEFAULT_BRANCHES:
        raise ValueError(
            f"Refusing to push or open a PR from the default branch {branch!r}; "
            "create a feature branch first."
        )


def _branch_arg(branch: str) -> str:
    if not branch or branch.startswith("-") or any(
        ch in branch for ch in " \t\n\r;&|<>$`\\"
    ):
        raise ValueError(f"illegal branch name: {branch!r}")
    return branch


def git_push(branch: str = "") -> str:
    """Push a feature branch to origin. The default branch is refused."""
    target = _branch_arg(branch.strip()) if branch.strip() else _current_branch()
    # A detached HEAD reports as "HEAD", not "", so an empty check alone would
    # let `git push -u origin HEAD` create a remote branch literally named HEAD.
    if not target or target == "HEAD":
        raise ValueError(
            "refusing to push a detached HEAD; check out a feature branch first."
        )
    _require_feature_branch(target)
    return _host_process(["git", "push", "-u", "origin", target], timeout=300)


def git_create_pr(title: str, body: str = "", base: str = "") -> str:
    """Open a pull request with gh. The default branch cannot be the head."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("PR title cannot be empty.")
    head = _current_branch()
    if head == "HEAD":
        raise ValueError(
            "refusing to open a PR from a detached HEAD; "
            "check out a feature branch first."
        )
    _require_feature_branch(head)
    if not _has_upstream(head):
        git_push(head)
    command = ["gh", "pr", "create", "--title", title.strip(), "--head", head]
    if isinstance(body, str) and body.strip():
        command += ["--body", body.strip()]
    if isinstance(base, str) and base.strip():
        command += ["--base", _branch_arg(base.strip())]
    return _host_process(command, timeout=120)




def _assert_command_contained(command: str, extra_args: List[str], root: Path) -> None:
    """Reject explicit path traversal and out-of-root executables.

    run_command is RCE by design, but it claims the workspace as its boundary.
    Every process goes through ``_run_process`` → ``_sandboxed_argv`` (bwrap is
    mandatory, so absolute host paths in *arguments* are already masked by the
    sandbox — rejecting them would break legitimate sandbox checks such as
    ``ls /home``). The two things worth catching here are traversal segments,
    and an executable path that points outside the workspace.
    """
    for value in [command, *extra_args]:
        if not value or value.startswith("-"):
            continue
        if ".." in re.split(r"[/\\]", value):
            raise ValueError(f"Path escapes workspace root: {value}")
        if isinstance(value, str) and value.startswith("/"):
            normalised = os.path.normpath(value)
            if any(normalised == p.rstrip("/") or normalised.startswith(p)
                   for p in SENSITIVE_HOST_PATHS):
                raise ValueError(f"Path escapes workspace root: {value}")
    executable = Path(command.strip())
    # Always resolve, including a bare "./alias": a relative symlink in the
    # workspace can point at a blocked host binary while its own name is benign.
    resolved = executable.resolve() if executable.is_absolute() else (root / executable).resolve()
    if not _inside_root(resolved, root):
        raise ValueError(f"Command path escapes workspace root: {command}")
    if resolved.name in BLOCKED_COMMANDS:
        raise ValueError(f"Command is blocked by policy: {resolved.name}")


def run_command(
    command: str,
    args: Optional[List[str]] = None,
    timeout: Optional[int] = None,
) -> str:
    if not command.strip():
        raise ValueError("Command cannot be empty.")
    root = get_root()
    extra_args = [] if args is None else args
    if not isinstance(extra_args, list) or not all(
        isinstance(arg, str) for arg in extra_args
    ):
        raise ValueError("args must be an array of strings.")
    binary = Path(command.strip()).name
    # Exact-binary deny (never prefix): "sudo" is blocked, "sudoku" is not an
    # issue because only the basename is compared, and a path like
    # "/usr/bin/sudo" still resolves to the blocked basename.
    if binary in BLOCKED_COMMANDS:
        raise ValueError(f"Command is blocked by policy: {binary}")
    _assert_command_contained(command.strip(), extra_args, root)
    requested = timeout if timeout is not None else DEFAULT_COMMAND_TIMEOUT
    try:
        timeout_seconds = int(requested)
    except (TypeError, ValueError):
        raise ValueError("timeout must be an integer number of seconds.")
    if timeout_seconds < MIN_COMMAND_TIMEOUT or timeout_seconds > MAX_COMMAND_TIMEOUT:
        raise ValueError(
            f"timeout must be between {MIN_COMMAND_TIMEOUT} and {MAX_COMMAND_TIMEOUT} seconds."
        )
    if os.name == "nt":
        # cmd.exe /c reintroduces a shell: metacharacters in the command string
        # would chain extra commands, so reject them on this branch. On POSIX
        # shell=False keeps every arg a single argv entry.
        if any(ch in command for ch in "&|;<>`\n\r") or any(
            ch in arg for ch in "&|;<>`\n\r" for arg in extra_args
        ):
            raise ValueError("Shell metacharacters are not allowed in command or args.")
        return _run_process(["cmd.exe", "/c", command, *extra_args], root, timeout=timeout_seconds)
    return _run_process([command, *extra_args], root, timeout=timeout_seconds)


def _pyproject_script_command(script: str, root: Path) -> Optional[List[str]]:
    """Resolve [tool.snapgent.scripts] from pyproject.toml for non-JS projects."""
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise RuntimeError(f"Could not read pyproject.toml: {error}") from error
    scripts = (data.get("tool") or {}).get("snapgent", {}).get("scripts") or {}
    command = scripts.get(script)
    if not isinstance(command, str) or not command.strip():
        return None
    return shlex.split(command)


def _package_script_command(script: str, root: Path) -> List[str]:
    if script not in SAFE_PROJECT_SCRIPTS:
        raise ValueError(f"Script must be one of: {', '.join(sorted(SAFE_PROJECT_SCRIPTS))}.")
    package_path = root / "package.json"
    if not package_path.is_file():
        fallback = _pyproject_script_command(script, root)
        if fallback is not None:
            return fallback
        raise FileNotFoundError(
            "No package.json found, and pyproject.toml defines no "
            f"[tool.snapgent.scripts.{script}] command."
        )
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read package.json: {error}") from error
    if script not in (package.get("scripts") or {}):
        raise ValueError(f"package.json does not define the '{script}' script.")
    manager = "npm"
    if (root / "pnpm-lock.yaml").exists():
        manager = "pnpm"
    elif (root / "yarn.lock").exists():
        manager = "yarn"
    elif (root / "bun.lock").exists() or (root / "bun.lockb").exists():
        manager = "bun"
    if os.name == "nt":
        return ["cmd.exe", "/c", manager, "run", script]
    return [manager, "run", script]


def run_project_script(script: str) -> str:
    root = get_root()
    return _run_process(_package_script_command(script, root), root, timeout=300)


def run_tests() -> str:
    root = get_root()
    if (root / "package.json").is_file():
        return run_project_script("test")
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
        # pytest being named in the manifest does not mean it is installed. A
        # bare `python -m pytest` then exits 1 with "No module named pytest",
        # which looks like a failing suite. Use stdlib unittest in that case.
        try:
            has_pytest = importlib.util.find_spec("pytest") is not None
        except (ImportError, ValueError):
            has_pytest = False
        if has_pytest:
            return _run_process([sys.executable, "-m", "pytest"], root, timeout=300)
        if (root / "tests").is_dir():
            return _run_process(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                root,
                timeout=300,
            )
        raise RuntimeError("pytest is not installed and no tests/ directory exists.")
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        return _run_process(["dotnet", "test"], root, timeout=300)
    raise FileNotFoundError("No supported test setup found (package.json, pytest, or .NET project).")


def _tool(name: str, description: str, properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }


STR = {"type": "string"}
TOOLS = [
    _tool("get_workspace_info", "Get the workspace name, path, and Git status.", {}),
    _tool("get_project_info", "Inspect common project manifests and package scripts.", {}),
    _tool("list_dir", "List files and folders in the workspace.", {"path": STR}),
    _tool("list_tree", "List a bounded tree of workspace files and folders.", {"path": STR, "max_depth": {"type": "integer", "minimum": 0, "maximum": 8}}),
    _tool("find_files", "Find workspace files by glob pattern.", {"path": STR, "pattern": STR}),
    _tool("search_files", "Search text in workspace files.", {"path": STR, "query": STR, "file_pattern": STR, "case_sensitive": {"type": "boolean"}}, ["path", "query"]),
    _tool("read_file", "Read a UTF-8 text file in the workspace.", {"path": STR}, ["path"]),
    _tool("read_files", "Read up to 50 workspace files.", {"paths": {"type": "array", "items": STR}}, ["paths"]),
    _tool("read_file_lines", "Read a bounded line range from a workspace file.", {"path": STR, "start_line": {"type": "integer", "minimum": 1}, "end_line": {"type": "integer", "minimum": 1}}, ["path"]),
    _tool("get_file_info", "Get size, type, extension, and modification time for a workspace path.", {"path": STR}, ["path"]),
    _tool("get_file_outline", "List class and function declarations from a source file.", {"path": STR}, ["path"]),
    _tool("create_file", "Create a new file without overwriting an existing file.", {"path": STR, "content": STR}, ["path"]),
    _tool("write_file", "Write or replace a UTF-8 text file inside the workspace.", {"path": STR, "content": STR}, ["path", "content"]),
    _tool("edit_file", "Replace an exact text snippet; by default the snippet must be unique.", {"path": STR, "old_text": STR, "new_text": STR, "replace_all": {"type": "boolean"}}, ["path", "old_text", "new_text"]),
    _tool("create_directory", "Create a directory inside the workspace.", {"path": STR}, ["path"]),
    _tool("move_file", "Move a file inside the workspace without overwriting a destination.", {"source": STR, "destination": STR}, ["source", "destination"]),
    _tool("copy_file", "Copy a file inside the workspace without overwriting a destination.", {"source": STR, "destination": STR}, ["source", "destination"]),
    _tool("git_status", "Show the current Git branch and working-tree status.", {}),
    _tool("git_diff", "Show unstaged Git changes, optionally for one workspace path.", {"path": STR}),
    _tool("git_log", "Show recent Git commits.", {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}),
    _tool("git_branches", "List local Git branches.", {}),
    _tool("run_command", "Run a command with the workspace as its working directory. Privilege-escalation and raw-disk binaries (sudo, dd, mkfs, ...) are blocked; timeout is capped at 300s.", {"command": STR, "args": {"type": "array", "items": STR}, "timeout": {"type": "integer", "minimum": 5, "maximum": 300}}, ["command"]),
    _tool("run_project_script", "Run a named safe script (build, check, format, lint, test, typecheck) from package.json.", {"script": STR}, ["script"]),
    _tool("run_tests", "Run the workspace test script, pytest, or .NET tests when configured.", {}),
    _tool("delete_file", "Delete one file inside the workspace; directories, the workspace root, and .git are refused.", {"path": STR}, ["path"]),
    _tool("apply_patch", "Apply several exact text replacements to one file; each old_text must match exactly once and nothing is written if any edit fails.", {"path": STR, "edits": {"type": "array", "items": {"type": "object", "properties": {"old_text": STR, "new_text": STR}, "required": ["old_text", "new_text"]}}}, ["path", "edits"]),
    _tool("git_add", "Stage specific workspace paths; staging the whole workspace is refused.", {"paths": {"type": "array", "items": STR}}, ["paths"]),
    _tool("git_commit", "Commit the currently staged changes with a message; no auto-staging and no amend.", {"message": STR}, ["message"]),
    _tool("git_push", "Push a feature branch to origin with -u; the default branch (main/master) is refused.", {"branch": STR}),
    _tool("git_create_pr", "Open a pull request with gh; the default branch cannot be the head. Pushes first when the branch has no upstream.", {"title": STR, "body": STR, "base": STR}, ["title"]),
]


def tool_dispatch(name: str, args: Dict[str, Any]) -> Any:
    handlers = {
        "get_workspace_info": lambda: get_workspace_info(),
        "get_project_info": lambda: get_project_info(),
        "list_dir": lambda: list_dir(args.get("path", ".")),
        "list_tree": lambda: list_tree(args.get("path", "."), args.get("max_depth", 3)),
        "find_files": lambda: find_files(args.get("path", "."), args.get("pattern", "*")),
        "search_files": lambda: search_files(args["path"], args["query"], args.get("file_pattern", "*"), args.get("case_sensitive", False)),
        "read_file": lambda: read_file(args["path"]),
        "read_files": lambda: read_files(args["paths"]),
        "read_file_lines": lambda: read_file_lines(args["path"], args.get("start_line", 1), args.get("end_line", 200)),
        "get_file_info": lambda: get_file_info(args["path"]),
        "get_file_outline": lambda: get_file_outline(args["path"]),
        "create_file": lambda: create_file(args["path"], args.get("content", "")),
        "write_file": lambda: write_file(args["path"], args["content"]),
        "edit_file": lambda: edit_file(args["path"], args["old_text"], args["new_text"], args.get("replace_all", False)),
        "create_directory": lambda: create_directory(args["path"]),
        "move_file": lambda: move_file(args["source"], args["destination"]),
        "copy_file": lambda: copy_file(args["source"], args["destination"]),
        "git_status": lambda: git_status(),
        "git_diff": lambda: git_diff(args.get("path", "")),
        "git_log": lambda: git_log(args.get("limit", 10)),
        "git_branches": lambda: git_branches(),
        "run_command": lambda: run_command(args["command"], args.get("args", []), args.get("timeout")),
        "run_project_script": lambda: run_project_script(args["script"]),
        "run_tests": lambda: run_tests(),
        "delete_file": lambda: delete_file(args["path"]),
        "apply_patch": lambda: apply_patch(args["path"], args["edits"]),
        "git_add": lambda: git_add(args["paths"]),
        "git_commit": lambda: git_commit(args["message"]),
        "git_push": lambda: git_push(args.get("branch", "")),
        "git_create_pr": lambda: git_create_pr(
            args["title"], args.get("body", ""), args.get("base", "")
        ),
    }
    handler = handlers.get(name)
    if handler is None:
        raise ValueError(f"Unknown tool: {name}")
    return handler()


def send_message(message: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(request: Dict[str, Any]) -> None:
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}

    if method in ("initialize", "ping"):
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "workspace-mcp", "version": "2.0.0"},
        } if method == "initialize" else {}
        send_message({"jsonrpc": "2.0", "id": request_id, "result": result})
        return

    if method == "tools/list":
        send_message({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        try:
            output = tool_dispatch(params.get("name", ""), params.get("arguments") or {})
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            send_message({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "structuredContent": {"result": output},
                },
            })
        except Exception as error:
            send_message({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": str(error)},
            })
        return

    if method == "notifications/initialized":
        return
    send_message({
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    })


if __name__ == "__main__":
    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            request = json.loads(stripped)
        except json.JSONDecodeError:
            send_message({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error."},
            })
            continue
        if isinstance(request, dict):
            handle_request(request)
