# Close procedure

Read this when closing finished work (automatic handoff on full success, or manual handoff/close on completed work). It works without Orche-lite. If work is still running, take a snapshot and stop. A close request is not Git approval: ask separately before each commit, merge, fast-forward or push.

## History record

Name it `YYYY-MM-DD-<slug>.md`, where `<slug>` is the branch name with `/` replaced by `-`, or a short topic on `main` or outside Git. If the name exists, add `-2`, then `-3`; never overwrite. Write in the user's language:

```markdown
# YYYY-MM-DD <topic> | <keywords> | <author or agent>
- Outcome: <completed or stopped, and why>
- Decisions: <1-3 lines worth keeping from NOTES.md and REVIEW.md, with reasons>
- Checks: <what ran and the result>
- Commits: <hashes or none>
```

## On `main` or outside Git

Skip missing files; create a shared file only when there is something to record.

1. Read `BOARD.md`, `PLAN.md`, `REVIEW.md` and `NOTES.md` in `workflow/`.
2. Write `workflow/history/YYYY-MM-DD-<slug>.md`, then reread it to verify.
3. Update `workflow/BACKLOG.md`: remove completed items, keep unresolved ones and add follow-ups. If work stopped early, move the remaining plan steps here first. Add permanent project-wide constraints to `workflow/DEAD_ENDS.md`.
4. Only after verifying steps 2-3, delete the closed task's `PLAN.md` and `REVIEW.md` and clear its investigation from `NOTES.md`. Preserve unrelated work.
5. Update `BOARD.md` with the history link, open items and next action. Keep any `Completed: <run_id>` line. Count lines directly (≤20).
6. Clean up workers only as described in [SKILL.md](SKILL.md), with a verified `RUN_ID`: `orche cleanup RUN_ID`.

## On a branch or worktree

The workbench is `workflow/branches/<slug>/`. Find `Merge target: <branch>` or an equivalent line in its `BOARD.md`. If missing, stop and ask; never assume `main`.

### Merge not approved

Follow the steps above inside the branch workbench only, using its own `history/`, `BACKLOG.md` and `DEAD_ENDS.md` in place of the shared ones. Do not edit root workflow files. **Never delete the branch folder.** Report that the merge is pending.

### Merge approved

Follow this order. Get explicit approval for each Git action, and stop on any failure.

1. Check the target branch's worktree for uncommitted changes. If only `workflow/BACKLOG.md` changed, ask how to handle it before continuing. Never commit other modified files there. Uncommitted work on the current branch also needs a decision before merging.
2. Merge the target into the current branch (`git merge <target>`), resolve conflicts and rerun relevant checks.
3. Move every record worth keeping to the shared `workflow/` and never overwrite existing content:
   - **History (always required):** move any branch `history/` files to `workflow/history/` using the collision rule above. If none covers this close, write a new record there from the board, plan, notes and review. If one does, update it with the final checks and commits.
   - **Backlog:** merge the branch `BACKLOG.md`, unfinished plan steps and open or pending items from the board, notes and review into `workflow/BACKLOG.md`. Remove completed items.
   - **Constraints:** merge the branch `DEAD_ENDS.md` and permanent constraints from the notes into `workflow/DEAD_ENDS.md`.
   - Reread each destination to verify it exists and holds the content. Without a verified history record for this close, do not continue.
   - If Git ignores `workflow/` and the target has a separate worktree, write directly to that worktree's shared `workflow/` and verify there. If it is inaccessible or verification fails, keep the originals.
4. Finish worker cleanup while the run ID is still on the board. Then delete `workflow/branches/<slug>/`, only after step 3 is verified.
5. If `workflow/` is tracked, make one approved closing commit. Never force-add ignored workflow files.
6. If approved, fast-forward the target: run `git merge --ff-only <branch>` in its worktree, or `git fetch . HEAD:<target>` if it is not checked out anywhere. Never force it.

Count lines directly in any `BOARD.md` you changed (≤20). Report the history path, open items and any Git action still awaiting approval.
