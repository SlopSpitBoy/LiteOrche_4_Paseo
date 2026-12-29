# Orche-lite

Coordinate coding agents from one plan. Use one CLI for every step, or let one agent implement a change and another review it.

Orche-lite works directly with Claude Code, Codex, Pi, Gemini CLI, and Antigravity. **Use another CLI?** [Connect it through configuration](#generic-providers) if it accepts prompts on standard input and returns text or JSON Lines. No engine changes are needed.

```bash
npx skills add SlopSpitBoy/Orche-lite
```

- **`/orche-lite`** runs planned steps, checks which files changed, and coordinates verification and review.
- **`/handoff-lite`** records progress and open questions so the next session can pick up where you left off.

The engine uses only the Python 3.9+ standard library. No MCP server or orchestration daemon is required.

[Setup and upgrades](#quick-setup) · [Usage](#usage) · [Provider support](#provider-support) · [Download ZIP](https://github.com/SlopSpitBoy/Orche-lite/releases/latest)

## Why This Exists

Off-the-shelf subagent orchestration often burns tokens fast for 4 reasons:
1. **Parent context bleed:** Forked or over-briefed subagents re-read long coordinator chats.
2. **Whole-repo re-exploration:** Vague prompts force every fresh worker to search and read the repository from scratch.
3. **MCP schema tax:** Keeping orchestration MCP tools enabled adds heavy tool schemas to every turn of every session, even when you aren't orchestrating.
4. **Coordinator bloat:** Verbose worker logs and reasoning streams pile up in the coordinator's context.

How Orche-lite keeps the coordinator's workload small:
- **MCP off, CLI on:** A single Python helper (`orche_helper.py`) launches and supervises provider CLIs directly from the terminal only when invoked (`/orche-lite`).
- **`.md`-driven execution:** The coordinator writes exact step specs in `workflow/PLAN.md` and tracks progress in `workflow/BOARD.md` (<= 20 lines). Workers start in a clean room, read ONLY their step and listed files, and return a 5–8 line summary.
- **Cross-provider tiering:** Mix Claude, Codex, pi, Gemini, and Antigravity (`agy`) profiles under one coordinator — always picking the lowest tier that fits, with cross-family code review.
- **Smart cache TTL & worker rotation:** Reuses the same worker session across up to 2–3 consecutive same-model steps on related files to preserve prompt cache, rotates automatically when switching to unrelated files or when a Claude-family worker sits idle (`>=50m`), and verifies file scope and every reply strictly via `orche_helper.py`.
- **Resumable batches & autonomous plan runs:** `run-batch` dispatches 1–3 workers, waits, validates replies, checks files and archives finished workers (`DONE` prints 1 line). `run` executes a sequential `plan.json` end-to-end with `--dry-run` approval tables, direct engine verification (`verify_cmd`), test-file change flagging, optional cross-review + 1x auto-fix, `checkpoint` pauses, label-based deduplicated resume, and 1-shot completion notifications.
- **Multi-worktree parallel runs:** `run-parallel` runs independent steps concurrently in isolated Git worktrees, validates changed files against `allow`, runs per-step `verify_cmd` directly in each worktree, predicts conflicts with `git merge-tree` (falling back to changed-path overlap on older Git), and exposes approval-gated `merge` and `clean`.
- **Profiles & usage ledger:** Profiles live in `~/.liteorche/` (overridable via `LITEORCHE_HOME`), with project-local `.liteorche.json` limited to safe scalar overrides. Every worker records a usage ledger entry, and `usage` summarizes the ledger and runs optional user-global external `usage_probes`.
- **Two-track approvals:** Live permission requests and retry-with-approval requests are both handled explicitly via `approve` and `reply`, never silently auto-approved.
- **Coordinator context diet (`ask`, `peek`, 3 KB cap):** `peek` bounds direct reads to 200 lines / 8 KB, `ask` delegates read-only codebase lookups to a fresh worker (requiring `file:line` evidence + `Unverified:` within a 2 KB cap), and helper outputs are hard-capped at 3 KB with overflow saved to temp logs.

## Provider Support

| Provider | Resume | Live approval | Retry approval | Usage stream | Notes |
| --- | --- | --- | --- | --- | --- |
| `claude` | Yes | Yes | Yes | Yes | Prompt over stdin; command-scope approval |
| `codex` | Yes | No | Yes | Yes | Sandbox-scope approval via `--sandbox` on retry |
| `pi` | Yes | No | No | Yes | Print-mode JSON; prompt over stdin |
| `gemini` | Yes | No | No | Yes | Not measured against a local CLI; adapter follows the documented stream-json contract |
| `agy` | Yes | No | No | Yes | Antigravity CLI 1.6.4 stream-json; prompt via `--print` only (stdin unused); read-only sessions use `--mode plan` (best effort); denials fail (no exact per-action retry grant) |
| [Generic CLI](#generic-providers) | Optional | No | No | Optional | Configure `resume_args` and a session ID for resume and steering. Map usage events to track tokens. |

`ask`, `debate`, and `review` run in enforced read-only mode for `claude` (`--tools Read,Grep,Glob --strict-mcp-config --permission-prompts none`), `codex` (`--sandbox read-only`), and `pi` (`--no-mcp --tools read,grep,find,ls`). `agy` read-only sessions use `--mode plan`, which is best effort: your own `agy` allow rules can still apply. `gemini` cannot enforce read-only mode and is blocked for read-only sessions (`ask`, `debate`, `review`, and `doctor --smoke`). Implementation workers use `agy --mode auto` by default, so they can run commands without asking (set the profile mode to `accept-edits` to limit them to file edits); `--dangerously-skip-permissions` requires `allow_dangerous` or your global `bypass` choice, and only allowlisted `agy` profile arguments are accepted. Unless the mode is `auto`, `agy` workers are told not to run shell commands, because a denied command fails the worker; use `verify_cmd` for checks. Reviewers read changed files directly.

## Quick Setup

1. **Install both skills (`orche-lite` + `handoff-lite`):**

   Upgrading from v0.3.9 or earlier? Install both new skills and update your shortcuts to `/orche-lite` and `/handoff-lite`. The `liteorche` CLI, Python imports, and existing settings and run history in `~/.liteorche` are unchanged.

   - **One-line install (recommended):**
     ```bash
     npx skills add SlopSpitBoy/Orche-lite
     ```
   - **Download ZIP:**
     Download the latest release ZIP from the [releases page](https://github.com/SlopSpitBoy/Orche-lite/releases/latest), unzip it, and follow the manual install step below.
   - **Manual install:**
     Copy `skills/orche-lite/` and `skills/handoff-lite/` into your shared skills folder:
     ```bash
     cp -R skills/orche-lite skills/handoff-lite ~/.agents/skills/
     ```
     If you use **Claude Code**, also symlink both:
     ```bash
     ln -sfn ~/.agents/skills/orche-lite ~/.claude/skills/orche-lite
     ln -sfn ~/.agents/skills/handoff-lite ~/.claude/skills/handoff-lite
     ```
   - Make sure at least one coding CLI works in your terminal. Use a built-in provider or [configure your own](#generic-providers).

   - **Optional packaged CLI:** from a repository checkout you can install the CLI with `pip install .` (or `pip install -e .` for an editable install) and then run `liteorche ...` directly, e.g. `liteorche doctor`. The no-install `python3 "$H" ...` path keeps working unchanged.

2. **Discover CLIs and check your setup.** From your project root, set `H` to the installed helper path. On Windows PowerShell use `$H = "$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"` and `python` instead of `python3`.
   ```bash
   H="$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"
   python3 "$H" init --dry-run
   python3 "$H" init
   python3 "$H" profiles
   python3 "$H" doctor
   ```
   `init` searches absolute PATH directories other than the current directory without running any CLI. It creates `~/.liteorche/profiles.json` (or `$LITEORCHE_HOME/profiles.json`) only if absent. Each detected CLI gets a same-name profile with just `provider`; `MODEL` = `default` leaves model selection to the CLI. `omp` is not a built-in provider. If none are detected, install a supported CLI and add an entry such as `"pi": {"provider": "pi"}` inside the empty `profiles` object. Repeating `init` changes an existing file only to store your permission choice.

   **Worker permissions:** on a terminal, `init` asks once; otherwise run `init --permissions ask|auto|bypass` (run it again to change). `ask` stops for risky commands, `auto` (recommended) lets routine work proceed, `bypass` never asks, so destructive commands run without confirmation. Settings in a profile or step still win (including `allow_dangerous: false`, which blocks `bypass`), `ask`/`debate`/review workers stay read-only, and `pi` and generic providers are not affected. `codex` uses the same workspace sandbox for `ask` and `auto`; `agy` runs both in its `auto` mode, which does not ask before commands.

   `doctor` checks PATH, merged profile settings and local authentication hints without launching providers or quota probes. A key or credentials file does not prove a login works; `unknown` can mean a system keychain is in use. For a **token-consuming** test, explicitly choose one available profile, e.g. `python3 "$H" doctor --smoke --profile codex`. This sends one short read-only request; providers without enforced read-only mode (currently Gemini) cannot run it.

   **Optional workflow:** `init --workflow` creates missing `workflow/PLAN.md`, `BOARD.md` and `NOTES.md` starters without replacing existing files. Add `--dry-run` to preview. For full templates see [templates/](https://github.com/SlopSpitBoy/Orche-lite/tree/main/templates) in the repository or extracted kit, not the installed skill folder. Put the plan and board in `workflow/branches/<branch-with-slashes-replaced-by-dashes>/` for feature branches.

3. **Customize profiles (optional):**
   Edit the global file to name roles or pin a model. Use clear `description` fields:
   - **Lead / Deep Review:** Top-tier model
   - **Precision Implementation:** High-accuracy coding model at `low`–`medium` thinking
   - **Standard Implementation & Cross-Review (2 families):** Mid-tier models from two different providers
   - **High-Volume / Repetitive Implementation:** Fast, low-cost model
   - **Simple / Logs / Lookup:** Lightest model (`low` thinking)

   Example `~/.liteorche/profiles.json`:
   ```json
   {
     "default": "standard",
     "profiles": {
       "standard": {"provider": "claude", "model": "sonnet", "thinking": "medium", "description": "Standard implementation"},
       "review": {"provider": "codex", "model": "gpt-5", "thinking": "medium", "description": "Cross-family review"}
     }
   }
   ```
   A project-local `.liteorche.json` may only set allowlisted scalar overrides (`provider` without changing an existing global profile's provider, `model`, `thinking`, `notes`, `description`, `timeout`) plus `version`/`default`/`profile`/`profiles`. It can never set executables, arguments, environment, hooks, permission modes, sandbox modes, or `usage_probes`; any forbidden or unknown key rejects the whole local file.

4. **Optional external usage probes:**
   Add `usage_probes` to user-global `~/.liteorche/profiles.json`. Each probe is an argv list (never a shell string) and must print JSON `{"provider": "...", "remaining_percent": <number|null>, "reset_at": <string|null>, "label": <string|null>}`:
   ```json
   {
     "usage_probes": [
       {"name": "claude-quota", "provider": "claude", "argv": ["/path/to/your/probe", "--json"]}
     ]
   }
   ```
   Probes are loaded from the user-global config only; project-local probes are ignored and rejected.

## Usage

First, ask your coordinator (a top-tier session) to write the steps into `workflow/PLAN.md` and `workflow/BOARD.md`. Then invoke `/orche-lite`:

- **Interactive mode (default — confirms before each step):**
  ```
  /orche-lite
  ```
- **Overnight / batch mode (one upfront approval, then runs sequentially):**
  ```
  /orche-lite --auto
  ```
- **Custom limits:**
  ```
  /orche-lite --auto --max-usage 85 --timeout 600
  ```
- **Wrap up when finished (or before starting a fresh coordinator session):**
  ```
  /handoff-lite
  ```

## Helper Commands

- `init` — discover supported CLIs and create user-global `profiles.json` if absent and set worker permissions (`--dry-run`, `--workflow`, `--permissions ask|auto|bypass`)
- `doctor` — check PATH, profiles and local auth hints without model calls (`--smoke --profile NAME` for an explicit read-only test)
- `profiles` — print merged profiles table
- `usage [--since-hours N]` — summarize the usage ledger and run user-global `usage_probes`
- `run-id` — generate a run ID
- `run-batch` — dispatch and verify a resumable batch
- `status` — read-only progress of a run (`--state`, `--wait SECONDS` up to 1200, `--request ID`, `--json`)
- `run` — execute a sequential `plan.json` (`--dry-run` preview, `--notify-agent`)
- `run-parallel` — execute independent steps in isolated Git worktrees (`--max-parallel`, `--timeout`, `--dry-run`)
- `merge` / `clean` — approval-gated worktree integration and cleanup (`--approve`, `--commit` / `--force`, `--step`)
- `approve` — answer a live or retry permission request (`--attempt-id`, `--request-id`, `--decision allow|deny`, optional `--sandbox`)
- `steer` — give a running `run` step a new instruction without restarting it (`--state`, `--message-file`, optional `--step`)
- `inspect` / `reply` / `cancel` — check worker status, read and validate replies, cancel a worker
- `ask` — one read-only investigator worker (archived immediately, 2 KB output cap)
- `debate` — two-round read-only debate with 2–3 participants (anonymous A/B/C answers, 2 KB per-answer cap)
- `watch` — live read-only view of workers, for a separate terminal (`--once`)
- `peek` — bounded line-numbered file view (max 200 lines / 8 KB)
- `archive` / `cleanup` — release idle workers or clean up a run's workers
- `launch` / `send` / `wait` / `snapshot` / `check-files` / `lock` — low-level primitives

### Background runs

`run`, `run-parallel` and `run-batch` accept `--detach`: the plan is checked, the same command starts in the background, and the call returns with the state path, log path and status command. The record and log are private files next to the state file, so keep `--state` outside the work tree (or in an ignored folder). A second start on a running state is rejected. `--dry-run` never detaches, and without `--detach` the commands run in the foreground.

`status --state STATE` reports running, completed, checkpoint, failed, needs input, timeout or interrupted, the steps, elapsed time, final exit code, open approval requests and `steer` results. With `--wait 1200` it returns as soon as there is something to act on, otherwise after the wait. Stopping `status` never stops the run.

The coordinator keeps its turn open while it waits. To reply or change direction right away, press Stop and send your message; the work keeps running. Without Stop, some apps hold your message until the wait ends. Experimental, tested on macOS only: `status --wait N --wake` also returns early when the program running it receives input, and waits at most 270 seconds.

### Batch reference

Run the helper from the project root. Save `run-id` once per run. Write UTF-8 briefs and JSON literally, not via shell interpolation. Keep unique brief/spec/state files outside the worktree, e.g. in the system temporary directory. Use literal paths and IDs if your shell does not persist variables.

```json
{
  "batch_index": 1,
  "steps": [{
    "step_id": "S1", "title": "Update parser", "provider": "standard",
    "kind": "impl", "brief_file": "/absolute/path/to/brief.txt", "allow": ["src/parser.py"]
  }]
}
```

```bash
python3 "$H" run-batch --run-id "$RUN_ID" --spec "$SPEC" --state "$STATE" --timeout 540
```

- Use 1–3 independent steps with unique IDs. `provider` accepts a profile name or `provider/model`. Optional fields: `cwd`, `mode`, `thinking`, `reuse_id`, `no_commit` (default true), `require_change` and `keep` (both default true for implementation, false for review). No `depends_on`. Count implementation batches only in `batch_index`.
- `allow` names exact editable paths relative to `cwd`. A shared directory gets a combined check, not per-worker attribution. Non-Git directories skip Git checks. Serialize competing builds with `lock KEY -- COMMAND ARGS...` using the same key.
- `inspect ID` before reuse: only completed, unarchived workers from the same run, same directory/provider/model and related files. Rotate after 2–3 steps or Claude idle time ≥ 3000 seconds. Never elevate read-only sessions.
- Exit codes: 0 passed, 1 failed/input needed, 2 invalid spec/state, 124 timed out. File checks: `rc: 3` out of scope, `4` no required change, `5` unexpected commit. Stop on nonzero checks. After timeout or resolved input, repeat the identical command and state. For a new retry use a new ID, brief, spec and state.

### Sequential plans

```json
{
  "cwd": "/absolute/project",
  "steps": [{
    "step_id": "S1", "title": "Update parser", "provider": "standard",
    "brief": "Fix empty input handling without changing other results.",
    "allow": ["src/parser.py"], "verify_cmd": ["python3", "-m", "unittest"],
    "review": true, "review_provider": "review", "checkpoint": true
  }]
}
```

Preview `run --plan PLAN --state STATE --dry-run`; after approval omit `--dry-run`. `cwd` and each step's first five fields above are required. Optional: `thinking`, `mode`, `timeout` (540 seconds), `no_commit` (true), `require_change` (true for nonempty `allow`), `verify_cmd` (string or argv), `review` (requires `review_provider`) and `checkpoint`. Inspect commands before approval: the engine runs verification itself and rechecks files. Review permits one fix, re-verification and re-review. Resume with the identical plan/state; missing worker labels stop recovery rather than duplicating work. `--run-id` sets the run ID; `--notify-agent ID` sends a summary to an existing worker.

`run` ends with one `STATS:` line per step (worker time, tokens by model, approved retries, worker replacements (a fix or re-review handled by a different worker), review findings), and `run --json` returns the same values in `result.stats`. The text line leaves out unknown values and zero counts (`null` or `0` in JSON).

While a `run` step is being implemented, `steer --state STATE --message-file FILE` stops the worker, resumes the same session with the instruction, and lets the run continue to file check, verification and review; reviewers see the instruction too. Edits made so far stay, and the allowed paths, permissions, fix limit and step timeout do not change. It is available for `claude`, `codex`, `pi`, `agy`, `gemini` and generic workers configured with `resume_args` once they report a session ID in `run` (not `run-batch`, `run-parallel`, review or fix phases). A refusal says why and normally changes nothing; if the worker was already stopped and could not be resumed, the run output says so. `queued` means delivery is not confirmed yet; for a background run `steer` returns within about 2 seconds with a request ID, and `status` shows queued, delivered or refused.

### Parallel plans and integration

`run-parallel --plan PLAN --state STATE --dry-run` previews independent Git worktrees and setup commands. Each step requires `step_id`, `title`, `provider`, `brief` and **`allow`**. **`allow: []` = no edits allowed**, not unrestricted access. Checks detect changes; they are not a filesystem sandbox.

```json
{"cwd":"/absolute/project","max_parallel":2,"steps":[
  {"step_id":"A","title":"Docs","provider":"standard","brief":"Clarify setup.","allow":["README.md"]},
  {"step_id":"B","title":"Audit","provider":"review","brief":"Report issues only.","allow":[]}
]}
```

Optional step fields: `thinking`, `mode`, `timeout`, `setup_cmd`, `verify_cmd` (same string/argv rules and step timeout as `run`), `env`. Plan options: `max_parallel` (3), `branch_prefix` (`liteorche`), `worktree_root`. No `depends_on`. After a worker succeeds, the engine runs `verify_cmd` in that worktree (process-group cleanup, env overlay, secret masking), then rechecks files; a failed or timed-out verification fails only that step and keeps it out of `merge`. Verify results are saved in state and shown by `--dry-run`, `--json`, and the Python API (`verify_rc`, `verify_outcome`, `verify_output`). Resume never relaunches completed workers. After approval omit `--dry-run`; optional flags: `--run-id`, `--max-parallel`, `--timeout`. Resolve `NEEDS_INPUT` before resuming with the same state. Conflict prediction uses `git merge-tree` or changed-path overlap.

- `merge --state STATE` previews drift/conflicts; `--approve` applies, `--commit` also commits. Resolve drift, conflicts or a dirty main tree first.
- `clean --state STATE` previews removal of worktrees and branches; `--approve` applies. `--force` can discard unmerged or dirty work and requires separate explicit permission. Both commands accept repeatable `--step ID`.

### Watching workers

Run `python3 skills/orche-lite/scripts/orche_helper.py watch` (`python` on Windows) in a separate terminal. It refreshes every 2 seconds and shows each worker's profile, step, status, elapsed time and current tool with the file name only, never command text or prompts. Completed workers disappear after 5 minutes; failed and waiting ones stay. `stale` means the process supervising the worker is gone; stale workers stay listed. `--once`, or redirected output, prints one snapshot. It only reads records. Exit with Ctrl+C.

### Workers and permissions

- `inspect ID` shows status, context, idle seconds and pending requests (one line each: at most 300 characters of the command plus the path of a private file with the full request). For `live_permission` or `retry_with_approval`, confirm the exact scope first. Use `approve ID --attempt-id ATTEMPT --request-id REQUEST --decision allow|deny`. Codex retry allowance requires `--sandbox read-only|workspace-write` for one retry, not one command.
- `reply ID --expect STEP_ID --kind impl|review` validates the response. `cancel ID` stops a worker. `archive RUN_ID ID` releases a finished worker; `cleanup RUN_ID` skips non-idle workers.
- `peek FILE [--start 1] [--lines 200]` returns numbered UTF-8 text. `ask --run-id RUN_ID --provider PROFILE --question TEXT` accepts `@file`, `--cwd`, `--thinking`, `--timeout` (180 seconds). It requests `file:line` evidence and an `Unverified:` line.
- `debate --run-id RUN_ID --participants PROFILE1,PROFILE2[,PROFILE3] --question TEXT` accepts `@file`, `--cwd`, `--thinking`, `--timeout` (one shared timeout, 180 seconds default). All participants run read-only in parallel for two rounds. Round 1 answers independently; round 2 receives the other answers anonymously as A/B/C (reusing the round-1 session when possible, otherwise a fresh run with the question, own round-1 answer and anonymous answers). Each round needs 2 successes; timeout or interruption cancels and cleans up all workers. Results contain `rounds` answers by label and a separate `labels` map from label to profile; there is no automatic judge, vote or summary. Identity hiding is best-effort: prompts forbid revealing identities and participant names, providers and models are substituted before forwarding, but complete anonymity cannot be guaranteed.
- Low-level: `launch --run-id RUN_ID --title TITLE --provider PROFILE --brief-file FILE`, `send ID --brief-file FILE`, `wait ID [--timeout 540]`, `snapshot FILE`, `check-files --snapshot FILE --allow PATH... [--require-change] [--no-commit]`. See each command's `--help` for options.

### JSON output

Add `--json` to `status`, `steer`, `ask`, `debate`, `run`, `run-parallel`, `merge`, `clean`, `inspect`, `wait`, `approve`, `reply` or `cancel`. stdout is always exactly one JSON object (plus newline); progress and errors for humans go to stderr. Exit codes match the text commands (`0` success, `1` failed/input needed, `2` invalid request, `3` unexpected changed path, `4` required change missing, `5` unexpected commit, `124` timeout). The envelope has `schema_version` (1), `ok`, `command`, `exit_code`, `result` and `error` (`null` or `{code, message}`).

```bash
python3 "$H" inspect "$ID" --json
# {"schema_version": 1, "ok": true, "command": "inspect", "exit_code": 0,
#  "result": {"worker_id": "w...", "status": "COMPLETED", ...}, "error": null}
```

JSON results are not truncated at 3 KB. Secret values from step environments and the API `env` overlay, including those saved with a worker by earlier calls, are redacted in JSON/API results, error messages and `--json` stderr, before any shortening; identifiers and paths are left intact. State, event and launch files keep the original data, and output without `--json` is not additionally redacted. Values are masked in literal, JSON and repr form (any nesting depth, quote style or line-break spelling) by comparing literal, decoded and backslash-free views; secrets shorter than 4 characters after outer line breaks and surrounding whitespace are removed are not masked, secrets that shrink below 4 characters in a normalized view are matched only literally, and values a worker transforms otherwise (for example base64, encryption, splitting) cannot be recognized. When a run stops for input but the request is already answered or closed, `error.code` is `approval_submitted` or `approval_unavailable` instead of `waiting_for_approval`.

### Code mode

When several calls chain together, or long results need comparing or filtering, run the `--json` commands from one short script: independent calls run concurrently, raw output goes to files outside the tree and only the needed lines are printed. A single command needs no script. This example launches two read-only workers, then one worker that edits `src/parser.py`, so get approval first.

```python
import json
import re
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

H = Path.home() / ".agents/skills/orche-lite/scripts/orche_helper.py"
out = Path(tempfile.mkdtemp())  # outside the worktree
questions = ["Which file parses user input?", "Which tests cover input parsing?"]
run_ids = [f"ask-{uuid.uuid4().hex[:8]}" for _ in questions]
print("run ids:", run_ids, "raw output:", out)  # record before calling


def ask(run_id, question):
    raw = out / f"{run_id}.json"
    with raw.open("wb") as f:
        code = subprocess.run(
            [sys.executable, str(H), "ask", "--run-id", run_id, "--provider", "codex",
             "--cwd", ".", "--question", question, "--json"], stdout=f).returncode
    try:
        data = json.loads(raw.read_text(encoding="utf-8"))
    except ValueError:
        data = {}
    return run_id, code, data


with ThreadPoolExecutor() as pool:
    replies = list(pool.map(ask, run_ids, questions))

failed, findings = False, []
for run_id, code, data in replies:
    result = data.get("result") or {}
    if code or not data.get("ok") or data.get("exit_code") != 0:
        failed = True
        print("failed:", run_id, result.get("worker_id"), (data.get("error") or {}).get("code"), code)
        continue
    lines = [line for line in result.get("reply", "").splitlines()
             if re.search(r":\d+|^Unverified:", line)]
    print(run_id, *lines[:5], sep="\n")
    findings += lines[:5]
if failed:
    sys.exit(1)

plan, state = out / "plan.json", out / "state.json"
run_id = f"run-{uuid.uuid4().hex[:8]}"
brief = "Fix empty input handling without changing other results. Findings:\n" + "\n".join(findings)
plan.write_text(json.dumps({"cwd": str(Path.cwd()), "steps": [{
    "step_id": "S1", "title": "Update parser", "provider": "codex",
    "brief": brief, "allow": ["src/parser.py"]}]}), encoding="utf-8")
print("run id:", run_id, "state:", state)  # record before calling
raw = out / f"{run_id}.json"
with raw.open("wb") as f:
    code = subprocess.run(
        [sys.executable, str(H), "run", "--plan", str(plan), "--state", str(state),
         "--run-id", run_id, "--json"], stdout=f).returncode
try:
    data = json.loads(raw.read_text(encoding="utf-8"))
except ValueError:
    data = {}
result = data.get("result") or {}
if code or not data.get("ok") or data.get("exit_code") != 0 or result.get("status") != "completed":
    workers = [step.get("agent_id") for step in result.get("steps") or []]
    print("stopped:", run_id, workers, result.get("status"), "state:", state)
    sys.exit(1)
print("completed:", run_id)
```

### Python API

`import liteorche` exposes `ask`, `debate`, `run`, `run_parallel`, `wait`, `inspect`, `reply`, `approve`, `cancel`, `merge` and `clean`. `debate(question, participants, ...)` accepts 2–3 profile or provider strings and returns the same two-round result as the CLI (`rounds` with anonymous label answers and a separate `labels` map); it enforces read-only mode for every participant and rejects unsupported providers before launching. Each call returns the same dict as the matching `--json` command's `result` and raises `LiteOrcheError` (or a subclass) on failure with `code`, `message`, `exit_code` and `result`. `run`/`run_parallel` accept a plan path or dict plus a state path; `ask` generates and returns `run_id` when omitted; all calls accept `home` and `env` (and `ask` accepts `cwd`) for explicit isolation without changing global state, and path arguments accept `str` or `Path`. `env` is merged over the current environment at execution time for locating state and profiles (`LITEORCHE_HOME`, or `HOME`/`USERPROFILE` for the default location), provider lookup by `PATH` in both parent and supervisor, and worker/verify/setup commands, without mutating `os.environ` (the engine's own Git checks always use the current process environment); launch records store only the passed overlay values, and an explicit `home` wins over both and is passed to children as `LITEORCHE_HOME`. A relative `home` or `LITEORCHE_HOME` in `env` is resolved against the caller's current directory; `env` names and values must be strings. The API is safe to call from threads for different workers.

A skill install does not put the package on Python's import path: add the installed `skills/orche-lite/scripts` folder to `sys.path` (first lines below) or `PYTHONPATH`, or install it with `pip install .` from a repository checkout.

```python
import sys
from pathlib import Path

# Not needed after `pip install .`
sys.path.insert(0, str(Path.home() / ".agents/skills/orche-lite/scripts"))

import liteorche
from liteorche.api import LiteOrcheError

try:
    result = liteorche.ask("Where is the CLI entry point?", provider="codex",
                           cwd=".")  # the repository to inspect
except LiteOrcheError as exc:
    if exc.code == "waiting_for_approval":
        pending = exc.result["pending"]
        liteorche.approve(pending["worker_id"], pending["attempt_id"],
                          pending["request_id"], "deny")
        liteorche.wait(pending["worker_id"])
        result = liteorche.reply(pending["worker_id"])
    else:
        raise
print(result["reply"])
```

## Generic Providers

Add another headless CLI with configuration only, under `providers` in the user-global `~/.liteorche/profiles.json`. Project-local `.liteorche.json` cannot define or change providers, nor set `model` or `thinking` for profiles that use one.

| Field | Meaning |
|---|---|
| `command` | Required argv list (never a shell string). The prompt is always sent on stdin. |
| `write_args` | Required argv list for runs that may edit. |
| `read_only_args` | Without it, `ask`, `debate`, review and `doctor --smoke` are refused. |
| `model_args`, `thinking_args` | Added when a model or thinking level is set, using `{model}` / `{thinking}`. |
| `resume_args` | Uses `{session_id}`. Without it, resume is unsupported. jsonl only. |
| `format` | `text` (stdout is the reply, exit code decides) or `jsonl`. |
| `events` | jsonl rules; the first match wins. |

Arguments are ordered `command`, `model_args`, `thinking_args`, `resume_args`, `read_only_args` or `write_args`, then profile `args`. Permission flags follow `resume_args` so that resuming cannot override them.

Each rule has `match` (key or dotted key to exact value), `emit`, and `fields` (normalized name to dotted path):

| `emit` | `fields` | Extra |
|---|---|---|
| `SESSION_STARTED` | `session_id` | |
| `MESSAGE` | `text` | |
| `TOOL_CALL` | `tool_name`, `tool_input`, `tool_use_id` | |
| `USAGE` | `input_tokens`, `output_tokens`, `cached_tokens`, `reasoning_tokens`, `total_tokens`, `cost_usd` | `"sum": true` adds up per-step values; `"cumulative": true` marks session-wide totals, so a resume records only the increase (not both) |
| `COMPLETED` (required) | `result` (final text), `error` | `success`: keys that must all match, else the run fails |
| `ERROR` | `message` | always fails the run |

Limits: no expressions, regex rules or code; no live or retry approval; profiles using a generic provider cannot have `args` in read-only runs. Read-only protection is only as strong as the CLI's own flags.

DeepSeek Harness (`dsh`):

```json
{
  "providers": {
    "dsh": {
      "command": ["dsh", "--profile", "headless"],
      "model_args": ["--patch", "{model}"],
      "write_args": ["--json", "--permission-mode", "workspace-write", "--approval-policy", "never"],
      "read_only_args": ["--json", "--permission-mode", "read-only", "--approval-policy", "never"],
      "resume_args": ["--session-id", "{session_id}"],
      "format": "jsonl",
      "events": [
        {"match": {"type": "session"}, "emit": "SESSION_STARTED", "fields": {"session_id": "sessionId"}},
        {"match": {"type": "text"}, "emit": "MESSAGE", "fields": {"text": "text"}},
        {"match": {"type": "tool_call"}, "emit": "TOOL_CALL",
         "fields": {"tool_name": "tool", "tool_input": "input", "tool_use_id": "callId"}},
        {"match": {"type": "status", "phase": "step_end"}, "emit": "USAGE", "sum": true,
         "fields": {"input_tokens": "usage.inputTokens", "output_tokens": "usage.outputTokens",
                    "cached_tokens": "usage.cacheReadTokens", "reasoning_tokens": "usage.reasoningTokens",
                    "total_tokens": "usage.totalTokens"}},
        {"match": {"type": "final"}, "emit": "COMPLETED", "success": {"reason.kind": "completed"},
         "fields": {"result": "text", "error": "reason.error.message"}},
        {"match": {"type": "error"}, "emit": "ERROR", "fields": {"message": "message"}}
      ]
    }
  },
  "profiles": {"deepseek": {"provider": "dsh"}}
}
```

For a custom model, set the profile's `model` to the absolute path of a `dsh` patch file kept outside any repository: a patch can change what `dsh` is allowed to do.

## Folder Structure

- `skills/orche-lite/SKILL.md` — The orchestration skill instructions
- `skills/orche-lite/reference.md` — Detail the skill reads only when needed
- `skills/orche-lite/scripts/orche_helper.py` — Standalone Orche-lite CLI entry point (backed by `skills/orche-lite/scripts/liteorche/`)
- `tests/` — Standard-library unit test suite (`python3 -m unittest discover -s tests -v`)
- `skills/orche-lite/agents/openai.yaml` — Manual-only policy metadata for Codex
- `skills/handoff-lite/SKILL.md` — Session wrap-up & history handoff skill
- `skills/handoff-lite/agents/openai.yaml` — Manual-only policy metadata for Codex
- `templates/PLAN.md` — Step-by-step execution spec template
- `templates/BOARD.md` — Compact live progress board (<= 20 lines)
- `templates/NOTES.md` — Optional scratchpad for blockers and review notes

## History

Version 0.4.0 introduced the Orche-lite name and the `/orche-lite` and `/handoff-lite` skill commands. The earlier Paseo-based edition remains available at [v0.2.1](https://github.com/SlopSpitBoy/Orche-lite/tree/v0.2.1).
