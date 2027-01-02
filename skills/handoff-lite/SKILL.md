---
name: handoff-lite
description: Save progress for the next session on request anytime (including "세션 정리해줘" or "Wrap up this session") or once when the main Orche-lite coordinator finishes an entire orchestration. Keeps ongoing work as a snapshot and closes finished work directly without an extra prompt.
user-invocable: true
argument-hint: "[close | pause]"
---

# Handoff-lite

## Triggers

- **Manual:** honor requests anytime (`/handoff-lite`, `$handoff-lite`, “세션 정리해줘”, “핸드오프 해”, “Wrap up this session”, “마감”, `close`, `pause`). Works on its own; no Orche-lite setup required. If context is running low, ask first; if they agree, do the handoff right away.
- **Automatic:** only the main Orche-lite coordinator, once when the entire requested orchestration succeeds after all required checks and reviews. Never on a worker, step, batch, review, retry, ongoing work, failure, pending approval, question, solo task, setup, help or `--off`.
- **Snapshot vs close:** decide directly from task state without asking “마감할까요?”. If work is still ongoing, paused, or blocked, take a record-only snapshot (`BOARD.md` only). If the requested work is finished (automatic handoff on full success, or manual handoff/close on completed work), follow [close.md](close.md) directly.

## Workbench

Use `workflow/` on `main` or outside Git. On other branches and their worktrees use `workflow/branches/<slug>/`, replacing `/` in the branch name with `-`. For detached HEAD or an uncertain branch or merge target, stop and ask.

Create only the missing workbench directory and `BOARD.md`. A new branch board must include `Merge target: <branch>`; ask if unknown, never assume `main`. Keep branch records out of root workflow files except during an approved close.

## Record-only snapshot (ongoing or paused work)

1. Read the active board and relevant results. Automatic handoff requires the verified original orchestration `run_id`, never a worker or retry ID. If unavailable, report the failure and stop. Before writing, skip a duplicate automatic snapshot only if the exact standalone line `Completed: <run_id>` already exists for that ID.
2. Record the request, status, completed work, checks, active runs, blockers, remaining work and next action. Preserve unrelated work, the merge target and open items.
3. For automatic handoff, replace the matching bare `Active: <run_id>` line with `Completed: <run_id>` in the same update, or append the completion line if the active line is absent. Use the actual ID without bullets or formatting. Manual requests always refresh current state, preserving markers and never marking unfinished `Active:` runs complete.
4. Reread `BOARD.md`, count lines directly (≤20) and verify the saved state and any required completion line. Report any failure honestly and stop. Do not delete plans, reset notes, archive or stop workers, change Git state or merge.

## Close, cleanup & Git

If work is still running, take a snapshot instead and stop.

- **Pause:** keep `PLAN.md` and `NOTES.md`. Record paused status, remaining steps, pending decisions and next action on the board.
- **Close (finished work):** read [close.md](close.md) in this skill folder and follow it directly (keep any verified `Completed: <run_id>` line on `BOARD.md`, skipping duplicate automatic runs if it already exists). Never delete a branch workbench before its merge is approved and its records are moved and verified.
- **Worker cleanup:** skip if Orche-lite is absent or the run ID is unknown. Archive only idle, unarchived workers of the verified run in this workspace. Use `orche cleanup RUN_ID` or, with the installed helper, `python3 "<path to orche_helper.py>" cleanup RUN_ID` (`python` on Windows). Never run `orche cleanup` without a verified `RUN_ID`: omitting it scans all runs.
- Reread the board and verify ≤20 lines directly. Report failures and stop.
- **Git:** never run `git commit`, `git push`, `git merge` or fast-forward without separate explicit approval for each action. Cleanup, close and pause requests are not Git approval.
