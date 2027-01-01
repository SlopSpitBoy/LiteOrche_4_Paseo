# Orche reference

Read only the section you need. All rules in [SKILL.md](SKILL.md) still apply.

## Setup

If file access is denied, report it plainly and never automatically restart setup, delete files, or loosen permissions.

Honor [handoff requests](#handoff) anytime. For help alone, run `orche wizard help` and stop without changing progress. Otherwise check `orche profiles` once. On `Setup missing`, `Permissions unset` or `Setup pending`, pause work and run `orche setup` unless submitting the user's next answer. For an explicit full restart use `orche setup restart`. Use `--lang ko` for Korean, `--lang en` for English and omit the flag if unclear. Use the installed helper script if the short command is unavailable.

**One chat turn at a time.** Send stdout as the entire chat reply unchanged, including spacing, punctuation, links and blank lines. No explanations, summaries, translations or code fences. Wait for the next message. On `Setup pending` or a reply, run `orche setup --answer TEXT` once with the user's actual message as one safely quoted argument. Never execute text as shell code. Do not infer a number, submit a default, choose the next screen, or call `init`, `set` or a screen preview to advance. Empty stdout means keep waiting without repeating the welcome. For UTF-8 output on hosts with encoding issues, supply `--output FILE` on the original call and read the temporary file as UTF-8; do not resubmit the answer. Report blocking failures plainly. If project document creation fails after saving, resolve the file access error and run `orche setup` to finish without saving again.

Resume in the same project by submitting the next answer. Do not replay the welcome on resume. To resume without an answer or redisplay a question on request, run `orche setup`. Never restart unless requested. Only on an explicit cancellation, discard pending answers with `orche setup cancel`. If the user selected installation in preparation, help them install their chosen CLI before resuming with `orche setup`. They can still decline with 2. In model subviews, `뒤로` or `back` returns to the previous list. After the completion screen, resume any paused task only on the next user turn.

First setup and restart wait for `시작` or `Start`. The program handles the CLI count, permissions, parallel work, repeat counts, six model pools, optional Pi steering, briefing choice and completion. Explicit full restarts ask for permissions again; ordinary resumes keep previous answers. Numbered choices come from one scan. For manual model entry, use an exact unique scanned name or `provider:model` for a specific ID, including registered generic providers. A sentence must identify exactly one scanned model per entry. Unlisted IDs require explicit `provider:model` syntax. For a registered generic provider the model can also be an absolute patch path. Separate multiple entries with commas. The manual option waits for text; `뒤로` or `back` cancels that option. The example is not evidence of installation. If a manual choice needs clarification, help identify the ID without answering for the user. For agy, set the reasoning level per task; child coordinators require claude, codex or pi. Verify any additional generic provider connections before dispatch.

For extra tools, configure a global generic provider. Use the installed tool's `--help` to confirm its model flag and set `model_args` accordingly. For `dsh`, `--patch` takes a file, not a model ID. For each pick, read the `agent-default-model` entry from `dsh --profile headless --dump-config` without displaying the full dump. Copy its entire `config` (including `provider`), changing only `model` to the scanned ID. Save a separate YAML patch in the user settings directory, with this structure:

```yaml
- id: agent-default-model
  config:
    provider: "PROVIDER_FROM_CONFIG"
    model: "PICKED_ID"
```

Verify the entry with `dsh --profile headless --patch FILE --dump-config`. Set the global provider's `model_args` to `["--patch", "{model}"]` and the role profile's `model` to the absolute patch file path. Do not pass the ID as a filename.

### Pi steering

After setup, check `orche profiles` again immediately after saving a Pi profile (including `init --add-cli pi`). Act on its Pi wake HINT then, otherwise after finishing the requested work (including when running inside Pi, `PI_CODING_AGENT`). During agent profile reset, act after the model pick as described under [Change settings](#change-settings). Never probe Pi files separately.

- Missing: once per session, run `orche setup 4-7` using the setup language and exact-output rules. Setup and role changes handle this internally. Never ask again after a decline.
- Outdated: run the install command without asking. Never overwrite a modified file.
- The wizard includes the reload notice when it installs or updates the extension. Outside setup, tell the user to enter `/reload` or open a new session after updating.

## Guard hooks

Claude Code (`claude`), Codex (`codex`) and Antigravity (`agy`) use optional pre-tool hooks to block built-in delegation. Pi (`pi`) uses a local extension that restores the guard when you resume a session. Check `orche hooks status`. Use `orche hooks install --harness NAME` to enable or update a guard and `orche hooks remove --harness NAME` to remove it. In Codex, the user must approve the hooks manually via `/hooks`. Never create or simulate approval.

If no approval popup appears in the Codex desktop app or Paseo, run `codex` in a terminal and enter `/hooks` once.

Only a prompt starting with `/orche-lite`, `$orche-lite` or (in Pi) `/skill:orche-lite` activates the guard for that session. Leading whitespace is fine. A mention in normal chat never activates it. `help` or `도움말` alone after the command leaves the guard unchanged. Exact `/orche-lite --off` turns it off for this session. Workers (`LITEORCHE_WORKER=1`) always block nested delegation, even after `--off`.

For `orche profiles` and hook installation, display the matching-language `NOTICE:` line verbatim, without omission or paraphrase. On approval, run the suggested install command for each chosen tool. On decline, run `orche hooks skip` to silence future hints.

## Change settings

Use `orche setup MODE` with the same chat and exact-output rules as [Setup](#setup). Use `change` if unclear, `restart` for a full restart, `1` permissions, `2` parallel, `3` repeat, `5/6` briefing or `change-4` for role selection. Use `change-worker` or `change-reviewer` for an unspecified tier. Named roles use `4-1` coordinator, `4-2` light worker, `4-3` heavy worker, `4-4` light reviewer, `4-5` heavy reviewer or `4-6` explorer. Never edit the settings file directly. "Just this once" applies only to the current request and never opens setup.

## Pre-task briefing

Before any execution, including exploration or debate, use the `Briefing:` value from `orche profiles`. Choose a fresh ID per request. For `show`, display exact stdout and proceed immediately. For `confirm`, the renderer adds a blank line and `이대로 진행할까요?` or `Proceed with this plan?`. Display exact stdout and stop until approved. An ID records rendering, not consent. For `off` or an explicit user request to skip, omit rendering and use `--brief-id skip` on execution commands.

Write temporary UTF-8 JSON and run `orche wizard briefing --brief-id ID --input FILE --lang ko` (or `--lang en`). Mode defaults to the saved setting; `--mode confirm` can request approval for this task. Pass the same `--brief-id ID` from the same working directory on every `ask`, `debate`, `run`, `run-parallel` (`parallel`), `run-batch` (`batch`) or `launch` for this request, including examples below. Never reuse it for a different request.

The CLI enforces recorded briefings only for explicitly saved `show` or `confirm`; coordinators still follow the displayed default. Pending setup blocks new executions even with `skip`. Internal workers, dry runs, existing-state resumes and `doctor --smoke` are exempt. Direct Python API calls do not run the CLI gate. JSON keys: `task` (text), `parallel` (whether and how the work runs in parallel, and why), `rounds` (`{"max": N, "once": true|false}`, `"until-pass"` or `"none"`), `steps` (non-empty list) and optional `notes` (at most 5 lines; omit when there is nothing unusual).

Each step is an object with `kind`: `explore`, `debate`, `impl`, `review`, `fix`, `final_review`, `final_fix` or `check`. Use `explore` for investigation and `debate` for discussion; both take `text` and optional `provider` like `review`. Use `rounds: "none"` for no review. Adjust the count and order to the task. In each worker or reviewer `provider` display value, include the assigned light/heavy role and model in the user's language. `impl` has `items` (`[{"text": "...", "provider": "..."}]`, sub-numbered under the step); if all items use the same model it goes on the step title, and if models differ the title has no model and each item ends with its own `(`provider`)`. Other steps have `text`; `review`/`fix`/`final_review`/`final_fix` take optional `provider`, and `fix`/`final_fix` take `reuse: true` when the implementing AI continues in the same session. `check` is always the coordinator and takes no provider. Put the user's own instructions (quota, model choice, omissions, do-not-touch) first in `notes`, then quota shortage, uncommitted edits, unavailable model and substitute, same-company review, unverifiable items, and mid-task questions. Never include estimated time or cost.

For plan changes in `show` mode or after approval, report only the change in one line. While `confirm` approval is pending, re-render the full revised briefing with the same ID and stop again for explicit approval.

## Handoff

`orche-lite` stays manual. Invoke the installed `handoff-lite` skill, not a helper subcommand.

- On request (`/handoff-lite`, `$handoff-lite`, “세션 정리해줘”, “핸드오프 해”, “Wrap up this session”), hand off immediately, even mid-task, after failure, while waiting for approval, or after solo work. Snapshot by default. Only explicit close, pause or cleanup requests authorize the manual closing procedure.
- While work remains, long context or `HANDOFF_RECOMMENDED` means ask first between batches. If agreed, hand off immediately.
- Automatic: only the main coordinator, once per fully completed user orchestration after all required checks and reviews pass. Use the original orchestration ID from `Active: <run_id>` on the active board, not a worker or retry ID. On resume, recover the original ID from the task record if needed; never generate a replacement for a completed request. Before the final success reply, check for the exact standalone line `Completed: <run_id>` with that ID. If present, skip the automatic snapshot. Otherwise invoke `handoff-lite` with that ID and verify the saved line. Report an unresolved ID or failed write instead of claiming a handoff. Never infer completion from a worker, batch, review, retry or CLI exit. No automatic handoff for ongoing, failed or approval-blocked work, questions, solo tasks, setup, help or `--off`.
- Use the skill's record-only snapshot, preserving plans, notes, workers and Git state. On branches write only to the branch workbench. If the skill is unavailable or recording fails, report the gap; never claim success.

## Plan format

Optionally limit MCP tools for implementation workers via global profile `args`: Claude `--strict-mcp-config` or Pi `--no-mcp`. Keep project rule files enabled.

Plan format and templates: [repository](https://github.com/SlopSpitBoy/Orche-lite#helper-commands). For `run` review set `review` and `review_provider`. Optional top-level plan keys for `run` and `run-parallel`: `fix_cycles` (any positive integer or `until-pass`; default is the saved setting, else 2) and `max_usage` (quota percent used, above 0 and at most 100).

## Short CLI forms

- `orche status` shows recent detached runs and visible workers. Use `orche status STATE -w 270` for one run, or `orche watch -1` for one worker snapshot (`-a` to include hidden workers).
- `orche run PLAN -d` and `orche parallel PLAN -d` start immediately in the background (`-n` previews when `--confirm` is used). `orche batch SPEC -d` starts a background batch. Without `STATE`, the CLI reports a temporary state path; reuse that path to resume the same run.
- `orche ask PROFILE "Question?"` and `orche debate PROFILE1,PROFILE2 "Question?"` generate a run ID when omitted. `orche steer STATE -m "New direction"` accepts inline text. After the user approves a pending request, `orche approve WORKER allow` uses its attempt and request IDs.
- `orche merge STATE` and `orche clean STATE` preview changes. Long flags and existing `--json` forms still work.

## Usage limits

`ask`, `debate` and `run-batch` automatically check each provider before launching workers. Use `--max-usage PERCENT` (or `max_usage` in the batch spec) to require fresh quota data. Without an explicit maximum, missing quota data alone does not block a launch. Below the block limits in SKILL.md:

- 5-hour window: from 50% used, lower thinking or use an approved same-tier peer; from 70%, reroute if possible. A reset within 30 minutes may be waited out.
- Weekly window: from 75% used, prefer a peer. If it resets within 24 h, skip this and use that account first.
- Unknown reset time: apply the normal limits. Stop if no approved route remains.

Quota sources:
- Codex: local session telemetry. Claude: read-only from the local Claude login, sent only to Anthropic, never stored.
- Antigravity (`agy`): built-in via `agy usage --json`. Grok (`grok`): built-in via local login or environment credentials.
- Other providers: user-global `usage_probes`. A working probe for Codex or Claude replaces the built-in reading.

`run` and `run-parallel` check the step provider before starting each step and stop at the block limits, or at `max_usage`, which also stops when fresh data is missing. Inside a step, each review and re-review checks the reviewer’s provider and each fix checks the implementation provider. A limit pause preserves completed work so the same command and state can resume at the blocked phase. A child step also checks before each child turn and each of its workers.

A limit stop ends with status `limit`: `run-parallel` starts no new step, lets other started steps finish and leaves the rest resumable. A started child step keeps checking each next launch against that launch's own provider and stops only if that check fails, so it can keep spending tokens on other providers. Rerun the same command and state once the limit clears; finished parallel steps can be merged first. Parallel work shares quota, so this is not an exact cap.

Optional spend budget, in the global `profiles.json` only:
```json
{"settings": {"budget": {"check_interval_minutes": 10, "providers": {
  "claude": {"5h": {"usd": 5}, "7d": {"tokens": 2000000}}}}}}
```
Windows are `5h`, `24h` and `7d`; `tokens` counts input plus output. It sums the local ledger, so it is not an exact cap. A reached budget stops `run` and `run-parallel` the same way as a quota limit. `check_interval_minutes` (default 10) is how often quota is re-read.

## run-batch

`run-batch --run-id ID --spec SPEC --state STATE --detach`: one step or 2–3 independent ones, with file and reply checks (combined only in a shared tree). Follow it with `status` as in SKILL.md.

The spec is JSON:
```json
{"batch_index": 1, "steps": [
  {"step_id": "S1", "kind": "impl", "title": "Fix parser", "provider": "PROFILE",
   "brief_file": "/abs/tmp/S1.md", "cwd": "/abs/project", "allow": ["src/parser.py"]}
]}
```
- Required: `batch_index`; per step a unique `step_id` (same as in its brief), `kind` (`impl` or `review`), `title`, `provider` (profile name), `brief_file`.
- `allow`: exact file paths relative to the step's `cwd`; no directories or patterns. It defaults to `[]`, so list every file an `impl` step may edit; `impl` also fails if none changed (`require_change`, default true).
- Optional: `cwd`, `thinking`, `require_change`, `no_commit` (default true), `reuse_id` (see Worker reuse). `depends_on` is rejected.

Unlike `run`, you write each brief's ID and reply format, and you run the review yourself.

Implementation brief: put `[STEP_ID: <unique ID>]` above the SKILL.md brief, and after it:
```text
Reply in at most eight lines:
ID: <unique ID>
Status: done | blocked
Changed: <files>
Verification: pass | fail | skipped
Checks: <one line>
Notes: <blocker or none>
```
`done` is accepted only with `Verification: pass`.

Review brief (`kind: review`):
```text
[STEP_ID: <unique ID>]
Read only. Never edit, create or delete files. Check <goal and invariants>.
Changed files: <every changed and new file>. Base commit: <base SHA>.
<how to inspect, see below>
Report in at most eight lines:
ID: <unique ID>
Status: pass | needs-fix
Findings: <up to five critical bugs or regressions, one per line, or none>
```

How to inspect, by reviewer provider:
- `codex`: `Run git diff <base SHA> -- <targets>; read new files directly.`
- All others (no shell): `Read the changed files directly. Shell commands are unavailable.` If old behavior matters, append the scoped diff to the brief file with a shell redirect, without printing it (Windows: from `cmd`, which keeps UTF-8).

For the re-review, reuse the reviewer if eligible (see Worker reuse), else pass the prior findings.

## Parallel runs

- After approval replace `--dry-run` with `--detach` and follow with `status` as in SKILL.md.
- `run-parallel --plan PLAN --state STATE --dry-run` uses one Git worktree per step.
- Each step requires `allow` (exact editable paths; `[]` = no edits).
- Use it for work that does not share files; if steps touch the same files or depend on each other, use sequential `run`.
- A failed `verify_cmd` keeps the step out of `merge`.
- Per step, `review: true` with `review_provider` (required) reviews in that step's worktree and fixes up to `fix_cycles` times. Only a passed review can be merged; a failure does not stop other steps.
- With any reviewed step, a step holds its `max_parallel` slot through its last review, and step `verify_cmd` runs one at a time.
- Top-level `merge_verify_cmd` (string or argv list) runs in the target repository during `merge --approve`, after changes are applied and before any commit. Its time limit is the run's `--timeout`, else 540 seconds. On failure the changes stay uncommitted: fix, then rerun the command there by hand before committing.
- Preview `merge` and `clean` before asking approval.

### Child coordinators

`child: true` gives a step's implementation to a read-only coordinator, for a large independent feature needing several rounds of investigation and design. It costs more tokens than a plain step.

```json
{"cwd": "/absolute/project", "steps": [{
  "step_id": "F1", "title": "Add export", "brief": "Add CSV export with tests.",
  "child": true, "provider": "planner", "worker_provider": "standard", "worker_thinking": "medium",
  "max_rounds": 3, "allow": ["src/export.py", "tests/test_export.py"],
  "verify_cmd": ["python3", "-m", "unittest"], "review": true, "review_provider": "review"
}]}
```
- Required: `review: true`, `review_provider`, `verify_cmd` and `worker_provider`. `provider` is the child's profile and must be `claude`, `codex` or `pi`; `thinking` applies to it.
- Optional: `worker_thinking` (workers' thinking) and `max_rounds` (1–5, default 3).
- Each round the child proposes 1–5 steps; the engine runs them one at a time with `verify_cmd`, limited to paths in the parent `allow`, and returns the results. The child never edits or launches anything, and permissions are not widened.
- When the child reports done, the whole feature goes through the usual verification, review and fixes. Merge still needs user approval.

## ask, debate

- `orche ask PROVIDER/MODEL -q "@FILE" -t LEVEL --timeout SEC` (or `ask --run-id ID --provider P --question TEXT`): one read-only worker.
- Second opinion: `debate --run-id ID --participants P1,P2[,P3] --question TEXT` (anonymous rounds from `debate_rounds`, default 2, or `--rounds` with any positive integer or `until-agreed`; quorum 2, one shared timeout). With `--json`, `rounds` holds answers and `labels` the names.
- Both `ask` and `debate` default to 180 seconds. `-q "@FILE"` reads a UTF-8 multiline prompt literally, without shell interpolation.
- For either command, use a named profile or copy `provider/model` verbatim from `Candidates` for each worker (never use `:` when the model ID contains `/`). An exact profile name wins first and preserves custom `env`/`args`/`executable`; a direct `PROVIDER/MODEL` uses provider defaults.
- For `agy` base IDs, select reasoning effort with `-t LEVEL`. If the ID already ends in `-level`, omit `-t` or match that level to avoid an error. One `-t` applies to every `debate` participant; never mix it with a differently suffixed `agy` ID.
- Both commands are read-only. Never assign `gemini`; `agy` read-only is best-effort with no shell commands. Generic providers need `read_only_args`.
- For this request only, map “until review passes” to plan `fix_cycles: "until-pass"` and “until they reach a conclusion” to `debate --rounds until-agreed`. Do not change saved defaults. From round 2, agreement requires everyone in the round to end with `CONCLUDED: yes`.

## Answering permission requests

After the user decides: `approve ID --attempt-id A --request-id R --decision allow|deny`. Codex retries also accept `--sandbox read-only|workspace-write`.

## steer

- Put the instruction literally in FILE, then `steer --state STATE [--step ID] --message-file FILE --json`. Use `--worker ID` for one `ask`, `debate` or `run-batch` worker.
- Works on running implementation, fix, review and child workers of `run` and `run-parallel`, and on `run-batch`, `ask` and `debate` workers. Wait for the worker to report a session ID when the tool can resume.
- While work is running, pass the user's new instruction to the relevant worker(s) with `steer` without asking first; do not restart unrelated workers. If the user only asks a question, answer it without steering.
- Tools with resume continue the same session. Tools without it are never killed by default: the instruction is queued as a follow-up and given after the current work finishes. Add `--replace` only when the instruction reverses the current work; the worker is stopped and restarted from the files it changed. Neither widens `allow` or permissions.
- While `delivery: queued`, add `--request REQUEST_ID` to the `status` wait until it shows delivered or refused, then drop it. A queued instruction is not delivered yet; the engine holds later steps and reports if it cannot be delivered.
- Report and follow any refusal reason; nothing changed unless it says the worker stopped.

## Worker reuse

- Reuse only a completed, unarchived session from the same run, with the same working folder (worktree), provider, model and settings, for related files and 2–3 steps.
- A read-only session stays read-only: never reuse it to edit or grant it permissions.
- Rotate Claude workers after 3000 idle seconds.

## agy, gemini, generic providers

- Providers: `claude`, `codex`, `pi`, `gemini`, `agy`, plus generic ones.
- `gemini`, `agy` and generic providers have no live or retry approval.
- `gemini` cannot enforce read-only mode: never give it `ask`, `debate`, review or `doctor --smoke`.
- Generic providers do read-only work only if configured with `read_only_args`.
- `agy` implementation defaults to `--mode auto`. In any other mode, including read-only (best effort), a shell command is denied and fails the whole worker: never ask it to run commands there.
- `--dangerously-skip-permissions` needs `allow_dangerous` or the user's global `bypass`.

## Scripting

- `--notify-agent` does not wake the coordinator.
- `--json` exists on `status`, `ask`, `debate`, `run`, `run-parallel`, `merge`, `clean`, `inspect`, `wait`, `approve`, `reply`, `steer`, `cancel`; use it when parsing (stdout only: `ok`, `exit_code`, `result`, `error`).
- Script only approved lookups → condense results → write a plan → preview with `--dry-run`. Save raw output outside the tree. Preserve every `Unverified:` line, failure and approval request. Stop there; execute `run` separately after approval.
- Record run IDs and state paths first. Check every `ok`/`exit_code`; continue after `run`/`run-parallel` only on `status: completed` (`result.status` in JSON), else print IDs and state path and end.
- A script never runs `approve`, `merge --approve` or `clean --approve` without user approval; launch approval still applies.

## Exit codes

`0` ok, `1` failed or input needed, `2` invalid request, `3` unexpected changed path, `4` required change missing, `5` unexpected commit, `124` timeout.
