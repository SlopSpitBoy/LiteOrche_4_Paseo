# LiteOrche (`orche`)

A lightweight, token-frugal, multi-provider orchestration skill kit for coding-agent CLIs — Python 3.9+ standard library only, zero MCP overhead, zero parent-chat context bleed, and `.md`-driven worker handoffs.

LiteOrche directly orchestrates the `claude`, `codex`, `pi`, and `gemini` CLIs with its own standalone engine (`skills/orche/scripts/orche_helper.py`). No external orchestration daemon or third-party CLI wrapper is required.

## Why This Exists

Off-the-shelf subagent orchestration often burns tokens fast for 4 reasons:
1. **Parent context bleed:** Forked or over-briefed subagents re-read long coordinator chats.
2. **Whole-repo re-exploration:** Vague prompts force every fresh worker to search and read the repository from scratch.
3. **MCP schema tax:** Keeping orchestration MCP tools enabled adds heavy tool schemas to every turn of every session, even when you aren't orchestrating.
4. **Coordinator bloat:** Verbose worker logs and reasoning streams pile up in the coordinator's context.

`orche` fixes all four:
- **MCP off, CLI on:** A single Python helper (`orche_helper.py`) launches and supervises provider CLIs directly from the terminal only when invoked (`/orche`).
- **`.md`-driven execution:** The coordinator writes exact step specs in `workflow/PLAN.md` and tracks progress in `workflow/BOARD.md` (<= 20 lines). Workers start in a clean room, read ONLY their step and listed files, and return a 5–8 line summary.
- **Cross-provider tiering:** Mix Claude, Codex, pi, and Gemini profiles under one coordinator — always picking the lowest tier that fits, with cross-family code review.
- **Smart cache TTL & worker rotation:** Reuses the same worker session across up to 2–3 consecutive same-model steps on related files to preserve prompt cache, rotates automatically when switching to unrelated files or when a Claude-family worker sits idle (`>=50m`), and verifies file scope and every reply strictly via `orche_helper.py`.
- **Resumable batches & autonomous plan runs:** `run-batch` dispatches 1–3 workers, waits, validates replies, checks files and archives finished workers (`DONE` prints 1 line). `run` executes a sequential `plan.json` end-to-end with `--dry-run` approval tables, direct engine verification (`verify_cmd`), test-file change flagging, optional cross-review + 1x auto-fix, `checkpoint` pauses, label-based deduplicated resume, and 1-shot completion notifications.
- **Multi-worktree parallel runs:** `run-parallel` runs independent steps concurrently in isolated Git worktrees, validates changed files against `allow`, predicts conflicts with `git merge-tree` (falling back to changed-path overlap on older Git), and exposes approval-gated `merge` and `clean`.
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

`pi` has no interactive permission approval. By default, `ask` and `review` run in read-only mode with `--no-mcp --tools read,grep,find,ls` after profile arguments. This disables MCP, file edits, and shell commands. Reviewers read changed files directly.

## Quick Setup (1 Minute)

1. **Install both skills (`orche` + `handoff-orche`):**

   - **One-line install (recommended):**
     ```bash
     npx skills add SlopSpitBoy/LiteOrche_4_Paseo
     ```
   - **Download ZIP:**
     Download the latest release ZIP from the [releases page](https://github.com/SlopSpitBoy/LiteOrche_4_Paseo/releases/latest), unzip it, and follow the manual install step below.
   - **Manual install:**
     Copy `skills/orche/` and `skills/handoff-orche/` into your shared skills folder:
     ```bash
     cp -R skills/orche skills/handoff-orche ~/.agents/skills/
     ```
     If you use **Claude Code**, also symlink both:
     ```bash
     ln -sfn ~/.agents/skills/orche ~/.claude/skills/orche
     ln -sfn ~/.agents/skills/handoff-orche ~/.claude/skills/handoff-orche
     ```
   - Make sure at least one supported CLI works in your terminal (`claude --version`, `codex --version`, `pi --version`, or `gemini --version`).

2. **Initialize workflow files in your project (minimum 2 files):**
   Copy `templates/PLAN.md` and `templates/BOARD.md` (plus optional `NOTES.md`) into your project's `workflow/` folder:
   ```bash
   mkdir -p workflow
   cp templates/PLAN.md templates/BOARD.md templates/NOTES.md workflow/
   ```

3. **Configure LiteOrche profiles (recommended):**
   Create `~/.liteorche/profiles.json` (or set `LITEORCHE_HOME` to another directory). Define a lean roster of 5–8 profiles with clear `description` fields:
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

First, ask your coordinator (a top-tier session) to write the steps into `workflow/PLAN.md` and `workflow/BOARD.md`. Then invoke `/orche`:

- **Interactive mode (default — confirms before each step):**
  ```
  /orche
  ```
- **Overnight / batch mode (one upfront approval, then runs sequentially):**
  ```
  /orche --auto
  ```
- **Custom limits:**
  ```
  /orche --auto --max-usage 85 --timeout 600
  ```
- **Wrap up when finished (or before starting a fresh coordinator session):**
  ```
  /handoff-orche
  ```

## Helper Commands

- `profiles` — print merged profiles table
- `usage [--since-hours N]` — summarize the usage ledger and run user-global `usage_probes`
- `run-id` — generate a run ID
- `run-batch` — dispatch and verify a resumable batch
- `run` — execute a sequential `plan.json` (`--dry-run` preview, `--notify-agent`)
- `run-parallel` — execute independent steps in isolated Git worktrees (`--max-parallel`, `--timeout`, `--dry-run`)
- `merge` / `clean` — approval-gated worktree integration and cleanup (`--approve`, `--commit` / `--force`, `--step`)
- `approve` — answer a live or retry permission request (`--attempt-id`, `--request-id`, `--decision allow|deny`, optional `--sandbox`)
- `inspect` / `reply` / `cancel` — check worker status, read and validate replies, cancel a worker
- `ask` — one read-only investigator worker (archived immediately, 2 KB output cap)
- `peek` — bounded line-numbered file view (max 200 lines / 8 KB)
- `archive` / `cleanup` — release idle workers or clean up a run's workers
- `launch` / `send` / `wait` / `snapshot` / `check-files` / `lock` — low-level primitives

## Folder Structure

- `skills/orche/SKILL.md` — The orchestration skill instructions
- `skills/orche/scripts/orche_helper.py` — Standalone LiteOrche CLI entry point (backed by `skills/orche/scripts/liteorche/`)
- `tests/` — Standard-library unit test suite (`python3 -m unittest discover -s tests -v`)
- `skills/orche/agents/openai.yaml` — Manual-only policy metadata for Codex
- `skills/handoff-orche/SKILL.md` — Session wrap-up & history handoff skill
- `skills/handoff-orche/agents/openai.yaml` — Manual-only policy metadata for Codex
- `templates/PLAN.md` — Step-by-step execution spec template
- `templates/BOARD.md` — Compact live progress board (<= 20 lines)
- `templates/NOTES.md` — Optional scratchpad for blockers and review notes

## History

The previous Paseo-based release is preserved at the `v0.2.1` tag.
