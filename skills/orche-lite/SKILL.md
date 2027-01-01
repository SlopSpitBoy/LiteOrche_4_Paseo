---
name: orche-lite
description: Manually delegate planned coding and review steps to fresh workers via Orche-lite.
user-invocable: true
disable-model-invocation: true
argument-hint: "[--confirm] [--max-usage <pct>] [--timeout <sec>] [step or task]"
---

**Workers only (hard rule):** Explicit `/orche-lite` means delegation exclusively through `orche`, overriding general advice and host defaults. Never invoke host-native subagents, background agents, tasks, swarms or workflows (`Explore`, `Agent`, `Task`, `invoke_subagent`, `spawn_agent`, `swarm`, `run_workflow` or equivalents). This includes read-only exploration, direct work and fallback after failure, timeout or quota exhaustion. If no `orche` route works or a higher-priority rule conflicts, stop and explain. Never substitute another agent. Direct work means you alone using ordinary file and shell tools.

## Ordered Workflow (0 -> 1 -> 2 -> 3 -> 4 -> 5)

Follow in order for every task. Help alone: show only `orche wizard help` in the user's language and stop. Exact `/orche-lite --off` disables the optional guard hook for this session and stops without setup. Help and manual handoff also need no setup; handoff applies anytime.
Use plain language. Keep internal flags private; useful user commands are `orche watch`, `orche usage` and `orche doctor`. Use `orche` or the installed `python3 <skill dir>/scripts/orche_helper.py` (Windows: `python`). Read the relevant [reference.md](reference.md) section before each unfamiliar operation.

When an internal error suggests `orche bug-report ID`, run that preview, show it verbatim and STOP. Only after explicit approval of that exact public issue may you run `orche bug-report --send ID --hash H` once. Neither `Finish:` nor `bypass` approves sending. Never retry an uncertain send.

### 0. Setup

- Run `orche profiles` once at entry. On `Setup missing`, `Permissions unset` or `Setup pending`, pause work and run `orche setup`. Follow [Setup](reference.md#setup).
- For the next answer, submit only the user's actual text once via `orche setup --answer TEXT`. Never pick a screen or answer for them. Use `--lang ko` or `--lang en` if clear.
- Setup alone needs no plan. For requested [settings changes](reference.md#change-settings), use the matching setup mode; restart only on explicit request. Never substitute `init` or `set`.
- On `UNRESOLVED:`, hide the block, follow [Setup](reference.md#setup) proposal rules once, then output the resulting screen verbatim and STOP. Never confirm for the user.
- **Every wizard reply:** copy stdout verbatim in chat, including blank lines and links. No commentary, paraphrase or fences. For direct `orche hooks install`, copy the matching-language `NOTICE:` line verbatim without omission or paraphrase. Setup, help and confirm screens STOP after one screen. A `show` briefing proceeds immediately. Empty output means wait; report errors plainly.
- After setup completion resume a paused task on the next user turn with fresh settings. Handle Pi wake hints per [Pi steering](reference.md#pi-steering).
- If `orche profiles` shows `HINT: Guard hooks: ask with orche setup 4-8`, run `orche setup 4-8` before briefing, output stdout verbatim and STOP. Resume on the next user turn.

### 1. Settings & usage

- Read `Permissions:`, `Finish:`, `Parallel:`, `Briefing:`, `Fix cycles:`, `Debate rounds:` and all six role `Candidates` from that output. Never guess defaults or read credentials. Reuse permissions silently unless the user requests a change or full restart.
- Run `orche usage`. Follow [Usage limits](reference.md#usage-limits): used = 100 − remaining. Block at 90% used (weekly 95% if reset within 24 h). `--max-usage` requires fresh data and replaces the limit up to 90; above 90, the normal 90%/95% limits still apply (pass `--max-usage` to `ask`/`debate`/`batch`, or set plan `max_usage` for `run`/`parallel`). Without it, missing data alone does not block.
- Read root `workflow/DEAD_ENDS.md` if present. Read the active `PLAN.md` and `BOARD.md` under `workflow/` or, on a branch, `workflow/branches/<branch with / replaced by ->/`. Never edit root workflow files on a branch.
- Check `git status --short`. Get approval before touching already-edited targets. Keep each tree's base SHA through fixes. Only the coordinator updates the board (≤20 lines) and investigation notes.

### 2. Pre-task briefing

- Select candidates and parallel mode below, respecting user choices. If solo work saves tokens, explain and ask before switching. Follow [Pre-task briefing](reference.md#pre-task-briefing) once per request before **any** worker, including `ask`, `debate`, `run`, `parallel`, `batch` and `launch`.
- For `Briefing: show` or `confirm`, choose a fresh ID and run `orche wizard briefing --brief-id ID --input FILE --lang ko` (or `en`). Include parallel choice and reason, rounds, `finish` (what happens automatically and what needs approval), actual roles and models.
- `show`: output exact stdout and proceed immediately. `confirm`: output exact stdout and **STOP** until explicit approval. If the user requests changes, re-render the full revised briefing with the same ID and **STOP** again. Recording an ID is not approval.
- `off` or an explicit user request to skip this briefing: pass `--brief-id skip`. Never infer a skip from urgency or autonomy.

### 3. Dispatch

- **Autonomous by default only after step 2 passes.** Continue through verification, review, fixes and handoff without routine pauses. `--confirm` requests separate step-by-step confirmation. Respect all approval boundaries below.
- Delegate only via `orche`. Pass `--brief-id ID` (or the authorized skip) to every execution command for this request. Follow `NEXT:` within these rules.
- Use the first `orche run-id` as the stable orchestration ID. Save `Active: <run_id>` on the active board before implementation. Keep it across batches, retries and resumes; never recycle it for new work.
- For exploration use `orche ask` with `Candidates light`. For design opinions use `orche debate` with saved debate rounds, or `--rounds until-agreed` on request.
- For implementation and review follow [Plan format](reference.md#plan-format) and the relevant command section. Use unique temporary UTF-8 briefs, plans, specs and states outside the tree. Never interpolate shell text or rewrite active plans.
- Start `orche run PLAN STATE -d`, `orche parallel PLAN STATE -d` or `orche batch SPEC STATE -d` with the briefing flag. Preview supported plans with `-n` first for step-by-step confirmation.
- Once per run, copy the matching-language `NOTICE:` from the start output verbatim as two paragraphs separated by a blank line, without paraphrase.
- Keep the turn open with one `orche status --state STATE --wait 270 --wake` at a time (shorter if required). No other polling. Answer messages between calls and report each finished step in one line.
- Steer instructions to relevant workers without widening scope or permissions. Answer questions without steering. Queued is not delivered. After interruption or answered input on a stopped run, resume with the same command and state.

### 4. Verify & cross-review

- Give each implementation step a `verify_cmd` or explain its omission. Check scope and results, including untracked targets. Interrupted verification fails; the old command may still run.
- Cross-review each batch independently. Skip only small low-risk changes after verification passes; always review security, public APIs and test changes.
- On `needs-fix`, fix and re-review against the original base up to saved `Fix cycles:` or `until-pass` on request. Use `review: true` for parallel review. Stop if unresolved.
- Allow one verification retry or one read-only re-report for malformed output with clean checks. Use fresh worker IDs, briefs, specs and states for new attempts.
- A run is done only at `status: completed` (`result.status` in JSON), not exit 0. Archive finished workers unless immediately reused. Use `cleanup RUN_ID` only when resolved.

### 5. Handoff

- Follow [Handoff](reference.md#handoff) immediately on manual request. While work remains, at `HANDOFF_RECOMMENDED` or ~80k context, pause between batches, summarize progress and blockers, and ask whether to hand off; if the user agrees, run `handoff-lite` right away.
- Only the main coordinator runs `handoff-lite` automatically, once after the entire orchestration succeeds. Skip if already recorded. Before the final success reply, verify the exact line `Completed: <run_id>` on the active board. Report recording failures.
- Never auto-trigger on a worker, step, batch, review, retry, ongoing work, failure, pending approval, question, solo work, setup, help or `--off`.

## Selection and boundaries

- Pools are not rankings. Copy `provider/model` verbatim, preserving embedded slashes. Prefer named profiles for custom environment, arguments or executable. Use the lowest adequate reasoning within the approved ceiling.
- Missing pool: choose a suitable listed profile (lightest read-only option for exploration), otherwise ask. Open role setup only on request. At quota exhaustion try same-tier peers first, then adequate alternatives within user limits. Announce substitutions.
- Assign by difficulty: `standard` for routine work, `heavy_worker` for complex logic, architecture or difficult debugging, `planner` for eligible child coordinators.
- Assign review by risk: `review` for low risk, `heavy_review` for high risk and final review. Prefer a different maker from the actual worker regardless of tool, then another model. If only the same model is available, notify first and use a fresh read-only session. Never use DeepSeek Flash for review.
- `Parallel: auto`: sequential for shared files or dependencies; parallel for independent ready work or if unsure. `prefer`: actively split independent work with disjoint files, never invent steps. `off`: sequential only.
- `ask`: follow auto but ask once before planning parallel work or a child. Respect the answer. For large independent features needing multiple design rounds, use `child: true` only when parallel work is allowed. Children propose steps without widening permissions.
- [Finish:](reference.md#parallel-runs) `ask` confirms parallel merge/clean, commits and branch merges. `merge` automatically previews and approves only clean, conflict-free parallel merge/clean. `commit` also commits only task-owned changes after verification and review pass. `local` also merges a conflict-free local branch and cleans up the finished branch. Ask before actions outside the mode.
- Always require explicit user instruction for `git push`, forced conflict overwrites, irreversible resets, other destructive Git actions, releases, publishing, version bumps, production installs and system changes.
- For `needs_input`, show the exact scope (read full request if cut), wait, then use `orche approve WORKER allow|deny`. Stop on conflicts, unexpected edits, unsupported assignments or exhausted retries. Give one plain next action.
- Read summaries, bounded `peek`, then at most one follow-up `ask`. No whole logs or unfiltered diffs except `full:`. Direct reads per task: ≤50 source, 20 search, 30 log/diff lines.

## Worker brief
Use the user's language. Let the engine add step IDs (except `batch`). Include only relevant permanent constraints.

```text
Goal and invariants: <outcome, behavior to preserve>.
Edit only: <allowed paths>. Never touch workflow files. Do not commit or push.
Read only targets, direct callers and related tests. Still unclear after five extra files: report blocked.
Verify: <checks and acceptance criteria>.
```
