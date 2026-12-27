---
name: handoff-orche
description: Wrap up or refresh an orchestration session by logging a concise history note, cleaning up PLAN.md/NOTES.md, and resetting BOARD.md (<= 20 lines) for a minimal-token restart. Manual invocation only.
user-invocable: true
disable-model-invocation: true
argument-hint: "[close | pause]"
---

# Handoff-Orche — Minimal-Token Session Wrap-Up

Clean up workbench files after an `orche` run (or before rotating a coordinator session) so the next session restarts with minimal tokens.

## Workflow Layout

- **Workbench (`workflow/` on `main`, or `workflow/branches/<slug>/` on a feature branch/worktree):**
  - `BOARD.md` (<= 20 lines live baton)
  - `PLAN.md` (active step specs)
  - `NOTES.md` (temporary blockers / review notes)
- **Permanent (`workflow/`):**
  - `history/YYYY-MM-DD-<slug>.md` (1 concise log per completed task; append `-2` on same-day collision)
  - Optional: `BACKLOG.md` (deferred follow-ups), `DEAD_ENDS.md` (permanent no-retry constraints)

## Wrap-Up on `main` (or Non-Git Repos)

0. **Archive lingering `[Orche]` workers for this workspace:** Use the standalone LiteOrche helper (`python3 ~/.agents/skills/orche/scripts/orche_helper.py cleanup <RUN_ID>` for this run, or `inspect <ID>` / `archive <RUN_ID> <ID>` for specific workers). Archive ONLY idle, non-archived workers belonging to this workspace or run — never touch running workers or other projects.
1. Read `workflow/BOARD.md` and any active `workflow/PLAN.md` / `workflow/NOTES.md`.
2. Write `workflow/history/YYYY-MM-DD-<slug>.md`:
   - `# YYYY-MM-DD <topic> (<keywords>, <agent>)`
   - `Completed:` (or `Paused: <reason>`)
   - `Key notes:` (1–2 bullets worth remembering from `NOTES.md` or reviews)
   - `Verification:` (commands run and result)
   - `Commits:` (commit hashes or `none`)
3. **If closing:** delete `workflow/PLAN.md` (if pausing mid-plan, keep `PLAN.md` or move remaining steps to `workflow/BACKLOG.md`).
4. Reset `workflow/NOTES.md` to `- none`. Move any permanent constraints to `workflow/DEAD_ENDS.md` if used.
5. Update `workflow/BACKLOG.md` (if present): remove finished items, add deferred follow-ups.
6. Rewrite `workflow/BOARD.md` (strictly <= 20 lines):
   - Idle: `- Status: idle`, `- Last completed: <1-line + history path>`, `- Waiting on User: <items or none>`.
   - Paused: `- Status: paused`, remaining checklist, `- Next Baton: <tier/profile>`, `- Waiting on User: <items>`.
7. Verify `wc -l workflow/BOARD.md` <= 20. Never run `git commit` or `git push` unless explicitly requested.

## On a Feature Branch / Worktree (`WF=workflow/branches/<slug>`)

- **Pause / Refresh:** Archive idle workers belonging to this worktree's `cwd` via the LiteOrche helper (never touch running or other-project workers). Keep `$WF/` (`BOARD.md` <= 20 lines with `Merge target: <branch>`, `PLAN.md`, `NOTES.md`). Do not touch root `workflow/` files.
- **Close & Merge (only with explicit approval):** Archive idle workers belonging to this worktree's `cwd`. Read `Merge target: <branch>` from `$WF/BOARD.md` (if missing, ask — never assume `main`), merge target into the branch, write `workflow/history/YYYY-MM-DD-<slug>.md`, update `BACKLOG.md`/`DEAD_ENDS.md`, remove `$WF/`, and fast-forward the target branch.
