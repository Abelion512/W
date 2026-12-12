#!/usr/bin/env python3
"""Machine checks that replace agent-facing prose in this repo.

Each check here was a sentence in AGENTS.md, docs/code-standards.md, or a
skill file. The sentence is deleted only because this script (run in CI
and by tests/test_agent_text.py) fails when the fact stops being true.
Deviations kept from the old prose: line length ~100 (not 79/80), tests
in tests/ and e2e in e2e/ with a flat runtime root, sparse docstrings
outside new public Python APIs.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Line ceilings are a ratchet: they only ever go down. A change that
# grows a large file must extract helpers first.
LINE_CAPS = {
    "snapgent-extension/core/main.js": 3449,
    "snapgent-extension/core/ui-controller.js": 2156,
    "bridge.py": 1922,
    "workspace_mcp.py": 1312,
}
AGENTS_MAX_BYTES = 2000
# Agent-instructive tracked text after pruning (skills-src/ is vendored
# upstream source that generates core/antislop-data.js; it is a runtime
# asset for extension users, not repo-dev instructions, so excluded).
AGENT_TEXT_BUDGET = {"AGENTS.md": AGENTS_MAX_BYTES}


def failures():
    bad = []

    def check_lines(rel):
        p = ROOT / rel
        if not p.exists():
            bad.append(f"{rel}: missing")
            return ""
        return p.read_text(encoding="utf-8", errors="replace")

    agents = check_lines("AGENTS.md")
    if len(agents.encode()) > AGENTS_MAX_BYTES:
        bad.append(f"AGENTS.md: {len(agents.encode())} bytes > {AGENTS_MAX_BYTES} budget")
    if "code-standards" in agents:
        bad.append("AGENTS.md: must not point at docs/code-standards.md (deleted prose)")

    # Runtime deps: stdlib + websockets only (requirements.txt).
    req = check_lines("requirements.txt")
    deps = [ln.split(";")[0].strip() for ln in req.splitlines()
            if ln.strip() and not ln.startswith("#")]
    if any(not d.startswith("websockets") for d in deps):
        bad.append(f"requirements.txt: non-websockets runtime deps: {deps}")

    # Root stays importable (pyproject pythonpath): compile the flat modules.
    for mod in ("bridge.py", "workspace_mcp.py", "bridge_auth.py"):
        src = check_lines(mod)
        try:
            compile(src, mod, "exec")
        except SyntaxError as e:
            bad.append(f"{mod}: does not compile: {e}")

    # Every Node stub-DOM test file must run in CI (none silently skipped).
    ci = check_lines(".github/workflows/tests.yml")
    ci_tests = set(re.findall(r"snapgent-extension/tests/(test-[\w-]+\.js)", ci))
    on_disk = {p.name for p in (ROOT / "snapgent-extension/tests").glob("test-*.js")}
    for name in sorted(on_disk - ci_tests):
        bad.append(f"CI: {name} exists but is not run by tests.yml")

    # Commit/PR types: single source of truth is pr-title.yml.
    prt = check_lines(".github/workflows/pr-title.yml")
    types = set(re.findall(r"^\s{12}(\w+)\s*$", prt, re.M))
    for want in ("feat", "fix", "docs", "test", "chore"):
        if want not in types:
            bad.append(f"pr-title.yml: missing conventional type {want}")

    # No-subsystem growth in the large JS/Python files (ratchet above).
    for rel, cap in LINE_CAPS.items():
        p = ROOT / rel
        if p.exists():
            n = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            if n > cap:
                bad.append(f"{rel}: {n} lines > cap {cap} (extract helpers, lower cap)")

    # Fail-closed boundaries: no eval, no innerHTML assignment in shipped JS
    # (comments mentioning the words are fine).
    for p in list((ROOT / "snapgent-extension/core").glob("*.js")) + \
             list((ROOT / "snapgent-extension/providers").glob("*.js")) + \
             [ROOT / "snapgent-extension/background.js", ROOT / "snapgent-extension/popup.js"]:
        if not p.exists():
            continue
        for i, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            code = ln.split("//")[0]
            if re.search(r"\beval\s*\(", code) or re.search(r"\.innerHTML\s*=(?!=)", code):
                bad.append(f"{p.relative_to(ROOT)}:{i}: eval/innerHTML assignment")

    # Layout facts the old prose stated: tests and e2e live in own folders.
    for d in ("tests", "e2e", "docs", "snapgent-extension/core", "snapgent-extension/providers"):
        if not (ROOT / d).is_dir():
            bad.append(f"layout: missing dir {d}/")

    return bad


def main():
    bad = failures()
    for b in bad:
        print("FAIL", b)
    print(f"agent_text_check: {len(bad)} failure(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
