---
name: orche
description: Dispatch PLAN.md steps to fresh-context worker agents via the standalone LiteOrche engine with conservative model tiering, usage ledger/probes, strict reply/file checks, two-track approvals, and lightweight handoffs. Manual invocation only.
user-invocable: true
disable-model-invocation: true
argument-hint: "[--auto] [--max-usage <pct>] [--timeout <sec>] [step or task]"
---

# Orche — Lightweight LiteOrche CLI Orchestration

Coordinator skill that delegates `PLAN.md` execution and review steps to fresh-context worker agents via the standalone `orche_helper.py` engine (Claude, Codex, pi, and Gemini CLI adapters) — zero parent conversation bleed, zero MCP overhead, minimal coordinator token usage.

- **Skip overhead on tiny tasks:** For a tiny edit (e.g., 1–2 files, a few lines), proactively ask the user whether the coordinator should make the edit directly instead of launching `/orche` workers.
- **Setup once at start:**
  - Workbench `$WF`: `workflow` on `main` (or non-git), or `workflow/branches/<slug>` on a feature branch/worktree (`<slug>` = branch with `/` → `-`). Required: `$WF/PLAN.md` and `$WF/BOARD.md` (<= 20 lines); optional `$WF/NOTES.md`.
  - `$H` is the absolute path to `~/.agents/skills/orche/scripts/orche_helper.py` (or installed `skills/orche/scripts/orche_helper.py`). Use Python 3.9+: `python3 "$H"` on macOS/Linux, `python "$H"` on Windows.
  - Save `python3 "$H" run-id` output once as `RUN_ID`. Find `<tempdir>` with `python3 -c "import tempfile; print(tempfile.gettempdir())"` (Windows: `python`).
  - **No shell persistence:** Coordinator shells (e.g. Claude Code) may not keep variables between commands. Substitute literal values (`RUN_ID`, `ID`, `BASE_SHA`, `STEP_ID`) into every command instead of relying on env vars.
  - **Dirty-tree check:** Run `git status --short` at start. If a planned target file already has uncommitted edits, warn the user and require explicit approval before touching it (never auto-commit pre-dirty files). Pre-existing dirt is handled by per-step `snapshot` (below).
  - Run all helper commands from the repo root.
- **Step sizing:** Prioritize **independently verifiable work units** first; treat ~3–4 minutes per step as a soft guideline (keep sequential execution in a single working tree unless using `run-parallel`).

## Helper Command Surface

All coordination goes through `orche_helper.py` only:
- `profiles` — merged profile table (user-global `~/.liteorche/profiles.json` + safe project-local `.liteorche.json`).
- `usage [--since-hours N]` — usage ledger summary plus user-global `usage_probes` results.
- `run-id` — generate a run ID.
- `run-batch` — dispatch, wait, validate, file-check and archive a resumable batch.
- `run` — sequential `plan.json` with dry-run table, verification, review/fix, checkpoints and resume.
- `run-parallel` — isolated Git worktrees for independent steps, parallel execution, file checks and conflict prediction.
- `merge` / `clean` — approval-gated worktree integration and cleanup (`--state`, `--approve`, `--commit` / `--force`, `--step`).
- `approve` — explicit decision for a live permission request or retry-with-approval request.
- `inspect` — worker status (`status`, context tokens, `idle_sec`) and pending permission summary.
- `reply` — read a worker reply, optionally validated with `--expect <STEP_ID> --kind impl|review`.
- `ask` — one read-only investigator worker, archived immediately, 2 KB output cap.
- `peek` — bounded line-numbered file view (max 200 lines / 8 KB).
- `archive` / `cleanup` — release idle workers or clean up a run's workers.
- `cancel` / `lock` — cancel a worker; serialize heavy build commands.
- Low-level: `launch`, `send`, `wait`, `snapshot`, `check-files`.

## Modes & Approval Boundaries

- **Interactive (default):** Before launching each step (and before a review-fix pass), present `Step / Profile / Thinking / 1-line scope` and wait for the user's approval.
- **Auto / Overnight (`--auto`):** Present the full step table (step, profile, thinking level, timeout, retry/fix cap, usage-routing rule) ONCE upfront. After approval, run steps sequentially unless a hard stop triggers.
- **Never auto-approved (even in `--auto`):** `git push`, release builds, publishing/overwriting production apps, version bumps, destructive git (`reset`/`clean`/branch delete), or system-level configuration changes. Stop and ask the user.
- **Unsupported assignees:** If a step is assigned to a provider/tool the engine cannot launch, pause and ask the user to run it manually or approve a supported substitute.

## Conservative Model Tiering (Low-tier First)

Read profiles **once at session start** (trust actual profile settings from this output; never dump raw config files):
```bash
python3 "$H" profiles
```

Always choose the **lowest** tier and thinking level that cleanly solves the step (never over-assign):
1. **Simple lookup / logs / aggregation / trivial edits:** Lightest/fastest profile.
2. **High-volume / repetitive edits:** High-throughput, low-cost worker profile.
3. **Small~medium volume, moderate~hard logic:** Standard mid-tier worker (`medium` thinking; `high` only when clearly justified).
4. **Small~medium volume requiring high precision:** Precision coding profile (`low`–`medium` thinking by default).
5. **Everyday single-chunk code review:** Standard mid-tier or fast worker from a **different model vendor family** (e.g., Anthropic vs OpenAI vs Google vs DeepSeek) than the implementer.
6. **Deep whole-system review:** Top-tier lead/review profile (`high` thinking).
- **Fixed ceiling:** Never silently escalate a step to a higher-tier model than approved in `$WF/PLAN.md`.
- `pi` has no interactive permission approval. By default, `ask` and `review` use read-only mode (`--no-mcp --tools read,grep,find,ls` after profile arguments) to exclude MCP, file edits, and shell commands. Ask reviewers to read changed files directly.
- If no configured profile fits, inform the user and ask them to add one to `~/.liteorche/profiles.json` (or pass an inline `provider/model` spec). Profiles may reference any supported provider (`claude`, `codex`, `pi`, `gemini`).

## Usage-Aware Routing

Before launching each step, fetch compact usage:
```bash
python3 "$H" usage
```
The summary reads the local usage ledger and runs optional user-global `usage_probes`. Probes are argv lists only, loaded exclusively from `~/.liteorche/profiles.json`; project-local config can never define probes, executables, or permission relaxations.

- **Freshness & windows:** treat probe/ledger rows per provider/model; if data is stale or missing, note it and proceed as planned **unless the user explicitly set `--max-usage`**: then block that provider and report.
- **High usage:** step down thinking or reroute to a same-tier peer from another provider family when usage is high; block a provider when it crosses the user's `--max-usage` ceiling.
- Non-quota providers without usage rows are exempt.

## One Call per Batch

Use the terminal helper only. `run-batch` snapshots, dispatches, waits, validates replies, checks files and archives in a single call. Do not add per-worker `wait`, `reply` or log calls.

- **Batch size:** one step for sequential work, two or three only for independent parallel work. Separate dependent edits. Prefer isolated working trees: a shared directory gets one combined file check, not per-worker attribution.
- **Base commit:** record `git rev-parse HEAD` per working tree once before implementation (empty if non-git/no commits). Keep it unchanged through review, fix and re-review.
- **Briefs:** write each briefing literally as UTF-8 with a file-write tool or Python (`Path.write_text(..., encoding="utf-8")`). Never interpolate it in a shell.
- **Files:** keep briefs, spec and state in `<tempdir>`, named `orche-<RUN_ID>-<suffix>.txt` / `.json`. Use a new state path per batch.

```json
{
  "batch_index": 1,
  "steps": [{
    "step_id": "S1-1", "title": "[Orche] <step>",
    "provider": "<provider>/<model>", "kind": "impl",
    "brief_file": "<absolute brief path>", "allow": ["src/example.py"]
  }]
}
```

```text
python3 "$H" run-batch --run-id "<RUN_ID>" --spec "<spec.json>" --state "<state.json>" --timeout 540
```

- **Step IDs** must be unique throughout a run. Optional fields: `mode`, `thinking`, `cwd` (default: current directory), `reuse_id`, `no_commit` (default `true`), `require_change` and `keep` (default `true` for `impl`, `false` for `review`). `depends_on` is not supported.
- `allow` lists only edit targets, relative to `cwd`. Non-git directories skip file checks.
- **Reuse & rotation:** set `reuse_id` only for an idle worker from this run with identical settings, on related files, for at most 2–3 consecutive steps. Check `python3 "$H" inspect "$ID"` first; for Claude-family workers (1-hour prompt cache), launch fresh if `idle_sec >= 3000`.
- **Timeout:** default `540`s stays under Claude Code's 10m Bash ceiling (set that tool timeout to `600000` ms). On exit `124`, or after resolving `NEEDS_INPUT`, rerun the **identical command and state**; never rewrite its spec. Connection drops are retried at most twice.
- **Exit codes:** `0` all passed; `1` a step failed or needs input; `2` bad spec/state; `124` timeout. File-check results appear as `rc:` — `3` out of scope, `4` no allowed change, `5` unexpected commit. **Any non-zero `rc` stops the run: report it.**
- **Heavy builds:** when parallel workers compete for one build, tell each to wrap only that command: `python3 "$H" lock <key> -- <cmd> <args...>` (same key; serialized per machine and user).

## Autonomous Plan Run (`run`), Parallel Worktrees (`run-parallel`), Approvals, `ask`, and `peek`

For multi-step sequential work, describe the whole plan once in a `plan.json` and let the engine drive it without coordinator turns until completion, failure, or a checkpoint:

```json
{
  "cwd": "/absolute/working/tree",
  "steps": [{
    "step_id": "S1", "title": "[Orche] <step>", "provider": "<provider>/<model>",
    "brief": "<literal worker brief>", "allow": ["src/example.py"],
    "verify_cmd": "python3 -m unittest", "review": true,
    "review_provider": "<other-provider>/<model>", "checkpoint": false,
    "thinking": "medium", "mode": "", "no_commit": true, "timeout": 540
  }]
}
```

- Required: `cwd`, `steps[]` (`step_id`, `title`, `provider`, `brief`, `allow[]`). Optional: `verify_cmd` (string or argv list; runs with the step `timeout`), `require_change` (default `true` when `allow` is non-empty), `review` (bool), `review_provider` (required with `review`), `checkpoint` (bool), `thinking`, `mode`, `no_commit` (default `true`), `timeout` (default `540`).
- `python3 "$H" run --plan "<plan.json>" --state "<state.json>" --dry-run` prints a compact approval table (step, profile, verify command, review, checkpoint) without executing anything. After approval run the same command without `--dry-run` (optional `--run-id`, `--notify-agent <id>`).
- Each step runs sequentially: labels (`orche_run`, `orche_step`) for the current phase (`impl`/`review`/`fix`/`rereview`) are persisted to the state before launch; the engine checks changed files against `allow` (flagging test/spec paths and failing when no allowed file changed by default), runs `verify_cmd` itself, re-checks files after verify and after review, runs one read-only review when enabled, and on `needs-fix` keeps the reviewer alive, runs one fix worker (original brief + review findings) followed by `verify_cmd` re-verification, then runs one re-review reusing the first review session (falling back to a fresh session if unavailable; stop immediately on failure or persistent `needs-fix`). Worker states other than `idle`/`completed` fail immediately. On pass the worker is archived; `checkpoint: true` stops and reports.
- Resume with the identical plan/state: a pending step launches once, an interrupted `launching`/`RUNNING` step recovers its labeled worker; if no labeled worker is found the engine stops and reports instead of relaunching.
- On completion, failure, or checkpoint, `--notify-agent <worker_id>` sends one summary to that existing worker via the engine (failure is recorded in the state and the command still exits normally). Final output is capped at 3 KB with a full-log path.
- **Two-track approvals:** when a worker waits on a permission request, the helper reports `WAITING_INPUT <id> <live_permission|retry_with_approval> --attempt-id ... --request-id ... scope=...`. Answer with `python3 "$H" approve <id> --attempt-id <attempt> --request-id <req> --decision allow|deny`; for Codex retry approvals an `allow` decision requires `--sandbox read-only|workspace-write` (one retry only, never a blanket grant). Use `python3 "$H" reply <id> --expect <STEP_ID> --kind impl|review` to read and validate a reply; `inspect <id>` shows status and pending request details.
- **Parallel worktrees:** `run-parallel` requires a Git repository and uses one isolated worktree/branch per step (`branch_prefix` default `liteorche`, `worktree_root` optional, `max_parallel` default 3). `plan.json` takes `cwd`, `steps[]` (`step_id`, `title`, `provider`, `brief`, optional `allow`, `thinking`, `mode`, `timeout`, `setup_cmd`, `env`), and optional `max_parallel`, `branch_prefix`, `worktree_root`; `depends_on` is not supported. `python3 "$H" run-parallel --plan "<plan.json>" --state "<state.json>" --dry-run` previews branches/setup; omit `--dry-run` to run (optional `--run-id`, `--max-parallel`, `--timeout`). Each worktree's changes are checked against `allow`; when all workers stop, the engine predicts conflicts with `git merge-tree` (fallback: changed-path overlap) and prints `PREDICTION: clean` or conflict count plus next commands. Steps waiting on permissions stop as `NEEDS_INPUT`; approve, then rerun the same command/state.
- **Approval-gated merge/clean:** `python3 "$H" merge --state "<state.json>"` previews drift/conflicts without applying; add `--approve` to apply into the main worktree and optional `--commit` to commit. `merge` refuses on drift, conflicts, or a dirty main worktree. `python3 "$H" clean --state "<state.json>"` previews; add `--approve` to remove worktrees and delete branches (refuses unmerged/dirty changes), or `--approve --force` together to override after explicit user approval. Both accept repeatable `--step <id>` to target selected steps.
- `python3 "$H" peek <file> --start <line> --lines <N>` prints line-numbered text (default/max 200 lines, 8 KB cap); binary or missing files exit with an error.
- `python3 "$H" ask --run-id "<RUN_ID>" --provider "<provider>/<model>" [--thinking <t>] [--cwd <dir>] [--timeout 180] --question "<text|@file>"` runs one read-only investigator and archives it immediately; the prompt requires `file:line` evidence and one `Unverified:` line, and output is capped at 2 KB.

## Worker Briefing & Lightweight Handoff

Every worker starts with zero parent context. Assign a unique `STEP_ID` (`S1-1`; retry `S1-2`; fix `S1-fix1`; re-review `S1-rev2`). Keep briefs lean — give the worker **what** to achieve and the boundaries, not step-by-step coding instructions:
1. **Goal & invariants:** concise objective plus any existing behavior that must not break.
2. **Edit boundary (`allow`):** exact editable target files (workers may read target files plus direct callers/related tests as needed; no repo-wide scans).
3. **Prohibitions & checks:** commit policy and verification command or acceptance criteria.

**Coordinator exclusively owns `$WF/BOARD.md` and `$WF/NOTES.md`** — workers never touch workflow files.

- **Implementation worker instruction block** (replace `<COMMIT_RULE>` concretely before launching):
```
[STEP_ID: <STEP_ID>]
Touch ONLY the listed editable target files; do NOT touch workflow files (BOARD.md/NOTES.md/history/BACKLOG).
Read target files plus direct callers/related tests as needed; do not scan the whole repository. If still unclear after reading ~5 extra files, report Status: blocked.
Run existing checks/builds to verify.
<COMMIT_RULE: either "Stage and commit ONLY the listed target files via `git add -- <target files> && git commit --only -m '<msg>' -- <target files>` (never include unrelated staged files; never push unless explicitly approved)." OR "Do NOT run git commit or git push.">
Reply in 6–8 lines max (in the user's language) starting with your STEP_ID:
- ID: <STEP_ID>
- Status: done / blocked
- Files changed: (basenames only)
- Verification: pass / fail / skipped (single word only)
- Verification detail: (1 line)
- Notes/Issues: (none or 1–2 lines)
```

- **Review worker instruction block (strictly read-only):**
```
[STEP_ID: <STEP_ID>]
Read-only review. Do NOT edit, create, or delete any files.
Inspect ONLY the target files via `git diff <BASE_SHA> -- <target files>` (plus any listed newly created untracked files). Never run unfiltered `git diff`.
Reply in 5–8 lines max (in the user's language) starting with your STEP_ID:
- ID: <STEP_ID>
- Status: pass / needs-fix
- Findings: (critical bugs/regressions only, max 5, 1 line each)
```

## Retries, Review Loop & Wrap-up

**Every retry, re-report or review fix** uses a fresh brief, one-step spec, new step ID and new state file. Stop and report when a cap is reached.

- **Build/test failure:** `Verification: fail` or `Status: blocked` with a fixable error → at most one verification retry (`S2-1` → `S2-2`, `require_change: false`).
- **Invalid reply format, clean file check:** one read-only re-report, or stop and report.
- **One review per implementation batch:** pass the combined changed paths (including untracked files), their directories and base commits to one read-only reviewer (`"kind": "review"`) via `run-batch`.
- **Review `needs-fix`** (shown as `FAILED needs-fix`, exit `1`): allow one fix (`S1-fix1`, interactive: confirm first), reusing the original implementer if eligible, then one re-review (`S1-rev2`, same base commit). Reuse the first review worker via `reuse_id` (it stays idle and unarchived on `needs-fix`; launch fresh only if stale/unavailable, passing prior findings) and instruct it to check the fix changes and direct callers for both prior findings and new regressions rather than re-reading unrelated code. If still `needs-fix`, log and stop.
- **Coordinator owns `$WF/BOARD.md` & `$WF/NOTES.md`:** read only the compact batch summary, never raw logs (`DONE` prints 1 line; open a `REPLY:` file only when a failure summary is not enough). Mark `[x]` once verification, file check and review pass; log blockers in `$WF/NOTES.md`.
- **Coordinator context diet (hard limits, cumulative per task excluding `$WF/BOARD.md` & `$WF/PLAN.md`):**
  - **Direct reads:** source code <= 50 lines total (no chunked re-reads), `grep` <= 20 lines, logs/diffs <= 30 relevant lines (`cat` on task logs and unfiltered `git diff` are forbidden).
  - **Bounded inspection:** prefer bounded `peek` or a delegated `ask` over unrestricted direct file reads, including during planning-phase codebase exploration.
  - **Failure debugging:** never open full `.log` or `REPLY:` files directly; follow summary -> bounded `peek` -> at most one `ask` investigator -> stop.
  - **Investigation triage (default = straight to implementer):** when the fix target is clear, skip separate investigation and dispatch directly to the implementation worker. Only launch a read-only investigator when a concrete brief cannot be written yet — lightweight worker for locating/fact lookup/log extraction, mid/high-tier worker for complex root-cause analysis (pass symptoms, constraints, and already-ruled-out causes; require <= 10-line summary). **Never chain investigators** (light → mid → impl).
  - **Keep coordinator lean:** use lower coordinator thinking effort on routine dispatch/status turns. Report mid-run progress in one line (batch, progress, blocker). Count only new implementation batches toward `batch_index` (exclude up to 2 review/fix retries for the same batch). Hand off at the boundary on **`HANDOFF_RECOMMENDED` (3 implementation batches) OR ~80k context**, whichever comes first.
- **Archive as you go:** workers with `keep: false` are archived automatically once passed. After review, release each kept implementer with `python3 "$H" archive "<RUN_ID>" "<ID>"` unless reused immediately.
- **Wrap-up:** only after the run is resolved and recorded, run `python3 "$H" cleanup "<RUN_ID>"` (never touch workers from other runs/projects). Because `/handoff-orche` has `disable-model-invocation: true`, do NOT self-invoke it — prompt the user to run it.
- **Final report to user (<= 10 lines):** completed steps, any blocked/stopped step with reason, usage-routing notes if any, and a 1-line prompt to run `/handoff-orche`.
