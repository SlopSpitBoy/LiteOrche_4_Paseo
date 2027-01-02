# Orche-lite guide

Detailed setup, commands and configuration. For a short introduction, see the [README](../README.md).

[Provider support](#provider-support) · [Quick setup](#quick-setup) · [Requirements and sign-in](#requirements-and-sign-in) · [Usage](#usage) · [Helper commands](#helper-commands) · [Generic providers](#generic-providers)

- **`/orche-lite`** runs planned steps end-to-end: investigate, implement, verify, cross-review, and clean up. While `/orche-lite` is active, all delegation—including read-only exploration, debates, implementation, and review—runs exclusively through `orche` CLI workers, not the host CLI's built-in subagents.
- **`/handoff-lite`** records progress and open questions so the next session can pick up cleanly. It also starts when you ask to wrap up in plain words (e.g. "세션 정리해줘").

Pure Python 3.9+ standard library. Zero external Python dependencies.

## Why This Exists

Use Orche-lite for multi-step or high-risk coding tasks where keeping your main session clean and verifying changes independently matters. For tiny edits, working directly is faster and cheaper.

- **Protect your main AI's context & quota:** Fresh workers read only their step and listed files, returning short summaries (helper output capped at 3 KB) while keeping raw logs outside the worktree.
- **Cross-family code review:** Implement with one provider/model and review with another under a single coordinator. With only one tool, the same AI reviews in a new conversation.
- **Independent verification & scope checks:** The engine runs `verify_cmd` itself and checks changed paths against `allow`. In parallel worktrees, a failed verification keeps that step out of `merge`.
- **Autonomous by default, safe on irreversible actions:** Runs implement → verify → cross-review → fix (`fix_cycles`, default 2) end-to-end without nagging (`--confirm` pauses per step). Your `Finish:` setting controls local Git actions. Pushes, forced conflict overwrites, irreversible resets, releases, publishing and version bumps always require explicit instructions.
- **Zero MCP overhead:** A single Python helper launches and supervises provider CLIs directly only when invoked.

## Provider Support

| Provider | Resume | Live approval | Retry approval | Usage stream | Notes |
| --- | --- | --- | --- | --- | --- |
| `claude` | Yes | Yes | Yes | Yes | Prompt over stdin; command-scope approval; built-in 5h/weekly quota reading |
| `codex` | Yes | No | Yes | Yes | Sandbox-scope approval via `--sandbox` on retry; built-in local 5h/weekly quota reading |
| `pi` | Yes | No | No | Yes | Print-mode JSON; prompt over stdin |
| `gemini` | Yes | No | No | Yes | Adapter follows the documented stream-json contract (not measured against a local CLI) |
| `agy` | Yes | No | No | Yes | Antigravity stream-json; best-effort read-only; built-in quota via `agy usage --json` |
| [Generic CLI](#generic-providers) | Optional | No | No | Optional | Includes Grok with built-in quota via local login or environment credentials; worker features depend on configuration |

`ask`, `debate`, and `review` enforce read-only mode for `claude`, `codex`, and `pi`. `agy` read-only sessions use `--mode plan` (best effort: your own `agy` allow rules can still apply). `gemini` cannot enforce read-only mode and is blocked for read-only sessions (`ask`, `debate`, `review`, `doctor --smoke`). Unless `agy` runs in `auto` mode, denied commands fail the worker — use `verify_cmd` for checks.

## Quick Setup

### Requirements and sign-in

You need Python 3.9+ and at least one supported tool. One is enough to start (the same AI reviews in a new conversation); two or more can cross-review each other.

| System | CLI requirement |
| --- | --- |
| macOS | A CLI on `PATH` comes first. Otherwise Orche-lite uses the CLI built into the Claude app (Claude Code) or the ChatGPT app in `/Applications` (Codex), if present. |
| Windows | A CLI on `PATH` comes first. Otherwise Orche-lite finds the highest Claude app CLI version across `%LOCALAPPDATA%\Claude-Data\claude_*\claude-code\<version>\<hash>\claude.exe` or the most recently modified ChatGPT (Codex) executable in `%LOCALAPPDATA%\OpenAI\Codex\bin\<hash>\codex.exe`. |
| Linux | Install the CLI separately. |

Antigravity always needs the separate `agy` CLI; the desktop app does not include it.

`orche login claude|codex|agy` runs the tool's official sign-in and then checks the result. If it cannot confirm the sign-in, it prints the command to run yourself in a terminal. `orche doctor` shows each tool's sign-in status and marks app-embedded CLIs. Without `pip install .`, use the helper script shown below in place of `orche`.

For an app's built-in CLI, the printed sign-in command includes the full executable path. In PowerShell, prefix a quoted executable path with `&`.

### Setup steps

1. **Install both skills (`orche-lite` + `handoff-lite`):**
   ```bash
   npx skills add SlopSpitBoy/Orche-lite
   ```
   Or copy `skills/orche-lite/` and `skills/handoff-lite/` from the [latest ZIP](https://github.com/SlopSpitBoy/Orche-lite/releases/latest) into `~/.agents/skills/` (Claude Code: also symlink into `~/.claude/skills/`). Optional packaged CLI from a repo checkout: `pip install .` (`orche` / `liteorche`).

2. **Finish setup in chat** by opening your project in your coding app and invoking `orche-lite` with this prompt: "Set up Orche-lite only. Find my coding tools and show the setup screens in my language (Korean or English) one at a time. Don't start a task or send test requests to providers." On first setup or a full restart, reply `Start` or `시작` to the welcome screen, then complete the [tool check](#first-setup-tool-check). The wizard checks each answer, remembers progress and returns one screen at a time. It scans built-in and extra terminal tools (`dsh`, `grok`, `opencode`, `copilot`, `aider`, `kimi`, `goose`, `qwen`, `amp`, `cline`, `vibe`), offers optional Pi steering after model selection if Pi is detected and the extension is missing and not declined, and prepares five project documents and a history directory. Choose permissions, parallel work, repeat settings, briefing mode (`show`, `confirm` or `off`) and six model pools: coordinator, light and heavy workers, light and heavy reviewers, and simple explorer. The wizard scans once, suggests up to two model makers per role, and offers other models under View all. Existing worker and reviewer pools seed both tiers. The coordinator assigns implementation by difficulty and review independently by risk, preferring a different model maker for review. Your AI checks the result.

   **Full access (`bypass`) is recommended to avoid blocked work and Codex sandbox errors. Workers can delete files or change your system without confirmation.** Choose `auto` or `ask` for tighter controls where supported.

   To resume, continue in the same project. You can ask to change individual settings or start over. For manual model entry, use a unique scanned name or `provider:model`.

   Optional helper commands for the same flow:
   ```bash
   H="$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"
   python3 "$H" setup
   python3 "$H" setup --answer Start
   ```
   *(Windows PowerShell: use `$H = "$HOME/.agents/skills/orche-lite/scripts/orche_helper.py"` and `python`.)*

   <a id="first-setup-tool-check"></a>**First setup tool check:** For each installed but signed-out Claude Code, Codex or `agy`, setup offers to sign in or skip it for now. Then it depends on how many tools are ready:

   | Ready tools | What happens |
   | --- | --- |
   | 0 | Choose Claude Code, Codex CLI or `agy` to install, or install later yourself and resume setup. |
   | 1 | Start with that tool, or add another. |
   | 2 or more | Setup continues. |

   Before installing, setup shows the exact official command and your AI runs it only after you agree.

   **Adding an AI later:** Run `orche setup add-ai` (or say "AI 추가해줘" / "add an AI") to install one of the tools above that you don't have yet. Your existing roles stay as they are; use `orche setup change` to give the new tool a role. For a tool you skipped at sign-in, run `orche login TOOL` and then `orche setup change`.

   - **Desktop app note (Codex):** Invoke skills with `$orche-lite`. Because the default Codex workspace sandbox blocks writes to `~/.liteorche` and external CLI config directories, grant write access or use Full Access when coordinating external CLIs.
   - **Finish** (`orche setup 1-2`): `ask` waits for approval. `merge` automatically previews and applies clean, conflict-free parallel changes and cleans up finished worktrees. `commit` also commits only task changes after verification and review pass. `local` also merges a conflict-free local branch and removes the finished branch.
   - **Permissions:** Chosen during first setup and reused silently unless you change permissions or explicitly start setup over. `ask`/`debate`/review enforce read-only mode where supported (`agy` is best effort; `gemini` is blocked). `doctor` checks CLI location, sign-in status, profiles and local auth hints without spending tokens; `doctor --smoke --profile NAME` sends one short read-only test request.

<details>
<summary>Customizing profiles &amp; optional external usage probes</summary>

Profiles live in `~/.liteorche/profiles.json` (overridable via `LITEORCHE_HOME`). Project-local `.liteorche.json` only allows safe scalar overrides (`model`, `thinking`, `description`, `notes`, `timeout`, `default`, `profile`) and rejects executables, args, env, hooks, permission modes, or `usage_probes`.

```json
{
  "default": "standard",
  "profiles": {
    "standard": {"provider": "claude", "model": "<implementation-model>", "thinking": "medium", "description": "Standard implementation"},
    "review": {"provider": "codex", "model": "<review-model>", "thinking": "medium", "description": "Cross-family review"}
  },
  "usage_probes": [
    {"name": "custom-quota", "provider": "custom", "argv": ["/path/to/your/probe", "--json"]}
  ]
}
```
Replace model placeholders with names from `orche models`. For other providers, `usage_probes` runs an argument list (never a shell string) returning `{"provider": "...", "remaining_percent": <number|null>, "reset_at": <string|null>, "label": <string|null>}`. Instead of a percentage alone, a probe may return credits (`credits_remaining`, `credits_total`, `unit`) or a pure balance (`balance`, `currency`, `unit`, `is_available`). A working probe for Codex or Claude replaces its built-in reading for that account. Add `"profile": "<profile-name>"` to a probe to bind it to that profile's account (this also works for generic providers), and `"account_label"` to name it.

A profile may also set `"account_label"` (one line, up to 40 characters) to choose the name `orche usage` shows for its account. With multiple accounts for a provider, terminal titles use `account_label`, then masked email, then `Account N`. Piped output uses labels or account keys, never login emails.

Claude combines matching logins before checking usage. With multiple Claude sources, it checks Anthropic's `/api/oauth/profile` for missing local account IDs. A single login skips this request.

For a second account, point a profile at its own login folder:

```json
{"profiles": {"work": {"provider": "codex", "env": {"CODEX_HOME": "/path/to/second/codex-home"}, "account_label": "Work"}}}
```

To cap spend, set `settings.budget` in the same file (user-global only):

```json
{"settings": {"budget": {"check_interval_minutes": 10, "providers": {
  "claude": {"5h": {"usd": 5}, "7d": {"tokens": 2000000}}}}}}
```

Windows are `5h`, `24h` and `7d`; `tokens` counts input plus output. The budget is based on the local ledger, so it is not an exact cap. A reached budget blocks `ask`, `debate`, `run-batch`, `run` and `run-parallel` (including checks before reviews and fixes).

</details>

## Usage

Invoke the skill and say what you want in plain language. Your coordinator writes the steps in `workflow/PLAN.md` (or `workflow/branches/<slug>/PLAN.md` on a branch) if there is no plan yet. With `Briefing: confirm`, you approve the [initial plan](../skills/orche-lite/reference.md#pre-task-briefing) and get a short approval request for added work, not for listed steps, automatic fixes, re-reviews or resumes.

- **Plain request (default — no pauses between planned steps):**
  ```
  /orche-lite Fix the empty-input crash in the parser and have another model review it.
  ```
- **Optional shortcut flags** to pause between steps or stop at a quota percentage:
  ```
  /orche-lite --confirm
  /orche-lite --max-usage 85
  ```

Other things you can just say: "do these in parallel", "have two models debate this", "change direction: keep the old format" while work runs, or "keep reviewing and fixing until it passes". `--timeout <sec>` is also accepted.

Use `/orche-lite help` to see the guide again. The main coordinator saves progress once when the entire orchestration succeeds, not after individual steps, retries, failures, or while awaiting approval. This updates only the active workbench's `BOARD.md`, without cleanup or Git changes. Long conversations prompt a question first while work remains.

Request a snapshot anytime, even mid-task or after solo work. Say "세션 정리해줘" or "Wrap up this session", or type:
```
/handoff-lite
```
*(Codex starts skills with `$`: `$orche-lite` and `$handoff-lite`.)*

### Usage limits

`orche usage` reads quota for Codex (local session data), Claude (local login, sent only to Anthropic), Antigravity (`agy usage --json`), Grok (local login or environment credentials), CodeBuddy credits and the official DeepSeek balance for `dsh`.

- **CodeBuddy:** read-only from its auth file in the OS application-data folder (override with `CODEBUDDY_AUTH_STORE` or `CODEBUDDY_AUTH_FILE_PATH`). The token goes only to official CodeBuddy/WorkBuddy hosts. No Paseo required.
- **DeepSeek:** `DEEPSEEK_API_KEY` from the environment, global profile `env` or `$DSH_HOME/.env`, sent to `GET https://api.deepseek.com/user/balance`. Work stops only when the balance is `<= 0` or unavailable. `dsh` profiles using other providers (such as `fireworks`) are not blocked by it.

`orche usage` shows what is `left` by default; `--used` shows what is spent and `--remaining` switches back for one call. Save the choice with `orche set --usage-display remaining|used` (`settings.usage_display`). Terminal and piped output label percentages `left` or `used`.

Extra accounts are found automatically and read-only from the `CODEX_HOME`, `CLAUDE_CONFIG_DIR` and `GROK_HOME` folders of your global profiles and, when you have a Pi profile, from Pi's `openai-codex` and `anthropic` OAuth logins (tokens are sent only to their provider and never refreshed). Limit checks apply per account: one account at 90% does not stop work on another that has quota left, and a Pi profile using one of those logins is held to that account's limits.

Other providers can use `usage_probes` or an optional local spending cap. [How limits work](../skills/orche-lite/reference.md#usage-limits).

## Helper Commands

- `setup` — start or redisplay one question; `setup --answer TEXT` checks one answer and returns the next screen. `setup restart` starts over, `setup change` changes individual settings, and `setup cancel` discards pending answers.
- `wizard help` — show the guide without changing progress. Other `wizard STEP` commands preview individual screens outside an active setup.
- `set` — save specific settings or model pools outside an active setup. For guided changes use `setup change`.
- `init -n` — preview detected built-in and extra CLIs. `init` saves profiles and defaults (`--permissions ask|auto|bypass`, `--fix-cycles N|until-pass`, `--debate-rounds N|until-agreed` (N is any positive integer), `--parallel auto|prefer|ask|off`). Use `--add-cli NAME` to add a tool without changing the default.
- `init --workflow` — create `PLAN.md`, `BOARD.md`, `NOTES.md`, `BACKLOG.md`, `DEAD_ENDS.md` and `history/` under `workflow/`.
- `models` — list every detected CLI with its scanned models or `unavailable (reason)`. Scans run in parallel without sending prompts.
- `doctor` — check CLI location, sign-in status, profiles and local auth hints without model calls (`--smoke --profile NAME` for a read-only test)
- `login claude|codex|agy` — sign in with the tool's official CLI
- Optional guard hooks prevent Claude Code, Codex, Antigravity and Pi from starting other agents outside Orche-lite during an active session. Check `orche hooks status`. Use `orche hooks install --harness NAME` or `orche hooks remove --harness NAME` with `claude`, `codex`, `agy` or `pi`. Send `/orche-lite --off` to turn the guard off for this session. For direct `orche hooks install`, the coordinator must display the matching-language `NOTICE:` line verbatim.
- Setup step 4-8 offers to install or update missing or outdated guards for detected tools. Skip silences future prompts. Revisit with `orche setup 4-8`. When `orche profiles` shows `HINT: Guard hooks: ask with orche setup 4-8`, run `orche setup 4-8` before briefing, display the output verbatim and stop until the next user turn.
- Codex hooks need one-time manual approval. The ChatGPT desktop app chat window cannot open `/hooks`. Run `codex` in a terminal (PowerShell or macOS Terminal) and enter `/hooks` once to approve.
- `profiles` — list merged profiles. For coordinators in Pi or with a saved Pi profile and Pi detected, hints flag missing or outdated Pi steering. Your AI asks once per session about installation after work or immediately after saving a Pi profile. Declining stops future prompts. Your AI updates outdated copies without asking and never overwrites local edits. Workers receive no hints.
- `usage [--since-hours N] [--lang ko|en] [--remaining|--used]` — summarize the local token/cost ledger, built-in quota, credits and balances, and user-global `usage_probes` (a terminal shows bars; piped output stays plain text)
- `run` / `run-parallel` (`--dry-run`, `--detach`) and `run-batch` (`--detach`) — execute sequential plans, isolated Git worktree parallel plans, or 1–3 worker batches
- `status` / `watch` — check detached run progress (`--state`, `--wait`, `--json`) or watch live workers and their short model names in another terminal (`--once`)
- `bug-report ID` — [preview an internal error report](../skills/orche-lite/reference.md#short-cli-forms) and the GitHub account that would post it. Nothing is sent without your approval of that preview.
- `merge` / `clean` — approval-gated worktree integration and cleanup (`--approve`, `--commit`, `--force`, `--step`)
- `approve` / `steer` — answer permission requests or redirect a running worker without restarting (implementation, fix, review and child workers; `ask`, `debate`, `run-batch`). Tools without resume get the instruction as a follow-up after finishing; `--replace` stops the worker and restarts from its files. Undelivered instructions hold later steps and are reported
- `ask` / `debate` — read-only investigation (1 worker) or anonymous debate (2–3 workers, `debate_rounds`, default 2)
- `inspect` / `reply` / `cancel` / `peek` / `archive` / `cleanup` / `run-id` — worker control and bounded file inspection

<details>
<summary>Background runs, plan formats, watching, permissions &amp; JSON output</summary>

### Background runs

`run`, `run-parallel`, and `run-batch` accept `--detach` (`-d`): validates the plan, starts in the background, and returns the state/log paths. Keep `--state` outside the worktree. `status --state STATE --wait 270` returns as soon as action is needed; stopping `status` never stops the run. After your AI installs or updates Pi steering (`orche init --pi-wake install`), enter `/reload` or open a new session. A steering message lets `--wake` return immediately without storing message text. It also returns control to Pi during any running bash command, which continues in the background. Without the extension, `--wake` uses experimental input detection.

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
The engine runs `verify_cmd` itself, rechecks `allow`, runs optional cross-review with fix and re-review up to `fix_cycles` times (saved setting, default 2; a plan's `fix_cycles` overrides it with any positive integer or `until-pass`), and prints a `STATS:` summary per step. A plan's `max_usage` (or quota/budget limit) stops before any step, review or fix once that limit is reached. `steer --state STATE --message-file FILE` redirects an active worker without widening `allow` or permissions. A queued follow-up is delivered when the current work finishes, or `--replace` restarts a non-resumable worker from its changed files; an undelivered instruction stops later steps until resolved.

### Parallel plans and integration

```json
{"cwd":"/absolute/project","max_parallel":2,"steps":[
  {"step_id":"A","title":"Docs","provider":"standard","brief":"Clarify setup.","allow":["README.md"]},
  {"step_id":"B","title":"Audit","provider":"review","brief":"Report issues only.","allow":[]}
]}
```
Each step runs in its own Git worktree with optional `setup_cmd` and `verify_cmd`. `allow: []` means no edits allowed. A failed `verify_cmd` fails only that step and keeps it out of `merge`. Preview with `merge --state STATE` / `clean --state STATE`; apply only with `--approve`.

- Use parallel plans for work that does not share files; run overlapping or dependent steps sequentially.
- Add `"review": true` and `"review_provider"` to a step for cross-review and fixes in its worktree, up to the top-level `fix_cycles` (any positive integer or `until-pass`; saved setting, default 2). It must pass review to be merged.
- A top-level `max_usage`, the quota block limits or a spend budget stop new steps with status `limit`; a running child step can still launch work on providers that are within their limits. Rerun the same command and state to resume. This is not an exact cap.
- A top-level `merge_verify_cmd` runs in your repository during `merge --approve`; if it fails, the applied changes are kept and nothing is committed.
- For large independent features, `"child": true` (with `worker_provider`, `verify_cmd` and review; optional `worker_thinking`, `max_rounds` 1–5, default 3) lets a read-only coordinator plan several rounds of steps that the engine runs. It costs more tokens. See [child coordinators](../skills/orche-lite/reference.md#child-coordinators).

### Batch reference &amp; permissions

- `run-batch --run-id ID --spec SPEC --state STATE` runs 1–3 independent steps (`allow` lists exact editable paths). Exit codes: `0` pass, `1` fail/input, `2` invalid, `3` out-of-scope edit, `4` missing change, `5` unexpected commit, `124` timeout.
- `watch` refreshes every 2s (read-only; each task shows status, time, short model name, phase, title and a plain-language line about what it is doing; failed or canceled tasks stay 30 minutes and finished ones 5; under 70 columns the layout stacks; `-a` includes hidden workers and their IDs; `--once` for one snapshot; `--lang ko|en` overrides the language saved by setup, else the OS display language).
- `approve ID --attempt-id A --request-id R --decision allow|deny` answers `live_permission` or `retry_with_approval` (Codex retry also accepts `--sandbox read-only|workspace-write`).
- Add `--json` to `status`, `steer`, `ask`, `debate`, `run`, `run-parallel`, `merge`, `clean`, `inspect`, `wait`, `approve`, `reply`, or `cancel` for a single JSON envelope (`schema_version`, `ok`, `command`, `exit_code`, `result`, `error`) with secret redaction.

</details>

### Code mode

Prefer direct `orche` commands for single tasks. For multiple lookups or condensing long results, script `--json` calls outside the worktree and preview before execution:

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
brief_id = "<recorded-brief-id>"  # render a briefing first when show/confirm is saved
questions = ["Which file parses user input?", "Which tests cover input parsing?"]
helper = [sys.executable, str(H)]
for question in questions:
    lookup = "ask-" + uuid.uuid4().hex[:8]
    print(lookup, out)
    proc = subprocess.run(helper + ["ask", "--run-id", lookup, "--brief-id", brief_id,
                          "--provider", "codex", "--cwd", ".", "--question", question,
                          "--json"], stdout=subprocess.PIPE)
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
  "profiles": {"deepseek": {"provider": "dsh", "model": "/absolute/path/to/model.yml"}}
}
```

For `dsh`, replace the example path with the absolute path to a patch file, not a model name. Follow [Generic providers](../skills/orche-lite/reference.md#agy-gemini-generic-providers) to set `agent-default-model` → `config.model` and verify the patch.

</details>

## Folder Structure

- `skills/orche-lite/SKILL.md` — Orchestration skill instructions
- `skills/orche-lite/reference.md` — Detailed reference loaded on demand
- `skills/orche-lite/scripts/orche_helper.py` — Standalone CLI entry point (`liteorche/`)
- `skills/orche-lite/agents/openai.yaml` — Manual-only policy metadata for Codex
- `tests/` — Standard-library unit tests (`python3 -m unittest discover -s tests -v`)
