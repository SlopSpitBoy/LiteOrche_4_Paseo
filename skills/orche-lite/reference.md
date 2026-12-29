# Orche reference

Read only the section you need. All rules in [SKILL.md](SKILL.md) still apply.

## Setup

- Start with `orche init -n` (or `init --dry-run` via `liteorche` or the helper script). Summarize detected CLIs and proposed changes without exposing credentials or raw configuration. If none are detected, ask which CLI the user wants to connect. Do not install anything automatically.
- Keep existing permissions unless asked to change them. If unset, explain `ask` (pause for risky commands), `auto` (allow routine commands) and `bypass` (even destructive commands may run unconfirmed). These controls vary by provider; they do not govern Pi or generic CLIs, and both `ask` and `auto` default to unapproved command execution (`auto`) on `agy` and the workspace sandbox on `codex`. Let the user choose.
- Only with consent, run `init` or `init --permissions CHOICE`. Add `--workflow` only if requested. Run `doctor` and report what was detected, what remains unverified and any next step. Local authentication hints do not prove that login works. For setup alone, stop here. `doctor --smoke --profile NAME` sends a provider request, spends tokens and needs separate explicit approval.
- Optionally limit MCP tools for implementation workers via global profile `args`: Claude `--strict-mcp-config` or Pi `--no-mcp`. Keep project rule files enabled.
- Plan format and templates: [repository](https://github.com/SlopSpitBoy/Orche-lite#helper-commands). For `run` review set `review` and `review_provider`.

## Short CLI forms

- `orche status` shows recent detached runs and visible workers. Use `orche status STATE -w 270` for one run, or `orche watch -1` for one worker snapshot (`-a` to include hidden workers).
- `orche run PLAN -n` and `orche parallel PLAN -n` preview a plan. Use `-d` instead to detach after approval. `orche batch SPEC -d` starts a background batch. Without `STATE`, the CLI reports a temporary state path; reuse that path to resume the same run.
- `orche ask PROFILE "Question?"` and `orche debate PROFILE1,PROFILE2 "Question?"` generate a run ID when omitted. `orche steer STATE -m "New direction"` accepts inline text. After the user approves a pending request, `orche approve WORKER allow` uses its attempt and request IDs.
- `orche merge STATE` and `orche clean STATE` preview changes. Long flags and existing `--json` forms still work.

## Usage limits

Check again before each review or fix you launch yourself (`run-batch`). Below the block limits in SKILL.md:

- 5-hour window: from 50% used, lower thinking or use an approved same-tier peer; from 70%, reroute if possible. A reset within 30 minutes may be waited out.
- Weekly window: from 75% used, prefer a peer. If it resets within 24 h, skip this and use that account first.
- Unknown reset time: apply the normal limits. Stop if no approved route remains.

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
- A failed `verify_cmd` keeps the step out of `merge`.
- Preview `merge` and `clean` before asking approval.

## ask, debate

- `ask --run-id ID --provider P --question TEXT`: one read-only worker.
- Second opinion: `debate --run-id ID --participants P1,P2[,P3] --question TEXT` (two anonymous rounds, quorum 2, one shared timeout). With `--json`, `rounds` holds answers and `labels` the names.

## Answering permission requests

After the user decides: `approve ID --attempt-id A --request-id R --decision allow|deny`. Codex retries also accept `--sandbox read-only|workspace-write`.

## steer

- Put the instruction literally in FILE, then `steer --state STATE [--step ID] --message-file FILE --json`.
- Works only for the implementation worker of a running `run` step on `claude`, `codex`, `pi`, `agy`, `gemini` or a generic provider with `resume_args`. Wait for the worker to report a session ID.
- While `delivery: queued`, add `--request REQUEST_ID` to the `status` wait until it shows delivered or refused, then drop it.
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
- Record run IDs and state paths first. Check every `ok`/`exit_code`; continue after `run`/`run-parallel` only on the completed status (SKILL.md, Exit), else print IDs and state path and end.
- A script never runs `approve`, `merge --approve` or `clean --approve` without user approval; launch approval still applies.

## Exit codes

`0` ok, `1` failed or input needed, `2` invalid request, `3` unexpected changed path, `4` required change missing, `5` unexpected commit, `124` timeout.
