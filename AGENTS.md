# AGENTS.md - webmcp

Rules that can be a test or lint live in code, not here:
`python3 scripts/agent_text_check.py` and `tests/test_agent_text.py` (CI).
Read the failing check, not old prose.

Judgment calls checks cannot catch:

- Runtime: Python stdlib + `websockets` only. A new dep needs a stated reason.
- `snapgent-extension/core/`: do not add new subsystems to `core/main.js`.
  Put them in `core/` or `providers/`. Large-file caps: `scripts/agent_text_check.py`.
- A behavior change ships with a test that fails without the change.
- Before a commit, show the message and wait for confirmation, unless the
  user said "commit now". Commit/PR types are enforced in `.github/workflows/pr-title.yml`.
- Visual proof is required: a new UI, a new feature/provider (e.g. Rudder,
  Ptero), or a popup/style change needs before/after screenshots in
  `docs/assets/`, linked in the PR/body. Text alone is not proof.
  Humans need the picture, not only agent text.
- Avoid broad rewrites of large files and full live e2e/A2A matrix runs
  before a change is stable.

## Parallel work

Canonical: https://github.com/Abelion512/hermes-4gent/blob/main/docs/engineering/parallel-work.md

1. One case, one owner. Claim it in the queue, then branch; one branch has one writer.
2. Branches run in parallel. Merges run one at a time, through the same gate.
3. Do not wait on another PR's CI. If your PR is waiting, work another branch.
4. CI verifies the work. Your own "green" claim does not.
5. Report the head sha and the status of each lane, not prose.
6. A UI change without visual proof in the PR body is not done.
