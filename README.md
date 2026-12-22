# Lite Orchestration for Paseo (`orche`)

A lightweight, token-frugal, multi-provider orchestration skill for [Paseo](https://paseo.sh) — zero MCP overhead, zero parent-chat context bleed, and `.md`-driven worker handoffs.

## Why This Exists

Off-the-shelf subagent orchestration often burns tokens fast for 4 reasons:
1. **Parent context bleed:** Forked or over-briefed subagents re-read long coordinator chats.
2. **Whole-repo re-exploration:** Vague prompts force every fresh worker to search and read the repository from scratch.
3. **MCP schema tax:** Keeping orchestration MCP tools enabled adds heavy tool schemas to every turn of every session, even when you aren't orchestrating.
4. **Coordinator bloat:** Verbose worker logs and reasoning streams pile up in the coordinator's context.

`orche` fixes all four:
- **MCP off, CLI on:** Calls the `paseo` CLI directly from the terminal only when invoked (`/orche`).
- **`.md`-driven execution:** The coordinator writes exact step specs in `workflow/PLAN.md` and tracks progress in `workflow/BOARD.md` (<= 20 lines). Workers start in a clean room, read ONLY their step and listed files, and return a 5–8 line summary.
- **Cross-provider tiering:** Mix Claude, Gemini, Codex, DeepSeek, etc. under one coordinator using your Paseo profiles — always picking the lowest tier that fits, with cross-family code review.
- **Smart cache TTL & worker rotation:** Reuses the same worker room across up to 2–3 consecutive same-model steps on related files to preserve prompt cache, rotates automatically when switching to unrelated files or when a Claude-family worker sits idle (`>=50m`), and verifies file scope and every reply strictly via `orche_helper.py`.
- **Resumable batches & autonomous plan runs:** `run-batch` dispatches 1–3 workers, waits, validates replies, checks files and archives finished workers (`DONE` prints 1 line). `run` executes a sequential `plan.json` end-to-end with `--dry-run` approval tables, direct engine verification (`verify_cmd`), test-file change flagging, optional cross-review + 1x auto-fix, `checkpoint` pauses, label-based deduplicated resume, and 1-shot completion notifications — 0 coordinator turns during normal execution.
- **Coordinator context diet (`ask`, `peek`, 3 KB cap):** `peek` bounds direct reads to 200 lines / 8 KB, `ask` delegates read-only codebase lookups to a fresh worker (requiring `file:line` evidence + `Unverified:` within a 2 KB cap), and helper outputs are hard-capped at 3 KB with overflow saved to temp logs.
- **Live 5h / weekly usage routing:** Checks `paseo usage ls --json` before each step and automatically steps down or reroutes to another provider when 5h usage crosses 50% / 70% / 90% (or weekly 75% / 90%).

## Quick Setup (1 Minute)

1. **Install both skills (`orche` + `handoff-orche`):**

   - **One-line install (recommended):**
     ```bash
     npx skills add SlopSpitBoy/LiteOrche_4_Paseo
     ```
   - **Download ZIP:**
     Download `paseo-orche-kit.zip` from the [latest release](https://github.com/SlopSpitBoy/LiteOrche_4_Paseo/releases/latest), unzip it, and follow the manual install step below.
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
   - Make sure the `paseo` CLI works in your terminal (`paseo --version`). You can keep `daemon.tools.enabled: false` in `~/.paseo/config.json`.

2. **Initialize workflow files in your project (minimum 2 files):**
   Copy `templates/PLAN.md` and `templates/BOARD.md` (plus optional `NOTES.md`) into your project's `workflow/` folder:
   ```bash
   mkdir -p workflow
   cp templates/PLAN.md templates/BOARD.md templates/NOTES.md workflow/
   ```

3. **Configure Paseo profiles (recommended):**
   In Paseo Settings → Agent Profiles (`~/.paseo/config.json`), define a lean roster of 5–8 profiles with clear `notes` describing each role:
   - **Lead / Deep Review:** Top-tier model (e.g., Opus, Gemini Pro/Neon)
   - **Precision Implementation:** High-accuracy coding model at `low`–`medium` thinking
   - **Standard Implementation & Cross-Review (2 families):** Mid-tier models from two different providers (e.g., Sonnet + Gemini mid-tier)
   - **High-Volume / Repetitive Implementation:** Fast, low-cost model (e.g., DeepSeek)
   - **Simple / Logs / Lookup:** Lightest model (`low` thinking, e.g., Haiku / Flash / Helium Low)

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

## Folder Structure

- `skills/orche/SKILL.md` — The orchestration skill instructions
- `skills/orche/scripts/orche_helper.py` — Cross-platform Paseo CLI helper (`run-id`, `profiles`, `usage`, `snapshot`, `launch`, `send`, `wait`, `inspect`, `check-files`, `reply`, `run-batch`, `run`, `ask`, `peek`, `lock`, `archive`, `cleanup`)
- `tests/test_orche_helper.py` — Standard-library unit test suite (`python3 -m unittest discover -s tests -v`)
- `skills/orche/agents/openai.yaml` — Manual-only policy metadata for Codex
- `skills/handoff-orche/SKILL.md` — Session wrap-up & history handoff skill
- `skills/handoff-orche/agents/openai.yaml` — Manual-only policy metadata for Codex
- `templates/PLAN.md` — Step-by-step execution spec template
- `templates/BOARD.md` — Compact live progress board (<= 20 lines)
- `templates/NOTES.md` — Optional scratchpad for blockers and review notes
