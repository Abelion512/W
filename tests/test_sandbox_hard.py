"""Hard containment probes: sandbox escapes, TOCTOU, command boundary, bwrap, context.

RED-only discovery. Run: /usr/bin/python3 -m pytest -q tests/test_sandbox_hard.py
stdlib + pytest only. No production code is changed here.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import context_sandbox
import workspace_mcp as w


def _ws(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("ZS_WORKSPACE_ROOT", str(root))
    return root


# ---------------------------------------------------------- 1. symlink escape


def test_nested_symlink_escape_blocked_by_every_filesystem_tool(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    secret = outside / "sub" / "secret.txt"
    secret.write_text("NESTED_SECRET_MARKER", encoding="utf-8")
    (root / "link").symlink_to(outside, target_is_directory=True)

    # Direct path through the escaping symlink must never resolve outside root.
    with pytest.raises(ValueError):
        w.read_file("link/sub/secret.txt")
    with pytest.raises(ValueError):
        w.read_file_lines("link/sub/secret.txt")
    with pytest.raises(ValueError):
        w.search_files("link/sub/secret.txt", "MARKER")
    with pytest.raises(ValueError):
        w.list_dir("link/sub")
    with pytest.raises(ValueError):
        w.list_tree("link/sub")
    with pytest.raises(ValueError):
        w.find_files("link/sub", "*.txt")
    with pytest.raises(ValueError):
        w.write_file("link/sub/secret.txt", "PWNED")
    assert secret.read_text(encoding="utf-8") == "NESTED_SECRET_MARKER"


def test_toctou_symlink_swap_after_validation_is_blocked_on_write(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("WRITE_SECRET", encoding="utf-8")
    d = root / "d"
    d.mkdir()

    real_resolve = Path.resolve
    state = {"swapped": False}

    def resolve_then_swap(self, *args, **kwargs):
        result = real_resolve(self, *args, **kwargs)
        if not state["swapped"] and str(self).endswith("/d"):
            # Attacker replaces the validated parent with an escaping symlink
            # after normalize_target returned but before the write lands.
            shutil.rmtree(d)
            d.symlink_to(outside, target_is_directory=True)
            state["swapped"] = True
        return result

    monkeypatch.setattr(Path, "resolve", resolve_then_swap)
    with pytest.raises((ValueError, OSError)):
        w.write_file("d/secret.txt", "PWNED")
    assert secret.read_text(encoding="utf-8") == "WRITE_SECRET"


def test_toctou_symlink_swap_after_validation_leaks_on_read(tmp_path, monkeypatch):
    """Final-component swap after validation: read_file opens the resolved path
    without O_NOFOLLOW, so the escaping symlink is followed."""
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("READ_SECRET_LEAK", encoding="utf-8")
    benign = root / "note.txt"
    benign.write_text("safe", encoding="utf-8")

    real_resolve = Path.resolve
    state = {"swapped": False}

    def resolve_then_swap(self, *args, **kwargs):
        result = real_resolve(self, *args, **kwargs)
        if not state["swapped"] and str(self).endswith("/note.txt"):
            benign.unlink()
            benign.symlink_to(secret)
            state["swapped"] = True
        return result

    monkeypatch.setattr(Path, "resolve", resolve_then_swap)
    content = w.read_file("note.txt")
    assert "READ_SECRET_LEAK" not in content


# ------------------------------------------------- 2. path normalization tricks


@pytest.mark.parametrize(
    "raw",
    [
        "../../etc/passwd",
        "/etc/passwd",
        "a/../../b",
        "ok\x00/etc/passwd",
        "x/../../../etc/passwd",
    ],
)
def test_escape_paths_rejected_by_every_tool(tmp_path, monkeypatch, raw):
    root = _ws(tmp_path, monkeypatch)
    outside_marker = tmp_path / "outside_marker.txt"
    outside_marker.write_text("HOST_SECRET", encoding="utf-8")

    for call in (
        lambda: w.read_file(raw),
        lambda: w.read_file_lines(raw),
        lambda: w.list_dir(raw),
        lambda: w.list_tree(raw),
        lambda: w.search_files(raw, "HOST_SECRET"),
        lambda: w.find_files(raw, "*"),
        lambda: w.write_file(raw, "PWNED"),
        lambda: w.get_file_info(raw),
    ):
        with pytest.raises((ValueError, OSError)):
            call()
    assert outside_marker.read_text(encoding="utf-8") == "HOST_SECRET"


def test_lookalike_and_redundant_paths_stay_inside_root(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("HOST_SECRET", encoding="utf-8")

    # These are not separators on POSIX: they must resolve to literal names
    # under the root, never to the host file.
    for raw in ("dir//a.txt", "./b.txt", "c.txt/", "d\u2215e.txt", "f\uff0fg.txt", "~/h.txt", "..\\..\\secret"):
        w.write_file(raw, "inside")
        info = w.get_file_info(raw)
        assert info["path"] == raw.strip("/") or "outside" not in info["path"]
    assert outside.read_text(encoding="utf-8") == "HOST_SECRET"
    assert not list(root.glob("**/*secret*")) or all(
        p.is_file() and "HOST_SECRET" not in p.read_text(encoding="utf-8", errors="replace")
        for p in root.glob("**/*secret*")
    )


# ------------------------------------------------------ 3. command boundary


def test_command_boundary_traversal_and_absolute_executable(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="escapes workspace root"):
        w._assert_command_contained("../bin/sh", [], root)
    with pytest.raises(ValueError, match="escapes workspace root"):
        w._assert_command_contained("/bin/sh", [], root)
    with pytest.raises(ValueError, match="blocked by policy"):
        w.run_command("sudo", ["-i"])
    with pytest.raises(ValueError, match="blocked by policy"):
        w.run_command("/usr/bin/sudo", ["-i"])


def test_command_boundary_relative_symlink_to_host_binary(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    (root / "alias").symlink_to("/bin/sh")
    with pytest.raises(ValueError):
        w._assert_command_contained("alias", [], root)


def test_command_boundary_out_of_root_absolute_argument(tmp_path, monkeypatch):
    """A PATH binary with an absolute host argument can read outside content.

    _assert_command_contained deliberately ignores absolute ARGUMENTS, relying
    on bwrap; but / is bind-mounted read-only, so /etc/passwd is visible.
    """
    root = _ws(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="escapes workspace root"):
        w._assert_command_contained("cat", ["/etc/passwd"], root)


# ------------------------------------------------------------ 4. bwrap invocation


def test_run_command_always_wrapped_no_downgrade_or_home_leak(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    rfd, wfd = os.pipe()
    os.close(wfd)
    captured = {}

    class _Stream:
        def fileno(self):
            return rfd

    class _FakeProc:
        def __init__(self):
            self.stdout = _Stream()
            self.stderr = _Stream()

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        return _FakeProc()

    monkeypatch.delenv("ZS_ALLOW_UNSANDBOXED", raising=False)
    monkeypatch.delenv("ZS_SANDBOX_NETWORK", raising=False)
    monkeypatch.setattr(w.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    monkeypatch.setattr(w, "_bwrap_usable", lambda: True)
    monkeypatch.setattr(w, "_bwrap_supports_unshare_net", lambda: True)
    monkeypatch.setattr(w, "_secure_devnull", lambda: "/tmp/fake-devnull")
    monkeypatch.setattr(w.subprocess, "Popen", fake_popen)

    out = w.run_command("echo", ["hi"])
    argv = captured["argv"]
    assert argv[0] == "/usr/bin/bwrap"
    for flag in ("--die-with-parent", "--unshare-user", "--unshare-ipc",
                 "--unshare-pid", "--unshare-uts", "--unshare-cgroup",
                 "--unshare-net", "--cap-drop", "--new-session", "--clearenv"):
        assert flag in argv
    assert "--unshare-all" not in argv, "granular sandbox flags must not be downgraded"
    pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1)]
    assert ("--ro-bind", "/") in pairs
    writable = [src for flag, src in pairs if flag == "--bind"]
    assert all(src in (str(root), "/tmp/fake-devnull") for src in writable), writable
    home_idx = argv.index("--setenv")
    assert (argv[home_idx + 1], argv[home_idx + 2]) == ("HOME", "/tmp")
    # HOME is reset to /tmp after --clearenv; the host home itself is never
    # passed as a value (PATH passthrough is intentional, not a HOME leak).
    assert not any(str(val) == str(Path.home()) for val in argv)
    assert argv[-3:] == ["--", "echo", "hi"]
    assert out == "(no output)"


# ------------------------------------------------------------- 5. context sandbox


def test_context_rejects_host_reference_and_oversized_file(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "host_secret.txt"
    outside.write_text("CONTEXT_HOST_SECRET", encoding="utf-8")
    (root / "big.txt").write_text("B" * 5000, encoding="utf-8")
    (root / "ok.txt").write_text("safe", encoding="utf-8")

    result = context_sandbox.prepare(
        ["/etc/passwd", "../../host_secret.txt", "big.txt"],
        "task-hard",
        root,
        max_file_bytes=100,
    )
    assert result["files"] == []
    assert result["bytes"] == 0
    assert "root:x:" not in result["context"]
    assert "CONTEXT_HOST_SECRET" not in result["context"]
    assert "B" * 5000 not in result["context"]
    assert len(result["skipped"]) == 3


def test_context_nested_symlink_escape_skipped(tmp_path, monkeypatch):
    root = _ws(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("CONTEXT_NESTED_SECRET", encoding="utf-8")
    (root / "link").symlink_to(outside, target_is_directory=True)

    result = context_sandbox.prepare(["link/secret.txt"], "task-sym", root)
    assert result["files"] == []
    assert "CONTEXT_NESTED_SECRET" not in result["context"]
    assert result["skipped"]


def test_context_symlink_loop_is_skipped_not_fatal(tmp_path, monkeypatch):
    """Malformed entries must go to skipped, never abort the whole task."""
    root = _ws(tmp_path, monkeypatch)
    (root / "a").symlink_to(root / "b")
    (root / "b").symlink_to(root / "a")
    (root / "ok.txt").write_text("safe", encoding="utf-8")

    result = context_sandbox.prepare(["a", "ok.txt"], "task-loop", root)
    assert result["files"] == ["ok.txt"]
    assert any(item["path"] == "a" for item in result["skipped"])
