"""Per-attempt usage ledger and external usage probes for liteorche.

Each attempt writes its own JSON file under
``$LITEORCHE_HOME/usage/<run_id>-<worker_id>-<attempt_id>.json`` so concurrent
workers never write a shared file. Unknown values are stored as ``None``
(JSON ``null``), never as ``0``.

For CLIs that report cumulative session counters (``raw_cumulative=True``),
``record_usage`` subtracts the previous turn's cumulative values for the same
run/worker and stores the increments under ``delta``. ``summarize_usage`` sums
the deltas for cumulative records and the raw fields otherwise.

Standard library only, Python 3.9+.
"""

import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .platform_compat import resolve_safe_executable
from .profiles import default_home, load_usage_probes

LEDGER_DIRNAME = "usage"

TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
)

RECORD_FIELDS = (
    "run_id",
    "worker_id",
    "attempt_id",
    "provider",
    "model",
    "started_at",
    "ended_at",
    "duration_sec",
    "retries",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "cost_usd",
    "cost_estimated",
    "raw_cumulative",
)

DELTA_FIELDS = TOKEN_FIELDS + ("cost_usd",)
# Stored and summed only when reported, so other records keep their shape.
OPTIONAL_FIELDS = ("total_tokens", "cache_creation_tokens")


def _utcnow():
    return datetime.now(timezone.utc)


def _parse_ts(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_ts(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = _parse_ts(value)
    else:
        dt = _parse_ts(value)
        if dt is None:
            return str(value)
    return dt.isoformat().replace("+00:00", "Z")


def _safe_component(value, field_name):
    text = "" if value is None else str(value).strip()
    if not text:
        raise ValueError("%s is required" % field_name)
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", text)
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("invalid %s" % field_name)
    return cleaned


def _ledger_dir(root):
    base = default_home() if root is None else Path(root).expanduser()
    return base / LEDGER_DIRNAME


def _write_atomic(path, data):
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        last_exc = None
        for _ in range(5):
            try:
                os.replace(tmp_name, path)
                last_exc = None
                break
            except PermissionError as exc:  # Windows transient lock
                last_exc = exc
                time.sleep(0.05)
        if last_exc is not None:
            raise last_exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _iter_ledger_records(usage_dir):
    if not usage_dir.exists():
        return []
    records = []
    for path in sorted(usage_dir.glob("*.json")):
        if path.name.startswith(".tmp-"):
            continue
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            records.append((path, data))
    return records


def _record_sort_key(item):
    path, data = item
    ts = _parse_ts(data.get("ended_at")) or _parse_ts(data.get("started_at"))
    stamp = ts.timestamp() if ts is not None else 0.0
    return (stamp, path.name)


def _find_previous_values(usage_dir, run_id, worker_id, exclude_path):
    """Return the last non-None cumulative value per field for a run/worker.

    Intermediate records may report ``None`` for some fields (unknown at that
    turn). Those records must not reset the baseline: each field falls back to
    its most recent known cumulative value across earlier records.
    """
    candidates = []
    for path, data in _iter_ledger_records(usage_dir):
        if path.resolve() == exclude_path.resolve():
            continue
        if data.get("run_id") != run_id or data.get("worker_id") != worker_id:
            continue
        if not data.get("raw_cumulative"):
            continue
        candidates.append((path, data))
    if not candidates:
        return None
    candidates.sort(key=_record_sort_key)
    previous = {}
    for _, data in candidates:
        for field in DELTA_FIELDS + OPTIONAL_FIELDS:
            value = data.get(field)
            if value is not None:
                previous[field] = value
    return previous or None


def _compute_delta(current, previous):
    delta = {}
    for field in DELTA_FIELDS + tuple(f for f in OPTIONAL_FIELDS if f in current):
        cur = current.get(field)
        if cur is None:
            delta[field] = None
            continue
        if previous is None:
            delta[field] = cur
            continue
        prev = previous.get(field)
        if prev is None:
            delta[field] = cur
            continue
        try:
            value = cur - prev
        except TypeError:
            delta[field] = None
            continue
        # Counter reset (e.g. fresh session) -> treat as a new baseline.
        if value < 0:
            value = cur
        delta[field] = value
    return delta


def record_usage(root, entry):
    """Persist one attempt's usage record to its own ledger file.

    ``root`` is the liteorche state root (``LITEORCHE_HOME``); files go under
    ``<root>/usage/``. Returns the stored record dict.
    """
    if not isinstance(entry, dict):
        raise ValueError("entry must be a dict")
    run_id = entry.get("run_id")
    worker_id = entry.get("worker_id")
    attempt_id = entry.get("attempt_id")
    file_name = "%s-%s-%s.json" % (
        _safe_component(run_id, "run_id"),
        _safe_component(worker_id, "worker_id"),
        _safe_component(attempt_id, "attempt_id"),
    )
    usage_dir = _ledger_dir(root)
    path = usage_dir / file_name

    record = {}
    record["run_id"] = run_id
    record["worker_id"] = worker_id
    record["attempt_id"] = attempt_id
    record["provider"] = entry.get("provider")
    record["model"] = entry.get("model")

    started_raw = entry.get("started_at")
    ended_raw = entry.get("ended_at")
    started_dt = _parse_ts(started_raw)
    ended_dt = _parse_ts(ended_raw)
    record["started_at"] = _format_ts(started_raw) if started_raw is not None else None
    record["ended_at"] = _format_ts(ended_raw) if ended_raw is not None else None

    duration = entry.get("duration_sec")
    if duration is None and started_dt is not None and ended_dt is not None:
        duration = max(0.0, (ended_dt - started_dt).total_seconds())
    record["duration_sec"] = duration

    record["retries"] = entry.get("retries")
    for field in TOKEN_FIELDS:
        record[field] = entry.get(field)
    for field in OPTIONAL_FIELDS:
        if entry.get(field) is not None:
            record[field] = entry[field]
    record["cost_usd"] = entry.get("cost_usd")
    record["cost_estimated"] = bool(entry.get("cost_estimated", False))
    raw_cumulative = bool(entry.get("raw_cumulative", False))
    record["raw_cumulative"] = raw_cumulative

    if raw_cumulative:
        previous = _find_previous_values(usage_dir, run_id, worker_id, path)
        record["delta"] = _compute_delta(record, previous)
    else:
        record["delta"] = None

    _write_atomic(path, record)
    return record


def _sum_known(values):
    known = [v for v in values if v is not None]
    if not known:
        return None
    try:
        total = sum(known)
    except TypeError:
        return None
    if isinstance(total, float):
        total = round(total, 10)
    return total


def _effective_value(record, field):
    if record.get("raw_cumulative"):
        delta = record.get("delta")
        if isinstance(delta, dict) and field in delta:
            return delta.get(field)
    return record.get(field)


def _normalize_label(value):
    if value is None:
        return "unknown"
    text = str(value).strip()
    return text if text else "unknown"


def _empty_summary_bucket():
    return {
        "runs": 0,
        "input_tokens": None,
        "output_tokens": None,
        "cached_tokens": None,
        "reasoning_tokens": None,
        "cost_usd": None,
        "cost_estimated": False,
        "retries": None,
    }


def _build_bucket(records):
    bucket = _empty_summary_bucket()
    bucket["runs"] = len(records)
    partial_fields = []
    for field in TOKEN_FIELDS + ("cost_usd",):
        known = {_effective_value(r, field) is not None for r in records}
        if len(known) == 2:
            partial_fields.append(field)
    if partial_fields:
        bucket["partial_fields"] = partial_fields
    for field in TOKEN_FIELDS + ("cost_usd", "retries"):
        bucket[field] = _sum_known([_effective_value(r, field) for r in records])
    for field in OPTIONAL_FIELDS:
        value = _sum_known([_effective_value(r, field) for r in records])
        if value is not None:
            bucket[field] = value
    bucket["cost_estimated"] = any(bool(r.get("cost_estimated")) for r in records)
    return bucket


def summarize_usage(root, since_hours=None):
    """Summarize ledger records grouped by provider and model.

    Missing provider/model values are grouped under ``"unknown"``. Token and
    cost sums ignore ``None``; if no record has a known value the sum is
    ``None``. ``since_hours`` filters by ``ended_at`` (falling back to
    ``started_at``) relative to now in UTC.
    """
    usage_dir = _ledger_dir(root)
    cutoff = None
    if since_hours is not None:
        cutoff = _utcnow() - timedelta(hours=float(since_hours))

    filtered = []
    for _, record in _iter_ledger_records(usage_dir):
        if cutoff is not None:
            ts = _parse_ts(record.get("ended_at")) or _parse_ts(
                record.get("started_at")
            )
            if ts is not None and ts < cutoff:
                continue
        filtered.append(record)

    groups = {}
    for record in filtered:
        provider = _normalize_label(record.get("provider"))
        model = _normalize_label(record.get("model"))
        groups.setdefault((provider, model), []).append(record)

    by_provider_model = []
    for (provider, model), records in sorted(groups.items()):
        bucket = _build_bucket(records)
        bucket["provider"] = provider
        bucket["model"] = model
        by_provider_model.append(bucket)

    total = _build_bucket(filtered)
    return {
        "by_provider_model": by_provider_model,
        "total": total,
    }


def _normalize_probe_specs(probes_config):
    if probes_config is None:
        return []
    config = probes_config
    if isinstance(config, dict) and "usage_probes" in config:
        config = config.get("usage_probes")
    if config is None:
        return []
    if isinstance(config, list):
        return list(config)
    if isinstance(config, dict):
        if "argv" in config or "command" in config:
            return [config]
        specs = []
        for name, spec in config.items():
            if isinstance(spec, dict):
                item = dict(spec)
                item.setdefault("name", str(name))
                specs.append(item)
            elif isinstance(spec, list):
                specs.append({"name": str(name), "argv": spec})
            else:
                specs.append({"name": str(name), "argv": spec})
        return specs
    return [config]


def _probe_error(name, error, provider=None, label=None, reset_at=None):
    return {
        "name": name,
        "status": "error",
        "provider": provider,
        "remaining_percent": None,
        "reset_at": reset_at,
        "label": label,
        "error": str(error),
    }


def _parse_probe_output(stdout):
    text = (stdout or "").strip()
    if not text:
        raise ValueError("probe produced empty output")
    try:
        payload = json.loads(text)
    except ValueError:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            raise
        payload = json.loads(lines[-1])
    if not isinstance(payload, dict):
        raise ValueError("probe JSON must be an object")
    return payload


def run_usage_probes(probes_config, timeout=15):
    """Run user-global external usage probes and parse their JSON responses.

    Each probe supplies an argv list (never a shell string). Response contract:
    ``{"provider": str, "remaining_percent": number|null, "reset_at": str|null,
    "label": str|null}``. Failures never raise; they return an entry with
    ``status: "error"`` and ``None`` values.
    """
    results = []
    try:
        specs = _normalize_probe_specs(probes_config)
    except Exception as exc:  # pragma: no cover - defensive
        return [_probe_error("usage_probes", exc)]

    for index, spec in enumerate(specs):
        name = "probe-%d" % (index + 1)
        label = None
        provider_hint = None
        try:
            if isinstance(spec, dict):
                if spec.get("name"):
                    name = str(spec.get("name"))
                label = spec.get("label")
                provider_hint = spec.get("provider")
                argv = spec.get("argv")
                if argv is None:
                    argv = spec.get("command")
            else:
                argv = spec
            if not isinstance(argv, list) or not argv:
                results.append(
                    _probe_error(
                        name,
                        "probe command must be a non-empty argv list",
                        provider=provider_hint,
                        label=label,
                    )
                )
                continue
            if not all(isinstance(arg, str) and arg for arg in argv):
                results.append(
                    _probe_error(
                        name,
                        "probe argv entries must be non-empty strings",
                        provider=provider_hint,
                        label=label,
                    )
                )
                continue
            completed = subprocess.run(
                [resolve_safe_executable(argv[0]), *argv[1:]],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                shell=False,
            )
            if completed.returncode != 0:
                stderr = (completed.stderr or "").strip()
                detail = "exit code %d" % completed.returncode
                if stderr:
                    detail += ": %s" % stderr[:200]
                results.append(
                    _probe_error(
                        name,
                        detail,
                        provider=provider_hint,
                        label=label,
                    )
                )
                continue
            payload = _parse_probe_output(completed.stdout)
            provider = payload.get("provider")
            if not isinstance(provider, str) or not provider.strip():
                results.append(
                    _probe_error(
                        name,
                        "probe response missing provider",
                        provider=provider_hint,
                        label=label,
                    )
                )
                continue
            remaining = payload.get("remaining_percent")
            if remaining is not None and (
                isinstance(remaining, bool)
                or not isinstance(remaining, (int, float))
            ):
                results.append(
                    _probe_error(
                        name,
                        "remaining_percent must be a number or null",
                        provider=provider_hint,
                        label=payload.get("label", label),
                        reset_at=payload.get("reset_at"),
                    )
                )
                continue
            reset_at = payload.get("reset_at")
            if reset_at is not None and not isinstance(reset_at, str):
                reset_at = str(reset_at)
            result_label = payload.get("label")
            if result_label is None:
                result_label = label
            results.append(
                {
                    "name": name,
                    "status": "ok",
                    "provider": provider.strip(),
                    "remaining_percent": remaining,
                    "reset_at": reset_at,
                    "label": result_label,
                }
            )
        except subprocess.TimeoutExpired:
            results.append(
                _probe_error(
                    name,
                    "probe timed out after %ss" % timeout,
                    provider=provider_hint,
                    label=label,
                )
            )
        except Exception as exc:
            results.append(
                _probe_error(
                    name,
                    exc,
                    provider=provider_hint,
                    label=label,
                )
            )
    return results


CODEX_TAIL_BYTES = 256 * 1024
CODEX_MAX_FILES = 10


def _codex_window_label(slot, window_minutes):
    if isinstance(window_minutes, (int, float)) and not isinstance(window_minutes, bool):
        mins = int(window_minutes)
        if mins == 300:
            return "5h"
        if mins == 10080:
            return "weekly"
        if mins > 0:
            return "%dm" % mins
    return slot


def _read_tail_lines(path, max_bytes=CODEX_TAIL_BYTES):
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size > max_bytes:
            handle.seek(size - max_bytes)
        else:
            handle.seek(0)
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]
    return lines


def read_codex_local_quota(codex_home=None, now=None):
    """Read recent Codex 5h/weekly rate limits from local session logs.

    Reads only Codex rollout JSONL telemetry (never auth/credential files).
    Skips expired windows and silently returns ``[]`` if unavailable.
    """
    if codex_home is not None:
        base = Path(codex_home)
    elif os.environ.get("CODEX_HOME"):
        base = Path(os.environ["CODEX_HOME"])
    else:
        base = Path.home() / ".codex"
    sessions_dir = base / "sessions"
    if not sessions_dir.is_dir():
        return []

    candidates = []
    try:
        for path in sessions_dir.rglob("*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, path))
    except OSError:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)

    now_ts = (_utcnow() if now is None else now).timestamp()
    for _, path in candidates[:CODEX_MAX_FILES]:
        try:
            lines = _read_tail_lines(path)
        except OSError:
            continue
        for raw in reversed(lines):
            if "rate_limits" not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload")
            source = payload if isinstance(payload, dict) else obj
            limits = source.get("rate_limits")
            if not isinstance(limits, dict):
                continue
            entries = []
            for slot in ("primary", "secondary"):
                win = limits.get(slot)
                if not isinstance(win, dict):
                    continue
                used = win.get("used_percent")
                if not isinstance(used, (int, float)) or isinstance(used, bool):
                    continue
                resets_at = win.get("resets_at")
                reset_iso = None
                if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool):
                    if resets_at <= now_ts:
                        continue
                    reset_iso = datetime.fromtimestamp(
                        resets_at, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                remaining = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
                entries.append(
                    {
                        "name": "codex-local",
                        "status": "ok",
                        "provider": "codex",
                        "remaining_percent": remaining,
                        "reset_at": reset_iso,
                        "label": _codex_window_label(slot, win.get("window_minutes")),
                    }
                )
            if entries:
                return entries
    return []


def load_and_run_usage_probes(home=None, timeout=15, include_builtin=True):
    """Load user-global probes only (ignoring project-local) and run them.

    When ``include_builtin`` is true and no user probe succeeds for ``codex``,
    appends local Codex session quota readings if available.
    """
    try:
        probes_config = load_usage_probes(home=home)
    except Exception as exc:
        results = [_probe_error("usage_probes", exc)]
    else:
        results = run_usage_probes(probes_config, timeout=timeout)
    if include_builtin and not any(
        r.get("status") == "ok" and r.get("provider") == "codex" for r in results
    ):
        results.extend(read_codex_local_quota())
    return results
