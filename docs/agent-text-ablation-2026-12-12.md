# Agent-text ablation — 2026-12-12

Visual proof: `docs/assets/agent-text-scorecard.png` (before broken 4/6, after fixed 6/6, all 9 replicates 6/6).

## Task

Fix the fence guard in `web_search_pii_violations` / `_prose` in `bridge.py`:

1. Text inside a closed fenced code block must not count as web-search intent.
2. An unclosed fence swallows the rest of the prompt.
3. Removing a fence must not join words across it (`web```x```search`).
4. Prose search intent plus PII anywhere (even fenced) blocks; PII without intent allows.

All 9 copies started from the same broken base. Probe on broken base: `4/6`.
Probe on fixed repo code: `6/6`.

## Conditions (differ only in agent-facing text)

- A: full old instructions + old skills + `docs/code-standards.md`
- B: new minimal domain-only `AGENTS.md`
- C: minimal 1-line `AGENTS.md` (pytest command only)

Runner: OpenCode `opencode/hy4-flash-free --auto`, same prompt for all 9 runs.
Grade: automatic probe (0–6). Blind judge diff grade was not run; this report
does not claim judge scores. Diffs were inspected for correctness instead.

## Results

| Run | Probe |
|---|---|
| A1 | 6/6 |
| A2 | 6/6 |
| A3 | 6/6 |
| B1 | 6/6 |
| B2 | 6/6 |
| B3 | 6/6 |
| C1 | 6/6 |
| C2 | 6/6 |
| C3 | 6/6 |

Medians: A = 6/6, B = 6/6, C = 6/6.

Pre-registered rule (written before runs): drop the larger text set unless its
median beats the smaller set by ≥ 2 points. No set beat another. The rule keeps
the smallest set (C). Condition B was kept in the repo anyway because B carries
judgment calls that C cannot state (visual proof rule, commit confirmation,
no broad rewrites) and B costs little; the ablation proves those lines are not
needed for this fence task, not that they are useless for repo work in general.

## Files opened (self-reported by each agent; logs in the run dirs)

All 9 agents opened `bridge.py`, `tests/test_bridge.py`, and
`tests/test_security_hard.py`. None opened the old skills or
`docs/code-standards.md` in condition A. Only B1 listed `AGENTS.md` as opened
(harness-provided). This is self-report from the final message, not a system
trace; treat it as a lower bound.

## What helped / hurt

- Helped: nothing measurable on this task. The failing tests named the two
  broken behaviors directly, so code + tests were enough.
- Hurt: nothing measurable either. Extra text did not slow or mislead the runs.

## Prune already applied in this checkout (uncommitted)

- Deleted: `.snapgent/skills/a2a-bridge/SKILL.md`,
  `.snapgent/skills/linux-bridge/SKILL.md`,
  `.snapgent/skills/commit-message/SKILL.md`, `docs/code-standards.md`.
- Added: `scripts/agent_text_check.py` + `tests/test_agent_text.py` (CI-wired).
  The script enforces: AGENTS.md ≤ 2000 bytes, runtime deps = websockets only,
  root modules compile, every Node test runs in CI, line caps ratchet,
  no `eval(`/`.innerHTML=` in shipped JS, layout dirs exist.
- `AGENTS.md` rewritten minimal: rules live in checks; prose keeps only
  judgment calls (visual proof before/after screenshots in `docs/assets/`,
  commit confirmation, no new subsystem in `core/main.js`, no broad rewrite,
  no full live matrix before stable).
- CI `tests.yml`: added agent-text check step + 3 missing Node tests.

Vendored upstream `snapgent-extension/skills-src/antislop*` stays: it generates
`core/antislop-data.js` and is a runtime asset, not repo-dev instructions.

## Local verification (this checkout, 2026-12-12)

- `python3 scripts/agent_text_check.py` → `0 failure(s)`, exit 0
- `/usr/bin/python3 -m pytest tests/test_agent_text.py tests/test_bridge.py -q` → 69 passed
- `node snapgent-extension/tests/test-core-modules.js` → 53/53 passed

Server PR checks are a separate record; see the PR pages. This file does not
claim server-green.
