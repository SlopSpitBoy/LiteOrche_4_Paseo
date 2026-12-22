# PLAN

- Goal: <1-line description of what this plan achieves>
- Author: <coordinator model/agent>
- Constraints: <key rules, files NOT to touch, verification command>
- Step sizing: Keep each step small enough to finish within ~3–4 minutes (protects coordinator cache TTL and keeps worker context lean).

## Steps

### Step 1: <Short title>
- **Recommended tier:** <simple / standard / precision / high-volume> (<thinking level>)
- **Target files (max 3–5):**
  - `path/to/file1` — <1-line role>
  - `path/to/file2` — <1-line role>
- **Spec:**
  - <Exact change 1>
  - <Exact change 2>
- **Verification:** `<build / lint / test command>`

### Step 2: <Short title>
- **Recommended tier:** <tier> (<thinking level>)
- **Target files:**
  - `path/to/file` — <1-line role>
- **Spec:**
  - <Exact change>
- **Verification:** `<command>`

### Step 3: Cross-Family Review (Optional)
- **Recommended tier:** <different provider family from Steps 1–2>
- **Target files:** `<exact files modified in Steps 1–2>`
- **Scope:** Run `git diff -- <target files>` (excluding lockfiles/generated files) and review for bugs, edge cases, and regressions (read-only; report max 5 findings).
