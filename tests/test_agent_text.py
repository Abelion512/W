"""Executable replacements for deleted agent-facing prose.

Every test here pins one fact that used to be a sentence in AGENTS.md,
docs/code-standards.md, or a .snapgent skill. If a fact stops being
true, the test fails instead of an agent reading stale prose.
"""
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "agent_text_check", ROOT / "scripts" / "agent_text_check.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


class AgentTextTests(unittest.TestCase):
    def test_all_prose_rules_hold_as_code(self):
        self.assertEqual(_mod.failures(), [])

    def test_runtime_deps_are_stdlib_plus_websockets(self):
        req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        deps = [ln.split(";")[0].strip() for ln in req.splitlines()
                if ln.strip() and not ln.startswith("#")]
        self.assertTrue(deps)
        self.assertTrue(all(d.startswith("websockets") for d in deps))

    def test_root_modules_compile_and_import_path_is_root(self):
        for mod in ("bridge.py", "workspace_mcp.py", "bridge_auth.py"):
            compile((ROOT / mod).read_text(encoding="utf-8"), mod, "exec")
        self.assertIn('pythonpath = ["."]',
                      (ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_no_eval_or_innerhtml_assignment_in_shipped_js(self):
        import re
        files = list((ROOT / "snapgent-extension/core").glob("*.js")) + \
            list((ROOT / "snapgent-extension/providers").glob("*.js")) + \
            [ROOT / "snapgent-extension/background.js",
             ROOT / "snapgent-extension/popup.js"]
        offenders = []
        for p in files:
            if not p.exists():
                continue
            for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                code = ln.split("//")[0]
                if re.search(r"\beval\s*\(", code) or re.search(r"\.innerHTML\s*=(?!=)", code):
                    offenders.append(f"{p.relative_to(ROOT)}:{i}")
        self.assertEqual(offenders, [])

    def test_large_files_do_not_grow(self):
        for rel, cap in _mod.LINE_CAPS.items():
            n = len((ROOT / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(n, cap, f"{rel} grew past {cap}; extract helpers")

    def test_every_node_test_runs_in_ci(self):
        ci = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        for p in (ROOT / "snapgent-extension/tests").glob("test-*.js"):
            self.assertIn(p.name, ci, f"{p.name} not run in CI")

    def test_agents_file_stays_within_budget(self):
        data = (ROOT / "AGENTS.md").read_bytes()
        self.assertLessEqual(len(data), _mod.AGENTS_MAX_BYTES)

    def test_deleted_skill_prose_is_really_gone(self):
        for skill in ("a2a-bridge", "linux-bridge", "commit-message"):
            self.assertFalse(
                (ROOT / ".snapgent/skills" / skill / "SKILL.md").exists(),
                f"{skill} skill prose should be deleted (facts now in tests/CI)")
        self.assertFalse((ROOT / "docs/code-standards.md").exists())


if __name__ == "__main__":
    unittest.main()
