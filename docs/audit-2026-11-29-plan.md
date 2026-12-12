# Audit 2026-11-29 — continuation plan

Continuation target: Antigravity conversation `ef583a40-dbf2-4fe9-8cff-5295409f40a6`.
Antigravity app not running; swarm API (`127.0.0.1:37209`) unreachable. Work executed
in OpenCode with OpenCode workers + Hermes classification lane.

## Baseline

- `python3 -m pytest -q` -> 219 passed (31.40 s)
- Prior audits: `docs/audit-2026-11-20.md`, `docs/audit-followup-2026-11-22.md`,
  `docs/ui-audit-2026-11-23.md`, `docs/perf-audit-2026-11-23.md`,
  `docs/security-hardening-2026-11-22.md`, `docs/hermes-e2e-audit-2026-11-23.md`

## Lanes

| Lane | Worker | Test file | Status |
|---|---|---|---|
| UI/UX — Start button above input bar, model option click, full session lifecycle | OpenCode | `snapgent-extension/tests/test-ui-start-model-hard.js` | GREEN 26/26 |
| Stability/performance — teardown, repeated build, hostile frames | OpenCode | `snapgent-extension/tests/test-stability-hard.js` | GREEN 29/29 |
| Security — bridge/A2A trust boundaries, prompt injection, PII, auth | OpenCode | `tests/test_security_hard.py` | GREEN 16/16 |
| Sandbox — path containment, symlink, bwrap, context sandbox | OpenCode | `tests/test_sandbox_hard.py` | GREEN 16/16 |
| Full workflow start→finish | Lead + Hermes classification | prior scratch `worker_perf_workflow_report.md` + live rerun | PASS 22/22 runtime, 4 static RED |

Deliverables: `docs/audit-2026-11-29-report.html`, `docs/audit-2026-11-29-todo.md`, `docs/audit-2026-11-29-fix-log.md`.

## Fix phase (this session)

- All 12 hard RED checks fixed; four lanes GREEN.
- `pytest -q` 251 passed; `node --check` OK.
- `e2e/e2e_live.py` + `e2e/e2e_security_regressions.py` + full node suite re-run.
- Remaining open items documented in `docs/audit-2026-11-29-fix-log.md`.

## Rules

- Hard tests only. No ping-pong test-fix-trial. Red first, then one fix, then full suite.
- Never add runtime dependencies. Brave required for live browser work on this host.
- Workers write tests and report; lead applies fixes after classification.
- Severity: P0 critical → P1 high → P2 medium → P3 low.

## Verification gates

- [ ] `python3 -m pytest -q` full suite green
- [ ] Node stub-DOM tests green
- [ ] `node --check` on touched JS
- [ ] Full workflow e2e green
- [ ] Visual report generated
- [ ] Prioritized todo generated
