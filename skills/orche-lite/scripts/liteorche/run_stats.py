"""Per-step statistics for ``run``, derived from recorded attempts.

Totals are recomputed from the attempt list in the run state, the usage ledger
and the worker records, never accumulated, so resuming cannot double count.
A value that cannot be measured is ``None``.
"""

import datetime
import json
import re

from . import runtime as rt
from . import usage
from .platform_compat import acquire_lock

_FINDINGS_RE = re.compile(r"(?i)^[\s>*`#-]*(?:findings|지적(?:\s*사항)?)[\s*`]*:[\s*`]*(.*?)\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_FIELD_RE = re.compile(r"(?i)^[\s>*`-]*(?:id|status|상태|notes|verification)[\s*`]*:")
_NONE_RE = re.compile(r"(?i)^(?:none|n/?a|no (?:critical )?(?:findings|issues)|없음|-)?[\s.]*$")
# A passing review may explain its "none"; a needs-fix "No ... check" is a finding.
_PASS_NONE_RE = re.compile(
    r"(?i)^(?:(?:none|n/a)\b|없음|no\b[^.;]*\b(?:findings?|issues?|bugs?|regressions?|problems?)\b)")


def _load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _seconds(start, end):
    start, end = usage._parse_ts(start), usage._parse_ts(end)
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def _add_retries(attempts, store_for):
    """Append approved retries, which are launched outside the run."""
    known = {item["attempt_id"] for item in attempts}
    for item in attempts:  # also walks the entries appended below
        store = store_for(item)
        try:
            child = (store.control_dir / ("retry-" + item["attempt_id"])).read_text(
                encoding="utf-8").strip()
        except OSError:
            continue
        if child and child not in known:
            known.add(child)
            entry = dict(phase=item["phase"], worker_id=item["worker_id"],
                         attempt_id=child, retry_of=item["attempt_id"])
            if _load(store.worker_dir / ("launch-%s.json" % rt._component(child))).get("steer"):
                entry["steer"] = True  # a user redirection, not a retry
            attempts.append(entry)


def _measure(run_id, item, store):
    """Return (duration, ledger record, launch config) of one attempt."""
    attempt = item["attempt_id"]
    launch = _load(store.worker_dir / ("launch-%s.json" % rt._component(attempt)))
    state = store.read_state()
    live = state.get("attempt_id") == attempt
    ended = live and state.get("status") in {*rt.TERMINAL_STATES, rt.RETRY_WITH_APPROVAL}
    if ended:
        # The supervisor writes the ledger after the final state, under this lock.
        with acquire_lock(store.lock_path, blocking=True):
            state = store.read_state()
    root = launch.get("usage_root") or store.root
    name = "-".join(usage._safe_component(v, "id")
                    for v in (run_id, item["worker_id"], attempt))
    record = _load(usage._ledger_dir(root) / (name + ".json"))
    duration = record.get("duration_sec")
    if duration is None and live:
        duration = _seconds(state.get("started_at"), state.get("ended_at"))
        if duration is None and not ended and store.check_liveness() != rt.CRASHED:
            # Still running: report time so far, without saving it.
            return (_seconds(state.get("started_at"),
                             datetime.datetime.now(datetime.timezone.utc)), record, launch)
    if duration is None:
        duration = item.get("duration_sec")
    elif ended or not live:
        item["duration_sec"] = duration  # a reused worker overwrites its state
    return duration, record, launch


def _total(values):
    """Sum, or None when any part is unknown: a partial sum is not a total."""
    if not values or any(v is None for v in values):
        return None
    total = sum(values)
    return round(total, 3) if isinstance(total, float) else total


def _count_findings(reply, passed):
    lines = str(reply or "").splitlines()
    for index, line in enumerate(lines):
        match = _FINDINGS_RE.match(line)
        if not match:
            continue
        inline = match[1]
        rest = []
        for following in lines[index + 1:]:
            if _FIELD_RE.match(following):
                break
            if following.strip() and not following.strip().startswith("```"):
                rest.append(following)
        bullets = [v for v in rest if _BULLET_RE.match(v)]
        items = [_BULLET_RE.sub("", v).strip() for v in (bullets or rest)]
        items.insert(0, inline)
        count = sum(1 for v in items if not (
            _NONE_RE.match(v) or passed and _PASS_NONE_RE.match(v)))
        # needs-fix with nothing listed means the list could not be read.
        return count if count or passed else None
    return None


def _findings(row):
    counts = []
    if row.get("review_done"):
        passed = row.get("review_status") == "pass" and not row.get("rereview_done")
        # After a fix, review_status describes the re-review.
        counts.append(_count_findings(row.get("review_reply"), passed))
    for cycle in row.get('past_fixes', []):
        counts.append(_count_findings(cycle.get('rereview_reply'), False))
    if row.get("rereview_done"):
        counts.append(_count_findings(row.get("rereview_reply"),
                                      row.get("review_status") == "pass"))
    return _total(counts)


def step_stats(run_id, row, *, home=None, env=None):
    stats = {"elapsed_sec": None, "tokens": None, "retries": None,
             "replacements": None, "findings": _findings(row)}
    attempts = row.get("attempts")
    if not attempts:  # None: the state predates statistics
        return stats

    def store_for(item):
        return rt.WorkerStore(None, run_id, item["worker_id"], home=home, env=env)

    _add_retries(attempts, store_for)
    durations, models = [], {}
    for item in attempts:
        duration, record, launch = _measure(run_id, item, store_for(item))
        durations.append(duration)
        model = usage._normalize_label(record.get("model") or launch.get("model"))
        models.setdefault(model, []).append(record)
    tokens = {}
    for model, records in sorted(models.items()):
        fields = usage.TOKEN_FIELDS + tuple(
            f for f in usage.OPTIONAL_FIELDS if any(f in r for r in records))
        tokens[model] = {f: _total([usage._effective_value(r, f) for r in records])
                         for f in fields}
    # A role changes hands when its next phase gets another worker: the
    # implementer role covers impl and fix, the reviewer role review and rereview.
    roles = [[a["worker_id"] for a in attempts
              if a["phase"] in phases and not a.get("retry_of")]
             for phases in (("impl", "fix"), ("review", "rereview"))]
    stats.update(
        elapsed_sec=_total(durations), tokens=tokens,
        retries=sum(1 for a in attempts if a.get("retry_of") and not a.get("steer")),
        replacements=sum(1 for ids in roles for a, b in zip(ids, ids[1:]) if a != b))
    return stats


def format_stats(sid, stats):
    """One line of what is known; unknown values and zero counts are left out."""
    elapsed = stats["elapsed_sec"]
    parts = [sid if elapsed is None else "%s %.1fs" % (sid, elapsed)]
    parts.extend("%s %s" % (label, stats[key]) for label, key in (
        ("retries", "retries"), ("replaced", "replacements"), ("findings", "findings"))
        if stats[key])
    short = dict(zip(usage.TOKEN_FIELDS, ("in", "out", "cached", "reasoning")))
    short["cache_creation_tokens"] = "cache_write"
    for model, counts in (stats["tokens"] or {}).items():
        known = ["%s=%s" % (label, counts[f]) for f, label in short.items()
                 if counts.get(f) is not None]
        if known:
            parts.append(" ".join([model] + known))
    return "STATS: " + " | ".join(parts)
