---
name: orche-lite
description: Manually delegate planned coding and review steps to fresh workers via Orche-lite.
user-invocable: true
disable-model-invocation: true
argument-hint: "[--confirm] [--max-usage <pct>] [--timeout <sec>] [step or task]"
---

Explicit `/orche-lite` only; for tiny edits, ask whether to work directly. Delegate verifiable steps; investigate only if no brief can be written yet.

Read from [reference.md](reference.md) BEFORE: first use, `doctor`, unset permissions or plan format (Setup); `run-batch`; `run-parallel`/`merge`/`clean` (Parallel runs); `ask`/`debate`; 50% quota (Usage limits); permission requests; `steer`; reuse; `agy`/`gemini`/generic; scripting; exit codes.

## Start

- Even on branches, read root `workflow/DEAD_ENDS.md` if present; include only task-relevant constraints in the brief. `workflow/`: NOTES = current investigation, no to-dos; BACKLOG = follow-ups; DEAD_ENDS = permanent constraints; on a branch, never edit root files.
- CLI: `orche` after pip install (`liteorche` also works), or `python3 <skill dir>/scripts/orche_helper.py` (Windows `python`). Examples: `orche init -n`, `orche status`, `orche watch -1`.
- For setup-only requests, follow [Setup](reference.md#setup) and stop before planning or launching workers. No plan is required.
- Read `workflow/PLAN.md`, `BOARD.md` (≤20 lines); on a branch: `workflow/branches/<branch, / as ->/`. Only you update the board and `NOTES.md`.
- `git status --short`: get approval to touch already-edited targets; never auto-commit them. Keep each tree's base SHA through review/fixes.
- Run `run-id`, `profiles` once; never read raw credentials. Lowest adequate tier/thinking within the approved ceiling; review with another model family.

- Prefer built-in execution. Use [Scripting](reference.md#scripting) only for multiple lookups or condensing long results.

## Execution & Boundaries

- **One-time permissions:** Worker permissions (`ask` / `auto` / `bypass`) are chosen once during initial setup (`orche init`) and reused silently. Once set, never re-ask about permissions unless the user asks to change them.
- **Autonomous by default:** When the user invokes `/orche-lite` for a task, run the full sequence end-to-end (investigate if needed → implement → `verify_cmd` → cross-review → fix & re-review up to `fix_cycles` → archive finished workers) without stopping between steps. Pause for step-by-step confirmation only when the user passes `--confirm`.
- **Ask only for irreversible actions:** commits, pushes, `merge --approve`, destructive Git, worktree deletion (`clean --approve`), releases, publishing, production installs, version bumps, system changes.
- Check `usage` before launching (used = 100 − `remaining`). When quota data is available (built-in Codex/Claude reading or `usage_probes`), block at 90% used (5-hour or weekly; weekly 95% if reset is within 24 h) or at `--max-usage`, which overrides both and requires fresh data; when a provider has no quota data, proceed normally.
- Stop only on real blockers: unsupported assignments, unresolved provider permission prompts (`needs_input`), conflicts, failed checks, unexpected file edits, or exhausted retries. No silent provider substitution. At a stop give the reason and one next command with real IDs/paths.
- If a provider emits a `needs_input` permission request: show the exact scope and wait (if marked `CUT`, read the full file first). Use `orche approve WORKER allow|deny` after the user decides.

## Run

Give each implementation step a `verify_cmd` or explain why it is omitted.

1. Write UTF-8 briefs literally (no shell interpolation). Briefs, plans, specs, state: unique temp paths outside the tree; IDs unique per run. Never rewrite an active plan or spec.
   Plan keys (sequential `run` only): `--max-usage` → `max_usage`; wishes like "until review passes" → `fix_cycles` (at most 5).
2. Start directly with `orche run PLAN STATE -d` (use `-n` preview first only with `--confirm`). The long flags also work.
3. Tell the user once (their language): "Work runs in the background. Press Stop (safe) and send to reply or redirect at once; else a message may wait 270 seconds."
4. Keep the turn open, one `status --state STATE --wait 270 --wake` at a time (lower `--wait` if shell limit is shorter), no other polling, log reading or `watch`. Answer new messages between calls; report each finished step in one line.

Steer redirected work at once, no restart. It never widens approved files or permissions (needs a new approved step). `delivery: queued` is not delivery.

## Exit

- Done only if `status` is `"completed"` (`--json`: `result.status`); checkpoints can exit 0.
- `needs_input`: show the request and ask. Follow `NEXT:` within these rules.
- After timeout, interruption or answered input on a finished run, rerun the same command and state. A step interrupted in `verify_cmd` is failed, not reverified (old command may still run).

## Brief

Fill placeholders; replies in the user's language. No STEP_ID/`ID:` lines: `run`/`run-parallel` add them.
```text
Goal and invariants: <outcome, behavior to preserve>.
Edit only: <allow paths>. Never touch workflow files. Do not commit or push.
Read only targets, direct callers, related tests. Still unclear after five extra files: report blocked.
Verify: <checks and acceptance criteria>.
```

## Review

- Review each implementation batch once, including untracked targets. One verification retry, or one read-only re-report if output is malformed but checks are clean; new attempts need fresh IDs, briefs, specs, states.
- Skip review only for small, low-risk changes after `verify_cmd` passes; always review public API, security or test changes.
- On `needs-fix`: fix and re-review against the original base, up to `fix_cycles` times (`run` does this). Stop if unresolved.
- Read summaries, then bounded `peek`, then at most one `ask`. No whole logs or unfiltered diffs (except `full:`). Direct reads per task: ≤50 source, 20 search, 30 log/diff lines.
- Complete only after verification, scope checks and any required review pass; record blockers. Archive finished workers unless reused at once; `cleanup RUN_ID` only when resolved.
- At `HANDOFF_RECOMMENDED` or ~80k context, stop between batches, report progress, blockers, routing (≤10 lines), ask the user to run `/handoff-lite`; never self-invoke.
