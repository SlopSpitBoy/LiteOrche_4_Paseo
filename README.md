# Orche-lite

Coordinate coding agents from your current AI app — no MCP server or daemon required. Let one model implement a change, run independent verification outside the model, and have another model family review it.

Orche-lite works directly with Claude Code, Codex, Pi, Gemini CLI, and Antigravity (`agy`). **Use another CLI?** [Connect it through configuration](#generic-providers) if it accepts prompts on standard input and returns text or JSON Lines.

```bash
npx skills add SlopSpitBoy/Orche-lite
```

**First time? Let your AI set it up.** After installing, open your project in your coding app, invoke `orche-lite` (`/orche-lite` in Claude Code / Antigravity, `$orche-lite` in Codex), and ask:

> Set up Orche-lite only. Check which coding tools are available, explain the permission choices, and ask before saving anything. Then check the setup and tell me what's ready. Don't start a task or send test requests to providers.

- **`/orche-lite`** runs planned steps end-to-end: investigate, implement, verify, cross-review, and clean up.
- **`/handoff-lite`** records progress and open questions so the next session can pick up cleanly.

Pure Python 3.9+ standard library. Zero external Python dependencies.

[Quick setup](#quick-setup) · [Usage](#usage) · [Provider support](#provider-support) · [Helper commands](#helper-commands) · [Download ZIP](https://github.com/SlopSpitBoy/Orche-lite/releases/latest)

## Why This Exists

Use Orche-lite for multi-step or high-risk coding tasks where keeping your main session clean and verifying changes independently matters. For tiny edits, working directly is faster and cheaper.

- **Protect your main AI's context & quota:** Fresh workers read only their step and listed files, returning short summaries (helper output capped at 3 KB) while keeping raw logs outside the worktree.
- **Cross-family code review:** Implement with one provider/model and review with another under a single coordinator.
- **Independent verification & scope checks:** The engine runs `verify_cmd` itself and checks changed paths against `allow`. In parallel worktrees, a failed verification keeps that step out of `merge`.
- **Autonomous by default, safe on irreversible actions:** Runs implement → verify → cross-review → fix (`fix_cycles`, default 2) end-to-end without nagging (`--confirm` pauses per step). Commits, pushes, merges, and worktree deletion always require explicit approval.
- **Zero MCP overhead:** A single Python helper launches and supervises provider CLIs directly only when invoked.

## Provider Support

| Provider | Resume | Live approval | Retry approval | Usage stream | Notes |
| --- | --- | --- | --- | --- | --- |
| `claude` | Yes | Yes | Yes | Yes | Prompt over stdin; command-scope approval; built-in 5h/weekly quota reading |
| `codex` | Yes | No | Yes | Yes | Sandbox-scope approval via `--sandbox` on retry; built-in local 5h/weekly quota reading |
| `pi` | Yes | No | No | Yes | Print-mode JSON; prompt over stdin |
| `gemini` | Yes | No | No | Yes | Adapter follows the documented stream-json contract (not measured against a local CLI) |
| `agy` | Yes | No | No | Yes | Antigravity CLI 1.6.4 stream-json (`--print`, `--mode auto` for impl, `--mode plan` best-effort read-only) |
| [Generic CLI](#generic-providers) | Optional | No | No | Optional | Configure `resume_args` and usage event mapping in `~/.liteorche/profiles.json` |

`ask`, `debate`, and `review` enforce read-only mode for `claude`, `codex`, and `pi`. `agy` read-only sessions use `--mode plan` (best effort: your own `agy` allow rules can still apply). `gemini` cannot enforce read-only mode and is blocked for read-only sessions (`ask`, `debate`, `review`, `doctor --smoke`). Unless `agy` runs in `auto` mode, denied commands fail the worker — use `verify_cmd` for checks.

## Quick Setup

1. **Install both skills (`orche-lite` + `handoff-lite`):**
   ```bash
   npx skills add SlopSpitBoy/Orche-lite
   ```
   Or copy `skills/orche-lite/` and `skills/handoff-lite/` from the [latest ZIP](https://github.com/SlopSpitBoy/Orche-lite/releases/latest) into `~/.agents/skills/` (Claude Code: also symlink into `~/.claude/skills/`). Optional packaged CLI from a repo checkout: `pip install .` (`orche` / `liteorche`).

2. **Finish setup with your AI** using the [first-time prompt above](#orche-lite). It finds your CLIs, proposes profiles, asks for permissions once, confirms the defaults (`fix_cycles: 2`, `debate_rounds: 2`, the `workflow/` files) and runs `doctor`. Or run manually:
   ```bash
   H="$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"
   python3 "$H" init --dry-run
   python3 "$H" init --permissions auto   # ask | auto (recommended) | bypass
   python3 "$H" init --workflow --fix-cycles 2 --debate-rounds 2
   python3 "$H" doctor
   ```
   *(Windows PowerShell: use `$H = "$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"` and `python`.)*

   - **Desktop app note (Codex):** Invoke skills with `$orche-lite`. Because the default Codex workspace sandbox blocks writes to `~/.liteorche` and external CLI config directories, grant write access or use Full Access when coordinating external CLIs.
   - **Permissions:** Chosen once during `init` and reused silently. `ask`/`debate`/review always stay read-only. `doctor` checks PATH, profiles, and local auth hints without spending tokens; `doctor --smoke --profile NAME` sends one short read-only test request.

<details>
<summary>Customizing profiles &amp; optional external usage probes</summary>

Profiles live in `~/.liteorche/profiles.json` (overridable via `LITEORCHE_HOME`). Project-local `.liteorche.json` only allows safe scalar overrides (`model`, `thinking`, `description`, `notes`, `timeout`, `default`, `profile`) and rejects executables, args, env, hooks, permission modes, or `usage_probes`.

```json
{
  "default": "standard",
  "profiles": {
    "standard": {"provider": "claude", "model": "sonnet", "thinking": "medium", "description": "Standard implementation"},
    "review": {"provider": "codex", "model": "gpt-5", "thinking": "medium", "description": "Cross-family review"}
  },
  "usage_probes": [
    {"name": "agy-quota", "provider": "agy", "argv": ["/path/to/your/probe", "--json"]}
  ]
}
```
Each `usage_probes` entry is an argv list (never a shell string) returning `{"provider": "...", "remaining_percent": <number|null>, "reset_at": <string|null>, "label": <string|null>}`. 
Codex and Claude 5h/weekly limits need no probe: Codex from local session telemetry, Claude read-only from the local Claude login, sent only to Anthropic and never stored. A working probe for either provider replaces the built-in reading. `agy` and other providers need a probe if you want quota limits.

To cap spend, set `settings.budget` in the same file (user-global only):

```json
{"settings": {"budget": {"check_interval_minutes": 10, "providers": {
  "claude": {"5h": {"usd": 5}, "7d": {"tokens": 2000000}}}}}}
```

Windows are `5h`, `24h` and `7d`; `tokens` counts input plus output. The budget is based on the local ledger, so it is not an exact cap. `run` stops before starting the next step; `run-parallel` only warns.

</details>

## Usage

Invoke the skill and say what you want in plain language. Your coordinator writes the steps in `workflow/PLAN.md` if there is no plan yet.

- **Plain request (default — runs end-to-end without pausing between steps):**
  ```
  /orche-lite Fix the empty-input crash in the parser and have another model review it.
  ```
- **Optional shortcut flags** to pause between steps or stop at a quota percentage:
  ```
  /orche-lite --confirm
  /orche-lite --max-usage 85
  ```

Other things you can just say: "do these in parallel", "have two models debate this", "change direction: keep the old format" while work runs, or "keep reviewing and fixing until it passes" (sequential runs, at most 5 rounds). `--timeout <sec>` is also accepted.

Wrap up a session with:
```
/handoff-lite
```
*(Codex starts skills with `$`: `$orche-lite` and `$handoff-lite`.)*

## Helper Commands

- `init` — detect CLIs, create `~/.liteorche/profiles.json`, and save worker permissions and defaults (`--dry-run`, `--workflow`, `--permissions ask|auto|bypass`, `--fix-cycles 1-5`, `--debate-rounds 1-3`); `--workflow` adds `PLAN.md` (spec), `BOARD.md` (live status), `NOTES.md` (current investigation, no to-dos), `BACKLOG.md` (follow-ups), `DEAD_ENDS.md` (permanent constraints) and `history/` under `workflow/`
- `doctor` — check PATH, profiles, and local auth hints without model calls (`--smoke --profile NAME` for a read-only test)
- `profiles` — list merged profiles
- `usage [--since-hours N]` — summarize the local token/cost ledger, built-in Codex and Claude quota, and user-global `usage_probes`
- `run` / `run-parallel` / `run-batch` — execute sequential plans, isolated Git worktree parallel plans, or 1–3 worker batches (`--dry-run`, `--detach`)
- `status` / `watch` — check detached run progress (`--state`, `--wait`, `--json`) or watch live workers in another terminal (`--once`)
- `merge` / `clean` — approval-gated worktree integration and cleanup (`--approve`, `--commit`, `--force`, `--step`)
- `approve` / `steer` — answer permission requests or redirect a running `run` step without restarting
- `ask` / `debate` — read-only investigation (1 worker) or anonymous debate (2–3 workers, `debate_rounds`, default 2)
- `inspect` / `reply` / `cancel` / `peek` / `archive` / `cleanup` / `run-id` — worker control and bounded file inspection

<details>
<summary>Background runs, plan formats, watching, permissions &amp; JSON output</summary>

### Background runs

`run`, `run-parallel`, and `run-batch` accept `--detach` (`-d`): validates the plan, starts in the background, and returns the state/log paths. Keep `--state` outside the worktree. `status --state STATE --wait 270` returns as soon as action is needed; stopping `status` never stops the run. Experimental (macOS): `--wake` returns early on input.

### Sequential plans

```json
{
  "cwd": "/absolute/project",
  "steps": [{
    "step_id": "S1", "title": "Update parser", "provider": "standard",
    "brief": "Fix empty input handling without changing other results.",
    "allow": ["src/parser.py"], "verify_cmd": ["python3", "-m", "unittest"],
    "review": true, "review_provider": "review"
  }]
}
```
The engine runs `verify_cmd` itself, rechecks `allow`, runs optional cross-review with fix and re-review up to `fix_cycles` times (saved setting, default 2; a plan's `fix_cycles` of 1–5 overrides it), and prints a `STATS:` summary per step. A plan's `max_usage` stops before a step once that quota percentage is used. `steer --state STATE --message-file FILE` redirects an active `run` implementation worker without widening `allow` or permissions.

### Parallel plans and integration

```json
{"cwd":"/absolute/project","max_parallel":2,"steps":[
  {"step_id":"A","title":"Docs","provider":"standard","brief":"Clarify setup.","allow":["README.md"]},
  {"step_id":"B","title":"Audit","provider":"review","brief":"Report issues only.","allow":[]}
]}
```
Each step runs in its own Git worktree with optional `setup_cmd` and `verify_cmd`. `allow: []` means no edits allowed. A failed `verify_cmd` fails only that step and keeps it out of `merge`. Preview with `merge --state STATE` / `clean --state STATE`; apply only with `--approve`.

### Batch reference &amp; permissions

- `run-batch --run-id ID --spec SPEC --state STATE` runs 1–3 independent steps (`allow` lists exact editable paths). Exit codes: `0` pass, `1` fail/input, `2` invalid, `3` out-of-scope edit, `4` missing change, `5` unexpected commit, `124` timeout.
- `watch` refreshes every 2s (read-only; columns: task title, phase, branch/worktree, status, time, target/action; `-a` includes hidden workers and their IDs; `--once` for one snapshot).
- `approve ID --attempt-id A --request-id R --decision allow|deny` answers `live_permission` or `retry_with_approval` (Codex retry also accepts `--sandbox read-only|workspace-write`).
- Add `--json` to `status`, `steer`, `ask`, `debate`, `run`, `run-parallel`, `merge`, `clean`, `inspect`, `wait`, `approve`, `reply`, or `cancel` for a single JSON envelope (`schema_version`, `ok`, `command`, `exit_code`, `result`, `error`) with secret redaction.

</details>

### Code mode

Prefer built-in commands for single tasks. For multiple lookups or condensing long results, script `--json` calls outside the worktree and preview before execution:

```python
import json
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

H = Path.home() / ".agents/skills/orche-lite/scripts/orche_helper.py"
out = Path(tempfile.mkdtemp())  # outside the worktree
questions = ["Which file parses user input?", "Which tests cover input parsing?"]
helper = [sys.executable, str(H)]
for question in questions:
    lookup = "ask-" + uuid.uuid4().hex[:8]
    print(lookup, out)
    proc = subprocess.run(helper + ["ask", "--run-id", lookup, "--provider", "codex",
                          "--cwd", ".", "--question", question, "--json"], stdout=subprocess.PIPE)
    (out / f"{lookup}.json").write_bytes(proc.stdout)
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    res = data.get("result") or {}
    if proc.returncode or not data.get("ok") or data.get("exit_code") or res.get("pending") or res.get("approvals"):
        sys.exit(str(data or proc.returncode))
    for line in res["reply"].splitlines():
        if re.search(r":\d+|Unverified:", line):
            print(line)

plan, state = out / "plan.json", out / "state.json"
run_id = f"run-{uuid.uuid4().hex[:8]}"
brief = "Fix empty input handling without changing other results."
plan.write_text(json.dumps({"cwd": str(Path.cwd()), "steps": [{
    "step_id": "S1", "title": "Update parser", "provider": "codex",
    "brief": brief, "allow": ["src/parser.py"],
    "verify_cmd": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}]}), encoding="utf-8")
print("run id:", run_id, "state:", state)
subprocess.run(helper + ["run", "--plan", str(plan), "--state", str(state),
                         "--run-id", run_id, "--dry-run"], check=True)
```

### Python API

`import liteorche` exposes `ask`, `debate`, `run`, `run_parallel`, `wait`, `inspect`, `reply`, `approve`, `cancel`, `merge`, and `clean` (raising `LiteOrcheError` on failure; thread-safe across workers; supports isolated `home`/`env`).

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

Add any headless CLI under `providers` in user-global `~/.liteorche/profiles.json` (project-local `.liteorche.json` cannot define or modify providers).

<details>
<summary>Generic provider schema &amp; DeepSeek Harness (<code>dsh</code>) example</summary>

| Field | Meaning |
|---|---|
| `command` | Required argv list (prompt sent on stdin) |
| `write_args` | Required argv list for editable runs |
| `read_only_args` | Required for `ask`, `debate`, review, and `doctor --smoke` |
| `model_args`, `thinking_args`, `resume_args` | Optional templates using `{model}`, `{thinking}`, `{session_id}` |
| `format` | `text` or `jsonl` |
| `events` | jsonl rules (`match`, `emit`, `fields`): `SESSION_STARTED`, `MESSAGE`, `TOOL_CALL`, `USAGE` (`sum`/`cumulative`), `COMPLETED` (required, with `success`), `ERROR` |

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

</details>

## Folder Structure

- `skills/orche-lite/SKILL.md` — Orchestration skill instructions
- `skills/orche-lite/reference.md` — Detailed reference loaded on demand
- `skills/orche-lite/scripts/orche_helper.py` — Standalone CLI entry point (`liteorche/`)
- `skills/orche-lite/agents/openai.yaml` — Manual-only policy metadata for Codex
- `tests/` — Standard-library unit tests (`python3 -m unittest discover -s tests -v`)
