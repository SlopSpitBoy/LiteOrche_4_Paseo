---
name: orche
description: Manually delegate planned coding and review steps to fresh-context workers using the standalone LiteOrche CLI.
user-invocable: true
disable-model-invocation: true
argument-hint: "[--auto] [--max-usage <pct>] [--timeout <sec>] [step or task]"
---

# Orche

Use only on explicit `/orche` invocation. For tiny edits, ask whether to work directly instead.
Use independently verifiable steps. Delegate clear work directly; investigate only when a brief cannot yet be written.

## Start at the project root

- Set `H` to the absolute path of `scripts/orche_helper.py` inside the installed skill. Run `python3 "$H"` plus the commands below (Windows: `python`, version 3.9+). Substitute literal paths and IDs in nonpersistent shells.
- Optional: from a repository checkout, `pip install .` (or `pip install -e .`) exposes the same commands as `liteorche ...`; the `orche_helper.py` path remains supported without installing.
- See the repository [README.md](https://github.com/SlopSpitBoy/LiteOrche_4_Paseo#helper-commands) for command options, JSON examples, configuration and recovery.
- First use: preview `init --dry-run`, then with consent run `init` to create missing global profiles. `doctor` checks local signals without model calls. Only run `doctor --smoke --profile NAME` with explicit approval to spend tokens.
- `init --workflow` optionally creates missing starter files. Full [templates](https://github.com/SlopSpitBoy/LiteOrche_4_Paseo/tree/main/templates) live at the repository or kit root, not inside the installed skill.
- Prefer `--json` on `ask`, `debate`, `run`, `run-parallel`, `merge`, `clean`, `inspect`, `wait`, `approve`, `reply` and `cancel` when parsing output: stdout is one JSON object (`schema_version`, `ok`, `command`, `exit_code`, `result`, `error`) and progress goes to stderr. Exit codes are unchanged (`0`, `1`, `2`, `3` unexpected changed path, `4` required change missing, `5` unexpected commit, `124` timeout).
- Read `PLAN.md` and `BOARD.md` (≤20 lines) under `workflow/` on main or outside Git, otherwise `workflow/branches/<branch-with-slashes-replaced-by-dashes>/`. Only the coordinator updates the board and `NOTES.md`.
- Check `git status --short`. Require approval before touching pre-edited targets; never auto-commit them. Record the base SHA per tree and retain it through review and fixes.
- Save `run-id` once. Read `profiles` once, never raw credentials. Choose the lowest adequate tier and thinking level; never exceed the approved ceiling. Use a different model family for review.
- Supported providers: `claude`, `codex`, `pi`, `gemini`, and `agy`. `agy` limits: no live approval and no verified per-action retry approval (denials fail; `--dangerously-skip-permissions` needs explicit `allow_dangerous` opt-in); read-only (`ask`, `debate`, `review`, `doctor --smoke`) uses `--mode plan`, which is best effort (user allow rules can still apply); implementation defaults to `--mode auto` (runs commands without asking).

## Approval and stops

- Interactive: show step, profile, thinking and one-line scope; wait for approval before each launch and review fix.
- `--auto`: first obtain approval for the full table including timeouts, retry/fix caps and usage routing. Execute sequentially unless parallelism was approved.
- Always require separate permission for commits, pushes, merges, destructive Git operations, worktree cleanup, releases, publishing, production installs, version bumps or system changes.
- Before each step, check `usage` (includes configured global probes). Reduce thinking or use an approved same-tier peer under pressure. With `--max-usage`, block quota providers at the ceiling or without fresh data; otherwise flag missing data.
- Stop on unsupported assignments, missing approval, unresolved permissions, checkpoints, conflicts, failed checks or exhausted retries. Never substitute providers silently.
- For live or retry permission requests, show exact scope and wait for the user. Match both attempt and request IDs. Codex sandbox approval covers one retry, not one command.
- **At a stop, report the reason and exactly one next command** with actual IDs and paths. Prefer `inspect ID` for pending permissions. Never imply approval.

## Dispatch

- Write UTF-8 briefs literally, never via shell interpolation. Use unique temporary paths for briefs, specs and state outside the tree. Keep IDs unique throughout a run.
- `run-batch --run-id RUN_ID --spec SPEC --state STATE --timeout 540` handles dispatch through file and reply checks. Use one step or 2–3 independent ones. Shared trees get combined checks only. Avoid redundant polls.
- `run --plan PLAN --state STATE --dry-run` previews sequential verification, review and checkpoints. Remove `--dry-run` only after approval.
- For independent Git worktrees preview `run-parallel --plan PLAN --state STATE --dry-run`. Each step **requires `allow`**: exact editable paths; **`[]` = no edits allowed**. Steps may set `verify_cmd` (string or argv, same rules as `run`); the engine runs it in the worktree after worker success, rechecks files, and fails only that step on failure or timeout (it is excluded from `merge`). Preview `merge` and `clean` separately before requesting approval.
- After timeout (124) or resolved input, resume the identical command and state. Never rewrite an active spec. Stop on any nonzero file-check result.
- Reuse only eligible idle sessions with matching settings and related files for 2–3 steps. Rotate Claude workers after 3000 idle seconds.
- For a read-only second opinion, `debate --run-id RUN_ID --participants P1,P2[,P3] --question TEXT` runs two parallel anonymous rounds (labels A/B/C; quorum 2 per round; one shared timeout; timeout or interruption cancels all workers; read-only-unsupported providers are rejected before launch). Use `--json` for `rounds` answers and the separate `labels` map; there is no automatic judge, vote or summary.

## Brief templates

Implementation (fill all placeholders; replies in the user's language):
```text
[STEP_ID: <unique ID>]
Goal and invariants: <outcome and behavior to preserve>.
Edit only: <allow paths>. Never touch workflow files. Do not commit or push.
Read targets, direct callers and related tests only. If still unclear after five extra files, report blocked.
Verify: <checks and acceptance criteria>. Reply in at most eight lines:
ID: <unique ID>
Status: done | blocked
Changed: <files>
Verification: pass | fail | skipped
Checks: <one line>
Notes: <blocker or none>
```

Review (`kind: review`):
```text
[STEP_ID: <unique ID>]
Read only. Never edit, create or delete files. Check <goal and invariants>.
Inspect git diff <base SHA> -- <targets> and listed new files only. Report in at most eight lines:
ID: <unique ID>
Status: pass | needs-fix
Findings: <up to five critical bugs or regressions, one per line, or none>
```

## Review and handoff

- Review each implementation batch once, including untracked targets. Allow one verification retry or one read-only re-report for malformed output with clean checks. Use fresh IDs, briefs, specs and states for new attempts.
- On `needs-fix`, allow one fix and one re-review against the original base. Reuse the reviewer if eligible; otherwise pass prior findings. Stop if unresolved.
- Read summaries first, then bounded `peek`, then at most one read-only `ask`. Never load whole logs or unfiltered diffs. Keep direct reads to 50 source, 20 search and 30 log/diff lines per task.
- Mark complete only after verification, scope checks and review pass. Record blockers. Archive finished workers unless immediately reused; `cleanup RUN_ID` only after resolution.
- At `HANDOFF_RECOMMENDED` (three implementation batches) or about 80k context, hand off at a batch boundary. Report progress, blockers and routing in ≤10 lines. Prompt the user to run `/handoff-orche`; never self-invoke it.
