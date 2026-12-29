---
name: handoff-lite
description: Wrap up or refresh an orchestration session by logging a concise history note, cleaning up PLAN.md/NOTES.md, and resetting BOARD.md (<= 20 lines) for a minimal-token restart. Manual invocation only.
user-invocable: true
disable-model-invocation: true
argument-hint: "[close | pause]"
---

# Handoff-lite

Clean up after an `orche-lite` run (or before rotating the coordinator) so the next session restarts cheaply.

Files: the workbench is `workflow/` on `main`, or `workflow/branches/<slug>/` on a branch/worktree: `BOARD.md` (≤20 lines), `PLAN.md`, `NOTES.md`. Permanent in `workflow/`: `history/YYYY-MM-DD-<slug>.md` (one per task; `-2` on same-day collision), optional `BACKLOG.md` (follow-ups) and `DEAD_ENDS.md` (no-retry constraints).

Workers: `python3 ~/.agents/skills/orche-lite/scripts/orche_helper.py cleanup RUN_ID` (or `inspect ID` / `archive RUN_ID ID`). Archive only idle, unarchived workers of this run or workspace (on a branch: its `cwd`); never touch running workers or other projects.

Never run `git commit` or `git push` unless explicitly requested.

## On `main` (or non-Git)

1. Archive lingering `[Orche]` workers. Read `BOARD.md` and any `PLAN.md` / `NOTES.md`.
2. Write the history file: `# YYYY-MM-DD <topic> (<keywords>, <agent>)`, `Completed:` (or `Paused: <reason>`), `Key notes:` (1–2 bullets), `Verification:` (commands and result), `Commits:` (hashes or `none`).
3. Closing: delete `PLAN.md`. Pausing: keep it or move remaining steps to `BACKLOG.md`.
4. Reset `NOTES.md` to `- none`, moving permanent constraints to `DEAD_ENDS.md`. In `BACKLOG.md` remove finished items and add follow-ups.
5. Rewrite `BOARD.md`. Idle: `- Status: idle`, `- Last completed: <1 line + history path>`, `- Waiting on User: <items or none>`. Paused: `- Status: paused`, remaining checklist, `- Next Baton: <tier/profile>`, `- Waiting on User: <items>`.
6. Verify `wc -l workflow/BOARD.md` ≤ 20.

## On a branch / worktree (`WF=workflow/branches/<slug>`)

- **Pause:** archive its idle workers. Keep `$WF/` (`BOARD.md` ≤20 lines with `Merge target: <branch>`, `PLAN.md`, `NOTES.md`). Do not touch root `workflow/` files.
- **Close and merge (only with explicit approval):** archive its idle workers. Read `Merge target:` from `$WF/BOARD.md` (if missing, ask; never assume `main`), merge the target into the branch, write the history file, update `BACKLOG.md`/`DEAD_ENDS.md`, remove `$WF/`, fast-forward the target.
