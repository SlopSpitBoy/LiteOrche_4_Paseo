---
name: handoff-lite
description: Save progress for the next session on request anytime (including "세션 정리해줘" or "Wrap up this session") or once when the main Orche-lite coordinator finishes an entire orchestration.
user-invocable: true
argument-hint: "[close | pause]"
---

# Handoff-lite

- **Manual:** honor requests anytime (`/handoff-lite`, `$handoff-lite`, “세션 정리해줘”, “핸드오프 해”, “Wrap up this session”), even during setup, work, failure, approval waits or solo sessions. No Orche-lite setup required. When the conversation gets long during work, ask the user first; if they agree, do the handoff right away.
- **Automatic:** only the main Orche-lite coordinator, once when the entire requested orchestration succeeds after required checks and reviews. Never on a worker, step, batch, review, retry, ongoing work, failure, pending approval, question, solo task, setup or help.

Files: the workbench is `workflow/` on `main`, or `workflow/branches/<slug>/` on a branch/worktree: `BOARD.md` (≤20 lines), `PLAN.md`, `NOTES.md`. Permanent in `workflow/`: `history/YYYY-MM-DD-<slug>.md` (one per task; `-2` on same-day collision), optional `BACKLOG.md` (follow-ups) and `DEAD_ENDS.md` (no-retry constraints).

## Record-only snapshot (automatic and default manual)

1. Use existing results and only needed documents. Identify the active workbench (replace `/` in branch names with `-`). On a branch or worktree write only there, never to root workflow files. If uncertain, ask rather than guessing.
2. Update or create its `BOARD.md` (≤20 lines). Preserve the merge target, open items and unrelated work. Record the request, current status, completed work, checks, active runs, blockers, remaining work and next action. For automatic handoff, use the main coordinator's original orchestration ID. Before writing, skip a duplicate automatic snapshot if the exact standalone line `Completed: <run_id>` already exists for that ID. Otherwise replace the matching `Active: <run_id>` line with `Completed: <run_id>` in the same update as the snapshot. Substitute the actual ID, without bullets or formatting. If the original ID is verified but the active line is missing, add the completion line. Never guess an ID. Manual requests always refresh current state, even without an ID; preserve existing markers and never mark unfinished work complete.
3. Verify the saved record. Report failures honestly. Stop here. Do not delete plans, reset notes, archive or stop workers, change Git state or merge.

## Manual cleanup only

Only proceed below on an explicit request for cleanup or close, never for an automatic handoff. If work is still active, take a snapshot instead. Preserve ongoing work.

Workers: `python3 ~/.agents/skills/orche-lite/scripts/orche_helper.py cleanup RUN_ID` (or `inspect ID` / `archive RUN_ID ID`). Archive only idle, unarchived workers of this run or workspace (on a branch: its `cwd`); never touch running workers or other projects.

Never run `git commit` or `git push` unless explicitly requested.

### On `main` (or non-Git)

1. Archive lingering `[Orche]` workers. Read `BOARD.md` and any `PLAN.md` / `NOTES.md`.
2. Write the history file: `# YYYY-MM-DD <topic> (<keywords>, <agent>)`, `Completed:` (or `Paused: <reason>`), `Key notes:` (1–2 bullets), `Verification:` (commands and result), `Commits:` (hashes or `none`).
3. Closing: delete `PLAN.md`. Pausing: keep it or move remaining steps to `BACKLOG.md`.
4. Reset `NOTES.md` to `- none`, moving permanent constraints to `DEAD_ENDS.md`. In `BACKLOG.md` remove finished items and add follow-ups.
5. Rewrite `BOARD.md`. Idle: `- Status: idle`, `- Last completed: <1 line + history path>`, `- Waiting on User: <items or none>`. Paused: `- Status: paused`, remaining checklist, `- Next Baton: <tier/profile>`, `- Waiting on User: <items>`.
6. Verify `wc -l workflow/BOARD.md` ≤ 20.

### On a branch / worktree (`WF=workflow/branches/<slug>`)

- **Pause:** archive its idle workers. Keep `$WF/` (`BOARD.md` ≤20 lines with `Merge target: <branch>`, `PLAN.md`, `NOTES.md`). Do not touch root `workflow/` files.
- **Close and merge (only with explicit approval):** archive its idle workers. Read `Merge target:` from `$WF/BOARD.md` (if missing, ask; never assume `main`), merge the target into the branch, write the history file, update `BACKLOG.md`/`DEAD_ENDS.md`, remove `$WF/`, fast-forward the target.
