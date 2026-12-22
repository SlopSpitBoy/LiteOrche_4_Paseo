---
name: orche
description: Dispatch PLAN.md steps to fresh-context Paseo worker agents with conservative model tiering, live 5h/weekly usage routing, strict reply/file checks, and lightweight handoffs. Manual invocation only.
user-invocable: true
disable-model-invocation: true
argument-hint: "[--auto] [--max-usage <pct>] [--timeout <sec>] [step or task]"
---

# Orche — Lightweight Paseo CLI Orchestration

Coordinator skill that delegates `PLAN.md` execution and review steps to fresh-context Paseo workers via the `paseo` CLI — zero parent conversation bleed, zero MCP overhead, minimal coordinator token usage.

- **Skip overhead on tiny tasks:** For a trivial 1-step edit touching 1–2 files, skip `/orche` and run directly in a single lightweight worker session.
- **Setup once at start:**
  - Workbench `$WF`: `workflow` on `main` (or non-git), or `workflow/branches/<slug>` on a feature branch/worktree (`<slug>` = branch with `/` → `-`). Required: `$WF/PLAN.md` and `$WF/BOARD.md` (<= 20 lines); optional `$WF/NOTES.md`.
  - `$H` is the absolute path to `~/.agents/skills/orche/scripts/orche_helper.py` (or installed `skills/orche/scripts/orche_helper.py`). Use Python 3.9+: `python3 "$H"` on macOS/Linux, `python "$H"` on Windows. The helper uses `PASEO_CLI` or `paseo`.
  - Save `python3 "$H" run-id` output once as `RUN_ID`. Find `<tempdir>` with `python3 -c "import tempfile; print(tempfile.gettempdir())"` (Windows: `python`).
  - **No shell persistence:** Coordinator shells (e.g. Claude Code) may not keep variables between commands. Substitute literal values (`RUN_ID`, `ID`, `BASE_SHA`, `SNAP_FILE`, `STEP_ID`) into every command instead of relying on env vars.
  - **Dirty-tree check:** Run `git status --short` at start. If a planned target file already has uncommitted edits, warn the user and require explicit approval before touching it (never auto-commit pre-dirty files). Pre-existing dirt is handled by per-step `snapshot` (below).
  - Run all helper commands from the repo root.
- **Step sizing:** Prioritize **independently verifiable work units** first; treat ~3–4 minutes per step as a soft guideline (keep execution sequential in a single working tree).

## Modes & Approval Boundaries

- **Interactive (default):** Before launching each step (and before a review-fix pass), present `Step / Profile / Thinking / 1-line scope` and wait for the user's approval.
- **Auto / Overnight (`--auto`):** Present the full step table (step, profile, thinking level, timeout, retry/fix cap, usage-routing rule) ONCE upfront. After approval, run steps sequentially unless a hard stop triggers.
- **Never auto-approved (even in `--auto`):** `git push`, release builds, publishing/overwriting production apps, version bumps, destructive git (`reset`/`clean`/branch delete), or system-level configuration changes. Stop and ask the user.
- **Non-Paseo assignees:** If a step is assigned to an external agent that Paseo cannot launch, pause and ask the user to run it manually or approve a Paseo substitute.

## Conservative Model Tiering (Low-tier First)

Read profiles **once at session start** (trust actual profile settings from this output; never dump raw `config.json`):
```bash
python3 "$H" profiles
```

Always choose the **lowest** tier and thinking level that cleanly solves the step (never over-assign):
1. **Simple lookup / logs / aggregation / trivial edits:** Lightest/fastest profile.
2. **High-volume / repetitive edits:** High-throughput, low-cost worker profile (e.g., DeepSeek / fast coding model).
3. **Small~medium volume, moderate~hard logic:** Standard mid-tier worker (`medium` thinking; `high` only when clearly justified).
4. **Small~medium volume requiring high precision:** Precision coding profile (`low`–`medium` thinking by default).
5. **Everyday single-chunk code review:** Standard mid-tier or fast worker from a **different model vendor family** (e.g., Anthropic vs OpenAI vs Google vs DeepSeek) than the implementer — not merely a different Paseo provider wrapper.
6. **Deep whole-system review:** Top-tier lead/review profile (`high` thinking).
- **Fixed ceiling:** Never silently escalate a step to a higher-tier model than approved in `$WF/PLAN.md`.
- If no configured profile fits, fall back to `paseo provider ls` / `paseo provider models <provider>` and inform the user.

## Live 5h / Weekly Usage-Aware Routing

Before launching each step, fetch compact usage (strips `<svg>`, pairs `age_min` to live `fetchedAt` or fallback `successfulAt`):
```bash
python3 "$H" usage
```
Match each profile's provider to `sourceId` (prefer rows with `account.label` when multiple exist; pay-as-you-go providers without quota windows have no 5h/weekly cap).

- **Freshness & windows:** `durationSeconds <= 18000` = 5h session; `500000 <= durationSeconds <= 700000` (≈7 days) = weekly. If `age_min > 30` or `usedPct` is missing/null, note it and proceed as planned **unless the user explicitly set `--max-usage`**: then block that provider and report. Non-quota providers are exempt.
- **5h usage:** `< 50%` as-is | `50%–69%` lower thinking or same-tier peer / non-quota worker | `70%–89%` actively reroute to peer / non-quota worker | `>= 90%` (or `--max-usage`) block provider (stop & report if no peer fits).
- **Weekly usage:** `>= 75%` prefer rerouting to peer / non-quota worker | `>= 90%` (or `--max-usage`) block provider.

## Paseo CLI Calls (No Paseo MCP Required)

Use the terminal helper only (`daemon.tools.enabled` may stay `false`).

1. **Before each implementation step (or batch):** Record `BASE_SHA` once (`git rev-parse HEAD`, empty if non-git/no commits). Keep this same value unchanged through its review, `fix1`, and `rev2` — never re-record it right before a review.
2. **Before every launch or send**, write the literal briefing below as UTF-8 with a file-write tool or Python (`Path.write_text(..., encoding="utf-8")`). Never interpolate the briefing in a shell.
   - `BRIEF_FILE`: `<tempdir>/orche-<RUN_ID>-<STEP_ID>.txt`
   - `SNAP_FILE`: `<tempdir>/orche-<RUN_ID>-<STEP_ID>.json` outside the repo.
   - Take a fresh snapshot immediately before dispatch, then choose **one** of launch (new) or send (eligible reuse):
   ```text
   python3 "$H" snapshot "$SNAP_FILE"
   python3 "$H" launch --run-id "$RUN_ID" --title "[Orche] <step>" --provider "<provider>/<model>" --brief-file "$BRIEF_FILE" --mode "$MODE" --thinking "$THINK" --cwd "$ROOT"
   python3 "$H" send "$ID" --brief-file "$BRIEF_FILE"
   ```
   Omit empty launch options (`--mode`, `--thinking`, `--cwd`). Save launch stdout as `ID`. On snapshot or dispatch failure or empty ID, log to `$WF/NOTES.md` and stop to report.
3. **Same-model reuse & rotation:** When reusing the exact same profile/thinking level, check status & idle time:
   ```bash
   python3 "$H" inspect "$ID"
   ```
   - **Reuse cap:** Reuse a worker for **at most 2–3 consecutive steps** on related files; rotate to a fresh worker after 3 steps or when switching to unrelated files. (Treat `ctx` from `LastUsage` as advisory only — some providers aggregate multiple tool calls per turn or report `0`.)
   - **Cache TTL guard (Claude-family):** For Claude-family workers (1-hour prompt cache), if `idle_sec >= 3000` (50 min), archive `$ID` and launch fresh (advisory for Gemini/DeepSeek).
   - **Archive timing:** Keep an implementation worker unarchived until its review passes (so it can handle `S1-fix1` if needed), then archive it.
4. **Wait with safe timeout (default `540`s = 9m, stays under Claude Code's 10m Bash ceiling; never poll):**
   ```text
   python3 "$H" wait "$ID" --timeout 540
   ```
   Substitute the approved timeout. On failure or timeout the helper prints `inspect` and exits non-zero.
   (When Claude Code is the coordinator, set the Bash tool timeout to `600000` ms so it does not cut off `paseo wait` at 2 min.)
5. **Run `check-files --snapshot "$SNAP_FILE"` immediately when the worker stops**, even on timeout, failed verification or invalid `reply`. Save the exit code before reporting, retrying or archiving.
   - Implementation/fix: `python3 "$H" check-files --snapshot "$SNAP_FILE" --allow <target files> --require-change --no-commit`. Omit `--no-commit` only for explicitly approved commits. Omit `--require-change` on verification retries (rebuild alone is valid).
   - Read-only review or re-report: `python3 "$H" check-files --snapshot "$SNAP_FILE" --no-commit`.
   - **Any non-zero check-files exit: stop and report immediately.** 1/2 = helper error (Git, missing snapshot, arguments), 3 = out of scope, 4 = no allowed change, 5 = unexpected commit. Never interpret failure as no changes.
   - Non-git directories print `CHANGED: skipped (non-git)` and pass.
6. **Validate the latest reply:** `python3 "$H" reply "$ID" --expect "$STEP_ID" --kind impl` (or `--kind review`). Require one or more identical matching IDs and one valid status. Implementation needs one exact verification token; `done` requires `pass`. Never dump raw logs.

## Worker Briefing & Lightweight Handoff

Every worker starts with zero parent context. Assign a unique `STEP_ID` (`S1-1`; retry `S1-2`; fix `S1-fix1`; re-review `S1-rev2`). Paste **ONLY** (a) top-level `Constraints` (1–3 lines) from `$WF/PLAN.md` and (b) that step's `### Step N` block into the briefing file, plus up to 3–5 target file paths. **Coordinator exclusively owns `$WF/BOARD.md` and `$WF/NOTES.md`** — workers never touch workflow files.

- **Implementation worker instruction block** (replace `<COMMIT_RULE>` concretely before launching):
```
[STEP_ID: <STEP_ID>]
Do NOT read PLAN.md, touch workflow files (BOARD.md/NOTES.md/history/BACKLOG), or search the whole repository — execute strictly from the constraints and step spec pasted above and touch only the listed target files.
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

**Every retry, re-report, review fix or reuse:** repeat steps 2–6 with a fresh brief and snapshot. Wait once per successful dispatch. Stop and report when a cap is reached.

- **Build/test failure:** `Verification: fail` (even if `done` invalidates the reply) or `Status: blocked` with a fixable test error → at most one verification retry via `send` with failure summary and bumped ID (`S2-1` → `S2-2`).
- **Invalid format, clean `check-files`:** request one read-only re-report via `send` (same or bumped ID), or stop and report.
- **Non-zero `wait`:** Read the helper's inspection line. If running, wait once more or alert the user; if errored/timed out, stop if needed, check files immediately on stop, then report.

- **Review `needs-fix`:** Allow one fix (`S1-fix1`, interactive: confirm first) via the send/wait sequence above to the original implementer if eligible, else launch fresh. Re-review once (`S1-rev2`, same `BASE_SHA`) for fixes and regressions. If still `needs-fix`, log and stop.
- **Coordinator owns `$WF/BOARD.md` & `$WF/NOTES.md`:** Read ONLY the worker's 5–8 line reply plus `check-files` output. Mark `[x]` in `$WF/BOARD.md` once verification and `check-files` pass (or review returns `pass`); log blockers/failures in `$WF/NOTES.md`.
- **Wrap-up:** Run `python3 "$H" cleanup "$RUN_ID"` (never touch `[Orche]` workers from other runs/projects). Because `/handoff-orche` has `disable-model-invocation: true`, do NOT attempt to self-invoke it — prompt the user to run `/handoff-orche` in the final report.
- **Final report to user (<= 10 lines):** Completed steps, any blocked/stopped step with reason, usage-routing notes if any, and a 1-line prompt to run `/handoff-orche`.
