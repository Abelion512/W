# Lead/worker delegation: Hermes or OpenCode (lead) → webmcp (worker)

Date: 2026-11-29. Grounded in `a2a.md`, `model-routing.md`, `harness-loop.md`,
`WEB_AI_CAPABILITIES.md`, `hermes-e2e-audit-2026-11-23.md`.

## Actor split — read this first

| Role | What it is | How it talks |
|---|---|---|
| Lead | Hermes or OpenCode. Owns goal, scope, acceptance, retry. | Hermes: A2A client. OpenCode: MCP client + A2A client. |
| Worker | webmcp = `bridge.py` + extension + logged-in chat tabs. Supplies text only. | A2A `SendMessage` on `127.0.0.1:17614`. |
| Classifier | webmcp `background.js` `routeFor(metadata)`. Picks the web AI tab. | Metadata from the lead: `provider` > `modelTier` > `taskCategory` > `complexity`, then capability filters. |
| MCP worker | `workspace_mcp.py`, scoped by `ZS_WORKSPACE_ROOT`. File/git tools only. | stdio MCP, registered in `opencode.json`. |

Key correction: **MCP does not reach gemini/rudder.** `workspace_mcp.py` is a
scoped file server. OpenCode delegates text work to a web AI over the **same A2A
facade** Hermes uses. MCP is OpenCode's scoped hands; A2A is its delegation
channel. Same lead, two transports, distinct scopes.

## Use cases

| ID | Scenario | Lead | Metadata | Worker | Acceptance |
|---|---|---|---|---|---|
| UC1 | Quick one-line answer on small input | Hermes | `taskCategory=chat`, `provider=rudder` | rudder (4,000-char cap, 60 s warm-up, no vision) | exact reply, e.g. `PONG` |
| UC2 | Summarize a file with an image | Hermes | `taskCategory=summarize`, `needsVision=true` | gemini (vision, 1M window) | harness reply + local check |
| UC3 | Small refactor in one named file | Hermes | `taskCategory=code-edit`, `tier=balanced`, `provider=gemini` | gemini, one small prompt | `--check "pytest tests/test_x.py -q"` |
| UC4 | Review a diff against requirements | Hermes | `taskCategory=review`, `tier=deep` (or pin `gemini`) | gemini pinned; deep tier otherwise goes claude/chatgpt/kimi | harness loop, failed check fed back |
| UC5 | Fact needing the live web | Hermes | `needsWeb=true`, `avoidProviders=[rudder]` | gemini (site search) | verify against live page; never trust self-report |
| UC6 | Two workers race, first success wins | Hermes | `tasks/orchestrate`, `providers=[gemini,rudder]` | both tabs, parallel | one `TASK_STATE_COMPLETED` artifact |
| UC7 | OpenCode edits only the repo root | OpenCode | MCP `workspace` server, `ZS_WORKSPACE_ROOT` set | `workspace_mcp.py` | `git diff` + pytest, no path outside root |
| UC8 | OpenCode delegates text work | OpenCode | A2A `SendMessage`, `provider=gemini` or `rudder` | gemini / rudder | task state + artifact in `activity_audit.jsonl` |
| UC9 | Full cross-web behavior sweep | Either | `a2a_matrix_live.py`, cold + warm rounds | all 13 providers | STABLE / NOT STABLE verdict |

### Classification by scope (webmcp side)

Declared by the lead, not guessed from prompt text:

- `chat`, input ≤ 4,000 chars → `rudder` first. Plain conversation, no frontier quota.
- `needsVision=true` → `gemini` (rudder excluded: no vision).
- `needsWeb=true` → composer-Search providers; rudder has no Search toggle.
- Input > 4,000 chars → `gemini`; rudder truncates head/tail.
- `review`/`architecture` → `deep`; pin `gemini` only if quota rules allow.
- `provider` pin always wins; if that tab is closed, the active tab is used, never a different provider silently.

Lead keeps four decisions: what is asked, what files are visible (`contextFiles` /
`contextOnly`), what counts as done (local acceptance commands), whether to retry.
Worker cannot mark its own work successful.

## Real test — run in this order

Live steps need the bridge running, the unpacked extension loaded, logged-in tabs,
and CDP port 9222. Never in CI. Not run here.

### 1. Offline contract (no browser, no network)

```
/usr/bin/python3 -m pytest -q
node snapgent-extension/tests/test-a2a.js
node snapgent-extension/tests/test-rudder.js
```

Covers metadata pass-through, category/tier/pin routing, Rudder DOM shape.

### 2. Start the worker

```
bash Linux_Start.sh
export ZS_A2A_TOKEN=$(cat ~/.snapgent/a2a_token)
```

Agent card: `http://127.0.0.1:17614/.well-known/agent-card.json`.

### 3. Hermes lead — delegation probes

Use `scripts/a2a_call.py`, not native `a2a_call`: Hermes' plugin drops metadata,
which loses provider pinning and the audit trail (audit B3).

```
python3 scripts/a2a_call.py "Reply with exactly: PONG" --provider rudder --category chat
python3 scripts/a2a_call.py "Reply with exactly: PONG" --provider gemini --category chat
python3 scripts/a2a_call.py "Summarize this" --orchestrate gemini,rudder
```

### 4. Hermes lead — verified task with acceptance

```
python3 harness_loop.py \
  --goal "Explain why the retry loop can exit empty." \
  --file snapgent-extension/core/main.js \
  --check "pytest tests/test_bridge.py -q" \
  --provider gemini --category review --tier deep --iterations 2
```

Add `--context-only` for read-only tasks; drop it when the worker edits files.
Every attempt lands in `.snapgent/loops/<loop-id>.json`: prompt, reply, command,
exit code, output. Only local exit codes end the loop.

### 5. Cross-web behavior sweep

```
python3 e2e/a2a_matrix_live.py --only gemini,rudder --rounds 2 --timeout 540
python3 e2e/a2a_matrix_live.py --rounds 2 --timeout 540
```

First command is the requested gemini/rudder focus; second is "every AI web".
Round 1 is a cold fresh chat, round 2 warm. Each task brings its tab forward.
A provider with a quota message is marked BLOCKED, not retried.

### 6. OpenCode lead — MCP scope

`opencode.json` already registers `workspace_mcp.py` as stdio server `workspace`.
Ask OpenCode to: list MCP tools, read `VERSION`, edit one named file. Check with:

```
git diff
/usr/bin/python3 -m pytest -q
```

A path outside `ZS_WORKSPACE_ROOT` must fail with
`Path escapes workspace root: <path>`.

### 7. OpenCode lead — A2A delegation

Point OpenCode's A2A client at `http://127.0.0.1:17614` with the bearer token,
`SendMessage`, `metadata.provider=gemini` or `rudder`, timeout ≥ 1800 s. Verify:

```
python3 scripts/a2a_call.py --get TASK_ID
grep '"event":"bridge.prompt_routed"' logs/activity_audit.jsonl | tail -5
```

## Evidence to collect

- `status.state` = `TASK_STATE_COMPLETED` and a non-empty `artifacts[].parts[].text`.
- `logs/activity_audit.jsonl`: `prompt_id`, `provider_requested`, `provider`,
  `route_tier`, `harness`, `agent_id`, `session_id` (present with in-repo client;
  absent with native Hermes `a2a_call`).
- `.snapgent/loops/<id>.json` for retries and exact failure feedback.
- E2E per-provider line plus STABLE / NOT STABLE.

## Known failure modes before you trust a result

- Extension hard cap is 15 min; the facade advertises 30. Tasks at ~926–946 s
  end as `The task was cancelled: the caller stopped waiting.` Audit B1.
- Client disconnect does not cancel the server task; poll `tasks/get` instead.
- Rudder: 4,000-char send cap, ~60 s warm-up, sign-in modal guard.
- Gemini: ~45 s warm-up; one MCP round-trip took 106–806 s in the live audit.
  Keep prompts single-purpose and small.
- `requested_context_id` from Hermes is ignored; only server-issued contexts are
  reusable. Context continuity is not real across calls.
- A passing local check is evidence, not proof — it covers only what the check tests.
