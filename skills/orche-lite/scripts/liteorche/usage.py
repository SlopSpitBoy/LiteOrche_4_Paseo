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

import base64
import hashlib
import json
import http.client
import os
import socket
import sys
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .platform_compat import clean_env, resolve_safe_executable
from .profiles import (ProfileError, _parse_spec, default_home, load_profiles, load_providers,
                       load_usage_probes, resolve_profile)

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
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        return None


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


def summarize_usage(root, since_hours=None, *, undated=None):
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
            if ts is None and undated is not None:
                undated.add(_normalize_label(record.get('provider')))
                continue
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


def check_budget(root, provider, windows):
    """Token caps count input_tokens + output_tokens, not cache or reasoning subsets."""
    warnings = []
    for window, caps in windows.items():
        undated = set()
        hours = {'5h': 5, '24h': 24, '7d': 168}[window]
        summary = summarize_usage(root, hours, undated=undated)
        groups = [g for g in summary['by_provider_model'] if g['provider'] == provider]
        for unit, cap in caps.items():
            fields = ('cost_usd',) if unit == 'usd' else ('input_tokens', 'output_tokens')
            known = _sum_known([g[field] for g in groups for field in fields])
            label = f'{provider} {window} {unit} budget'
            if known is not None and known >= cap:
                return f'{label} reached ({known} >= {cap})', warnings
            if provider in undated or any(g[field] is None or field in g.get('partial_fields', ())
                                          for g in groups for field in fields):
                warnings.append(f'{label} total is incomplete')
    return '', warnings


def _normalize_probe_specs(probes_config):
    if probes_config is None:
        return []
    config = probes_config
    if isinstance(config, dict) and "usage_probes" in config:
        config = config.get("usage_probes")
    if config is None:
        return []
    if isinstance(config, list):
        if config and all(isinstance(arg, str) for arg in config):
            return [config]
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


def _profile_name(value):
    text = value.strip() if isinstance(value, str) else ''
    return text if text and text.isprintable() else None


def _short_label(value):
    text = _profile_name(value)
    return text if text and len(text) <= 40 else None


def _numeric(value):
    return type(value) in (int, float) and -float('inf') < value < float('inf')


def _credit_fields(payload):
    left = payload.get('credits_remaining', payload.get('remaining_credits'))
    total = payload.get('credits_total', payload.get('total_credits'))
    if _numeric(left) and _numeric(total) and total > 0:
        left = max(0, min(total, left))
        fields = dict(credits_remaining=left, credits_total=total,
                      credits_unit=_short_label(payload.get('unit')) or 'credits')
        if payload.get('remaining_percent') is None:
            fields['remaining_percent'] = min(100, max(0, left / total * 100))
        return fields
    if payload.get('remaining_percent') is None and _numeric(payload.get('balance')):
        fields = dict(remaining_percent=None, balance=float(payload['balance']))
        for key in ('currency', 'unit'):
            if _short_label(payload.get(key)):
                fields[key] = payload[key]
        if isinstance(payload.get('is_available'), bool):
            fields['is_available'] = payload['is_available']
        return fields
    return {}


def run_usage_probes(probes_config, timeout=15, *, env=None, targets=None):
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
                [resolve_safe_executable(argv[0], env=env), *argv[1:]],
                env=env,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=timeout,
                check=False,
                shell=False,
            )
            if completed.returncode != 0:
                detail = "exit code %d" % completed.returncode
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
                    **_credit_fields(payload),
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
        except Exception:
            results.append(
                _probe_error(
                    name,
                    'probe failed',
                    provider=provider_hint,
                    label=label,
                )
            )
    for spec, entry in zip(specs, results):
        if not isinstance(spec, dict):
            continue
        profile = _profile_name(spec.get('profile'))
        if profile:
            if targets and profile in targets:
                provider, account = targets[profile]
                if account:
                    entry['account'] = account
            else:
                provider = None
                entry['account'] = profile
            if not entry.get('provider') and provider:
                entry['provider'] = provider
        label = _short_label(spec.get('account_label'))
        if label:
            entry['account_label'] = label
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


def read_codex_local_quota(codex_home=None, now=None, *, estimate_reset=False):
    """Read recent Codex 5h/weekly rate limits from local session logs.

    Reads only Codex rollout JSONL telemetry (never auth/credential files).
    Skips expired windows and silently returns ``[]`` if unavailable.
    ``estimate_reset`` reports an expired window as 100% left instead. That is a
    guess for the ``usage`` screen only; quota checks must never pass it.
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
                if path.is_symlink():
                    continue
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
                if 'resets_at' in win:
                    try:
                        if type(resets_at) not in (int, float):
                            raise ValueError
                        if resets_at >= 1_000_000_000_000:
                            resets_at /= 1000
                        reset = datetime.fromtimestamp(resets_at, tz=timezone.utc)
                    except (ValueError, OverflowError, OSError):
                        entries.append(_probe_error('codex-local', 'invalid response', provider='codex'))
                        continue
                    if resets_at <= now_ts:
                        if not estimate_reset:
                            continue
                        used = 0
                    else:
                        reset_iso = reset.strftime("%Y-%m-%dT%H:%M:%SZ")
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


def _claude_credentials(claude_home):
    try:
        raw = None
        if claude_home is None and sys.platform == 'darwin':
            item = subprocess.run(
                ['/usr/bin/security', 'find-generic-password', '-s', 'Claude Code-credentials', '-w'],
                capture_output=True, timeout=5, check=False)
            if item.returncode == 0:
                raw = item.stdout
            elif item.returncode != 44:
                return None, 'keychain unavailable'
        if raw is None:
            directory = Path(claude_home) if claude_home is not None else Path.home() / '.claude'
            try:
                raw = (directory / '.credentials.json').read_bytes()
            except FileNotFoundError:
                return None, None
        token = json.loads(raw)['claudeAiOauth']['accessToken']
        if _valid_header(token):
            return token, None
    except subprocess.TimeoutExpired:
        return None, 'timeout'
    except Exception:
        pass
    return None, 'invalid credentials'


def _valid_header(value):
    return isinstance(value, str) and re.fullmatch(r'[!-~]+', value)


def _oauth_get(host, path, headers, timeout=5, *, body=None):
    try:
        conn = http.client.HTTPSConnection(host, timeout=min(timeout, 5))
        conn.set_debuglevel(0)
        try:
            if body is None:
                conn.request('GET', path, headers=headers)
            else:
                conn.request('POST', path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                return None, 'HTTP %d' % response.status
            body = response.read(65537)
        finally:
            conn.close()
    except (TimeoutError, socket.timeout):
        return None, 'timeout'
    except Exception:
        return None, 'request failed'
    if len(body) > 65536:
        return None, 'response too large'
    try:
        return json.loads(body), None
    except (ValueError, RecursionError):
        return None, 'invalid response'


def read_codex_oauth_quota(access_token, account_id=None):
    def error(reason):
        return [_probe_error('codex-local', reason, provider='codex')]

    if not _valid_header(access_token) or (account_id and not _valid_header(account_id)):
        return error('invalid credentials')
    headers = {'Authorization': 'Bearer ' + access_token}
    if account_id:
        headers['ChatGPT-Account-Id'] = account_id
    payload, reason = _oauth_get('chatgpt.com', '/backend-api/wham/usage', headers)
    if reason:
        return error(reason)
    try:
        limits = payload['rate_limit']
        entries = []
        for slot in ('primary', 'secondary'):
            window = limits.get(slot + '_window')
            if window is None:
                continue
            used = window.get('used_percent')
            if type(used) not in (int, float) or not 0 <= used <= 100:
                return error('invalid response')
            reset = window.get('reset_at')
            if reset is not None:
                if type(reset) not in (int, float) or _parse_ts(reset) is None:
                    return error('invalid response')
                reset = _format_ts(reset)
            seconds = window.get('limit_window_seconds')
            label = slot
            if type(seconds) in (int, float) and seconds > 0:
                label = {18000: '5h', 604800: 'weekly'}.get(seconds) or '%dm' % (seconds // 60)
            entries.append(dict(name='codex-local', status='ok', provider='codex',
                                label=label, remaining_percent=100 - used, reset_at=reset))
        return entries or error('invalid response')
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return error('invalid response')


def read_claude_local_quota(claude_home=None, *, access_token=None):
    def error(reason):
        return [_probe_error('claude-local', reason, provider='claude')]

    if access_token is None:
        access_token, reason = _claude_credentials(claude_home)
        if not access_token:
            return error(reason) if reason else []
    if not _valid_header(access_token):
        return error('invalid credentials')
    payload, reason = _oauth_get('api.anthropic.com', '/api/oauth/usage', {
        'Authorization': 'Bearer ' + access_token, 'anthropic-beta': 'oauth-2025-04-20'})
    if reason:
        return error(reason)
    try:
        entries = []
        for key, label in (('five_hour', '5h'), ('seven_day', 'weekly')):
            window = payload.get(key)
            if window is None:
                continue
            used = window.get('utilization')
            if type(used) not in (int, float) or not 0 <= used < float('inf'):
                return error('invalid response')
            reset = window.get('resets_at')
            if reset is not None:
                if not isinstance(reset, str) or _parse_ts(reset) is None:
                    return error('invalid response')
                reset = _format_ts(reset)
            entries.append(dict(name='claude-local', provider='claude', status='ok',
                                label=label, remaining_percent=max(0, 100 - used), reset_at=reset))
        return entries or error('invalid response')
    except Exception:
        return error('invalid response')


# The agy and grok schemas follow Paseo's Apache 2.0 usage sources.
def read_agy_local_quota(agy_home=None, timeout=15, env=None):
    def error(reason):
        return [_probe_error('agy-local', reason, provider='agy')]

    if agy_home is not None and not Path(agy_home).is_dir():
        return []
    try:
        exe = resolve_safe_executable('agy', env=env)
        if not exe:
            return []
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if sys.platform == 'win32' else 0
        child_env = clean_env(env)
        if agy_home is not None:
            child_env = {**child_env, 'ANTIGRAVITY_HOME': str(Path(agy_home))}
        result = subprocess.run([exe, 'usage', '--json'], capture_output=True, text=True,
                                encoding='utf-8', errors='replace',
                                timeout=min(timeout, 15), check=False, env=child_env,
                                creationflags=flags)
    except FileNotFoundError:
        return []
    except subprocess.TimeoutExpired:
        return error('timeout')
    except (OSError, ValueError):
        return error('request failed')
    try:
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            return error('invalid response')
        if any(re.search(r'GEMINI_API_KEY|api key', str(payload.get(key)), re.I)
               for key in ('error', 'response')):
            return []
        if result.returncode or payload.get('status') != 'SUCCESS':
            return error('request failed')
        groups = payload.get('command', {}).get('data', {}).get('groups', [])
    except (ValueError, TypeError, AttributeError, RecursionError):
        return error('invalid response')
    if not isinstance(groups, list):
        return error('invalid response')
    entries = []
    for group in groups:
        buckets = group.get('buckets', []) if isinstance(group, dict) else []
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict) or bucket.get('disabled') is True:
                continue
            frac = bucket.get('remaining_fraction')
            if type(frac) not in (int, float) or not 0 <= frac <= 1:
                continue
            reset = None
            raw = bucket.get('reset_time')
            if raw not in (None, ''):
                ts = _parse_ts(raw)
                if ts is None or isinstance(raw, bool):
                    continue
                if ts.timestamp() > 0:
                    reset = _format_ts(ts)
            label = next((value for value in (bucket.get('id'), bucket.get('window'), bucket.get('name'))
                          if isinstance(value, str) and value.strip()), None)
            remaining = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
            entries.append(dict(name='agy-local', status='ok', provider='agy', label=label,
                                remaining_percent=remaining, reset_at=reset))
    return entries


def _grok_token(grok_home, env):
    if grok_home is None:
        for source in (env or {}, os.environ):
            token = source.get('GROK_API_KEY') or source.get('GROK_TOKEN')
            if token:
                return token
        grok_home = Path.home() / '.grok'
    auth = json.loads((Path(grok_home) / 'auth.json').read_bytes())
    token = auth.get('access_token')
    if isinstance(token, str) and token:
        return token
    for name in sorted(auth, key=lambda key: not key.startswith('https://auth.x.ai::')):
        item = auth[name]
        if isinstance(item, dict) and isinstance(item.get('key'), str) and item['key']:
            return item['key']
    return None


def read_grok_local_quota(grok_home=None, timeout=15, env=None):
    def error(reason):
        return [_probe_error('grok-local', reason, provider='grok')]

    def numeric(value):
        return type(value) in (int, float) and -float('inf') < value < float('inf')

    try:
        token = _grok_token(grok_home, env)
        if not isinstance(token, str) or not re.fullmatch(r'[!-~]+', token):
            return error('invalid credentials')
    except FileNotFoundError:
        return []
    except Exception:
        return error('invalid credentials')

    try:
        conn = http.client.HTTPSConnection('cli-chat-proxy.grok.com', timeout=min(timeout, 15))
        conn.set_debuglevel(0)
        try:
            conn.request('GET', '/v1/billing?format=credits', headers={
                'Authorization': 'Bearer ' + token, 'X-XAI-Token-Auth': 'xai-grok-cli',
                'Accept': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                return error('HTTP %d' % response.status)
            body = response.read(65537)
        finally:
            conn.close()
    except (TimeoutError, socket.timeout):
        return error('timeout')
    except Exception:
        return error('request failed')

    try:
        if len(body) > 65536:
            return error('response too large')
        payload = json.loads(body)
        config = payload.get('config')
        used_pct = config.get('creditUsagePercent')
        if not numeric(used_pct) or not 0 <= used_pct <= 100:
            limit = config.get('monthlyLimit', {}).get('val')
            spent = config.get('used')
            used = spent.get('val') if isinstance(spent, dict) else None
            if not numeric(used):
                used = payload.get('usage', {}).get('creditUsage')
            if not numeric(limit) or limit <= 0 or not numeric(used):
                return error('invalid response')
            used_pct = used / limit * 100
            if not numeric(used_pct):
                return error('invalid response')
        remaining = round(max(0.0, min(100.0, 100.0 - float(used_pct))), 1)
        period = config.get('currentPeriod') or {}
        label = {'USAGE_PERIOD_TYPE_WEEKLY': 'weekly',
                 'USAGE_PERIOD_TYPE_MONTHLY': 'monthly'}.get(period.get('type'), 'current')
        reset = period.get('end')
        if reset in (None, ''):
            reset = None
        elif not isinstance(reset, str) or _parse_ts(reset) is None:
            return error('invalid response')
        else:
            reset = _format_ts(reset)
        return [dict(name='grok-local', status='ok', provider='grok', label=label,
                     remaining_percent=remaining, reset_at=reset)]
    except Exception:
        return error('invalid response')


def _matches_quota_provider(entry, provider, strict):
    if entry.get('provider'):
        return entry['provider'] == provider
    # A failed probe may have been relying on its output to identify the provider.
    return entry.get('name') == provider or (strict and entry.get('status') != 'ok')


def _quota_data_issue(entry, reset, now):
    if entry.get('remaining_percent') is None and _numeric(entry.get('balance')):
        return ''
    if entry.get('reset_at') is not None and (not reset or reset <= now):
        return 'quota data is stale'
    left = entry.get('remaining_percent')
    if type(left) not in (int, float) or not 0 <= left <= 100:
        return 'quota data unavailable'
    return ''


def _matches_account(entry, account, strict):
    return ((entry.get('account') or None) == (account or None) or
            (strict and not entry.get('provider') and not entry.get('account')
             and entry.get('status') != 'ok'))


def check_quota(entries, provider, maximum=None, *, account=None):
    """Return a stop reason and a non-blocking lookup warning."""
    now = _utcnow()
    failure = ''
    lookup_error = ''
    found = False
    builtin_ok = False
    builtin_error = ''
    for entry in entries:
        if not _matches_account(entry, account, maximum is not None):
            continue
        if not _matches_quota_provider(entry, provider, maximum is not None):
            continue
        builtin = (provider in ('claude', 'codex', 'agy', 'grok', 'codebuddy', 'deepseek')
                   and entry.get('name') == provider + '-local')
        if entry.get('status') != 'ok':
            detail = str(entry.get('error', ''))
            if not re.fullmatch(r'HTTP [0-9]{3}|timeout|invalid credentials|invalid response|'
                                r'request failed|keychain unavailable|response too large', detail):
                detail = ''
            lookup_error = f'{provider} quota lookup failed' + (f': {detail}' if detail else '')
            if builtin:
                builtin_error = lookup_error
            continue
        reset = _parse_ts(entry.get('reset_at'))
        issue = _quota_data_issue(entry, reset, now)
        if issue:
            failure = f'{provider} {issue}'
            if builtin:
                builtin_error = failure
            continue
        found = True
        if builtin:
            builtin_ok = True
        left = entry.get('remaining_percent')
        if left is None:
            if entry.get('is_available') is False or entry['balance'] <= 0:
                return f'{provider} balance exhausted', ''
            continue
        label = str(entry.get('label') or '').lower()
        limit = maximum
        if limit is None:
            if label in ('weekly', '7d', 'seven_day', 'secondary') or label.endswith(('-weekly', ' weekly')):
                limit = 95 if reset and reset - now <= timedelta(hours=24) else 90
            else:
                limit = 90
        if 100 - left >= limit:
            return f'{provider} quota reached ({100 - left:g}% used, limit {limit:g}%)', ''
    warning = failure or lookup_error
    if maximum is not None:
        if builtin_error:
            return builtin_error, ''
        if not found or (warning and not builtin_ok):
            return warning or f'{provider} quota data missing', ''
    return '', warning


_HOME_KEYS = {'codex': 'CODEX_HOME', 'claude': 'CLAUDE_CONFIG_DIR', 'agy': None,
              'grok': 'GROK_HOME', 'pi': 'PI_CODING_AGENT_DIR'}
_PI_OAUTH = {'openai-codex': 'codex', 'anthropic': 'claude'}


@dataclass(repr=False)
class _Account:
    provider: str
    default: bool = False
    folders: list = field(default_factory=list)
    names: set = field(default_factory=set)
    linked: set = field(default_factory=set)
    token: str = None
    tokens: list = field(default_factory=list, repr=False)
    account_id: str = None
    pi: bool = False
    error: str = None
    masked_email: str = None
    credentials_checked: bool = False
    api_base: str = None
    key: str = None


def _canonical(path, home):
    try:
        path = Path(path).expanduser().resolve()
        if home is None or path.is_relative_to(Path(home).resolve()):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _auth(folder):
    try:
        data = json.loads((folder / 'auth.json').read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _mask_email(raw):
    if not isinstance(raw, str) or not raw.isprintable() or re.search(r'\s', raw):
        return None
    local, _, domain = raw.partition('@')
    if not local or not domain or '@' in domain:
        return None
    prefix = local[:2] if len(local) >= 4 else local[:1] if len(local) >= 2 else ''
    suffix = local[-1:] if len(local) >= 3 else ''
    return prefix + '***' + suffix + '@' + domain


def _credit_env(home, env, profile):
    options = profile.get('env')
    base = os.environ if home is None else {}
    return {**base, **(env or {}), **(options if isinstance(options, dict) else {})}


def _is_file(path):
    try:
        return bool(path and path.is_file())
    except OSError:
        return False


def _codebuddy_path(home, env):
    root = Path(home) if home is not None else Path.home()
    override = env.get('CODEBUDDY_AUTH_FILE_PATH') or env.get('CODEBUDDY_AUTH_STORE')
    if override:
        folder = _canonical(override, home) if isinstance(override, str) else None
        if not folder or _is_file(folder):
            return folder
    else:
        if sys.platform == 'darwin':
            base = root / 'Library/Application Support'
        elif sys.platform == 'win32':
            base = env.get('LOCALAPPDATA') or root / 'AppData/Local'
        else:
            base = env.get('XDG_DATA_HOME') or root / '.local/share'
        if not isinstance(base, (str, Path)):
            return None
        folder = Path(base) / 'CodeBuddyExtension/Data/Public/auth'
    return _canonical(folder / 'Tencent-Cloud.coding-copilot.info', home)


def _codebuddy_host(value, *, url=False):
    if not isinstance(value, str):
        return None
    pattern = r'https://' if url else r'(?:https://)?'
    match = re.fullmatch(pattern + r'((?:[a-z0-9-]+\.)*(?:codebuddy|workbuddy)\.(?:ai|cn))/?',
                         value.lower(), re.ASCII)
    return match.group(1) if match else None


def _credit_number(value):
    if type(value) not in (str, int, float):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if _numeric(number) else None


def _codebuddy_credits(data):
    for pool in (data.get('Packages'), data.get('CreditGroups'), [data]):
        if not isinstance(pool, list):
            continue
        total = left = 0
        for item in pool:
            if not isinstance(item, dict):
                continue
            capacity = _credit_number(item.get('CycleTotalCapacity'))
            remaining = _credit_number(item.get('CycleRemainCapacity'))
            if capacity is not None and capacity > 0 and remaining is not None:
                total += capacity
                left += max(0, min(capacity, remaining))
        fields = _credit_fields(dict(credits_remaining=left, credits_total=total))
        if fields:
            return fields
    return _credit_fields(dict(balance=_credit_number(data.get('TotalCredits')), unit='credits'))


def _codebuddy_rows(path, api_base):
    def error(reason):
        return [_probe_error('codebuddy-local', reason, provider='codebuddy')]

    try:
        info = json.loads(path.read_bytes())
        auth = info['auth']
        token = auth['accessToken']
        host = _codebuddy_host(auth.get('domain', 'www.codebuddy.ai'))
        if not host or not _valid_header(token):
            return error('invalid credentials')
        api_base = (api_base or '').strip() or None
        if api_base:
            host = _codebuddy_host(api_base, url=True)
            if not host:
                return error('invalid credentials')
        headers = {'Authorization': 'Bearer ' + token, 'X-Client-Platform': 'web',
                   'Content-Type': 'application/json', 'Accept': 'application/json'}
        account = info.get('account')
        if not isinstance(account, dict):
            account = {}
        user = account.get('userId') or account.get('userID') or account.get('user_id') or account.get('id')
        if type(user) in (str, int) and _valid_header(str(user)):
            headers['X-User-Id'] = str(user)
        masked = _mask_email(account.get('email'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return error('invalid credentials')
    payload, reason = _oauth_get(host, '/billing/meter/get-user-resource-summary', headers, body=b'{}')
    if reason:
        return error(reason)
    if not isinstance(payload, dict) or payload.get('code') not in (None, 0):
        return error('invalid response')
    data = payload.get('data')
    if not isinstance(data, dict):
        return error('invalid response')
    fields = _codebuddy_credits(data)
    if not fields:
        return error('invalid response')
    if masked:
        fields['account_email'] = masked
    return [dict(provider='codebuddy', name='codebuddy-local', status='ok',
                 label=None, reset_at=None, **fields)]


def _deepseek_key(home, env):
    key = env.get('DEEPSEEK_API_KEY')
    if key:
        return key if _valid_header(key) else None
    root = Path(home) if home is not None else Path.home()
    directory = env.get('DSH_HOME') or root / '.dsh'
    folder = _canonical(directory, home) if isinstance(directory, (str, Path)) else None
    path = _canonical(folder / '.env', home) if folder else None
    if _is_file(path):
        try:
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                match = re.fullmatch(r'''\s*(?:export\s+)?DEEPSEEK_API_KEY\s*=\s*(['"]?)([^\s'"#]+)\1\s*(?:#.*)?''', line)
                if match and _valid_header(match[2]):
                    return match[2]
        except (OSError, ValueError):
            pass
    return None


def _deepseek_rows(key):
    payload, reason = _oauth_get('api.deepseek.com', '/user/balance',
                                 {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'})
    if isinstance(payload, dict) and isinstance(payload.get('is_available'), bool):
        available = payload['is_available']
        infos = payload.get('balance_infos')
        rows = []
        for info in infos if isinstance(infos, list) else []:
            if not isinstance(info, dict):
                continue
            currency = _short_label(info.get('currency'))
            balance = _credit_number(info.get('total_balance'))
            if currency and balance is not None:
                rows.append(dict(provider='deepseek', name='deepseek-local', status='ok', label=None,
                                 reset_at=None, remaining_percent=None, balance=balance,
                                 currency=currency, is_available=available))
        if rows:
            # A funded currency can pay even when another currency is exhausted.
            return [row for row in rows if row['balance'] > 0] or rows
    return [_probe_error('deepseek-local', reason or 'invalid response', provider='deepseek')]


def _patch_provider(path):
    """Accept only block-style id/config/provider. Empty means no model override."""
    if not _is_file(path):
        return None
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines()
    except (OSError, ValueError):
        return None
    item = config = child = None
    provider = ''
    seen = started = False
    for raw in lines:
        line = re.sub(r'(^|\s)#.*', '', raw).rstrip()
        if not line:
            continue
        text = line.lstrip(' ')
        indent = len(line) - len(text)
        if text == '---' and not started:
            started = True
            continue
        started = True
        if ('\t' in line or not re.fullmatch(r'(?:- )?[\w-]+:(?: +.*)?', text)
                or re.search(r': +[&*!|>{\[]', text)):
            return None
        if item is not None and indent <= item:
            item = config = child = None
        if 'agent-default-model' in text:
            if seen or not re.fullmatch(r'''- id:\s+(['"]?)agent-default-model\1''', text):
                return None
            seen, item = True, indent
        elif item is not None:
            if indent == item + 2:
                if text == 'config:':
                    if config is not None or provider:
                        return None
                    config = indent
                else:
                    config = child = None
                    if not re.fullmatch(r'[\w-]+:.*', text) or text.startswith(('config:', 'id:')):
                        return None
            elif config is not None and indent > config:
                child = child or indent
                if indent < child:
                    return None
                if indent == child:
                    match = re.fullmatch(r'''provider:\s+(['"]?)([\w-]+)\1''', text)
                    if match and not provider:
                        provider = match[2]
                    elif not re.fullmatch(r'[\w-]+:.*', text) or text.startswith('provider:'):
                        return None
            else:
                return None
    return provider if provider or not seen else None


def _dsh_official(profile, home, key):
    args = profile.get('args') or []
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return False
    model = profile.get('model')
    if model:
        if not isinstance(model, str):
            return False
        patch = model.lower().endswith(('.yaml', '.yml')) or '/' in model or '\\' in model
        if not patch:
            if home is not None and not _canonical(Path(home) / 'profiles.json', home):
                return False
            try:
                template = load_providers(home).get('dsh', {}).get('model_args', [])
            except (ProfileError, OSError, ValueError):
                return False
            patch = '--patch' in template or '--patch={model}' in template
        if patch:
            args = ['--patch', model, *args]
    provider = ''
    for index, arg in enumerate(args):
        if arg.split('=', 1)[0] in ('--provider', '--'):
            return False
        if arg.split('=', 1)[0] != '--patch':
            continue
        file = arg.partition('=')[2] if '=' in arg else (args[index + 1] if index + 1 < len(args) else '')
        if not file or file.startswith('-'):
            return False
        value = _patch_provider(_canonical(file, home))
        if value is None or (value and provider):
            return False
        provider = provider or value
    return provider == 'deepseek-official' or (not provider and bool(key))


def _claude_identity(uuid, org, email):
    masked = _mask_email(email)
    if not all(isinstance(value, str) and value.strip() for value in (uuid, org)):
        return None, masked
    return hashlib.sha256(f'{uuid}:{org}'.encode()).digest(), masked


def _local_claude_profile(folder, home):
    if folder is None and home is not None:
        return None, None
    path = _canonical((folder if folder is not None else Path.home()) / '.claude.json', home)
    if path:
        try:
            info = json.loads(path.read_bytes())['oauthAccount']
            return _claude_identity(info.get('accountUuid'), info.get('organizationUuid'), info.get('emailAddress'))
        except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
            pass
    return None, None


def _read_claude_profile(access_token, timeout=5):
    if not _valid_header(access_token):
        return None, None
    payload, reason = _oauth_get('api.anthropic.com', '/api/oauth/profile', {
        'Authorization': 'Bearer ' + access_token, 'anthropic-beta': 'oauth-2025-04-20'}, timeout)
    if not reason:
        try:
            info = payload['account']
            digest, masked = _claude_identity(info.get('uuid'), (payload.get('organization') or {}).get('uuid'),
                                              info.get('email'))
            if digest:
                return digest, masked
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    return None, None


def _codex_identity(token):
    # Unverified claims are used only for grouping, never for authentication.
    try:
        _, encoded, _ = token.split('.')
        claims = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        profile = claims.get('https://api.openai.com/profile')
        masked = _mask_email(profile.get('email') if isinstance(profile, dict) else None) or _mask_email(claims.get('email'))
        auth = claims.get('https://api.openai.com/auth', {})
        def claim(*keys):
            for key in keys:
                for source in (auth, claims):
                    value = source.get(key)
                    if isinstance(value, str) and value.strip():
                        return value
        user = claim('chatgpt_user_id', 'user_id', 'sub')
        workspace = claim('chatgpt_account_id', 'accountId', 'account_id')
        if user and workspace:
            return hashlib.sha256(json.dumps([user, workspace]).encode()).digest(), masked
        return None, masked
    except (AttributeError, ValueError, RecursionError):
        return None, None


def _pi_provider(profile):
    args = profile.get('args') or []
    if not isinstance(args, list) or any(not isinstance(arg, str) or arg.split('=', 1)[0]
            in ('--model', '--provider', '--api-key') for arg in args):
        return None
    model = profile.get('model')
    if isinstance(model, str):
        for prefix, provider in _PI_OAUTH.items():
            if model.startswith(prefix + '/'):
                return provider
    return None


def _quota_profiles(home):
    profiles = {}
    preferred = None
    if home is not None and not _canonical(Path(home) / 'profiles.json', home):
        return profiles, preferred
    try:
        profiles = {n: p for n, p in load_profiles(home).items() if isinstance(p, dict)}
        # load_profiles omits the global default. No project_dir is supplied.
        if profiles:
            preferred = resolve_profile(home=home, profiles=profiles)['name']
    except (ProfileError, OSError, ValueError, TypeError):
        pass
    return profiles, preferred


def _quota_folders(profiles, home, env):
    root = Path(home) if home is not None else Path.home()
    environment = env if env is not None else (os.environ if home is None else {})
    folders = {}
    defaults = {}
    implicit = set()
    for provider, variable in _HOME_KEYS.items():
        if provider == 'pi' and not any(p.get('provider') == 'pi' for p in profiles.values()):
            continue
        base = root / ('.pi/agent' if provider == 'pi' else '.' + provider)
        supplied = environment.get(variable) if variable else None
        if home is None and not supplied:
            implicit.add(provider)
        if home is None and supplied and provider != 'pi':
            base = supplied
        defaults[provider] = _canonical(base, home)
        folders[provider] = {defaults[provider]: set()} if defaults[provider] else {}
        if provider == 'pi' and supplied:
            defaults[provider] = _canonical(supplied, home)
    for name, profile in profiles.items():
        provider = profile.get('provider', 'claude')
        if not isinstance(provider, str) or provider not in folders:
            continue
        options = profile.get('env')
        override = options.get(_HOME_KEYS[provider]) if isinstance(options, dict) else None
        path = _canonical(override, home) if isinstance(override, str) and override else defaults[provider]
        if path:
            if provider == 'claude' and isinstance(override, str) and override and path == defaults[provider]:
                implicit.discard(provider)
            folders[provider].setdefault(path, set()).add(name)

    if home is not None:
        files = {'codex': ('auth.json', 'sessions'), 'claude': ('.credentials.json',),
                 'pi': ('auth.json',), 'grok': ('auth.json',)}
        for provider, paths in folders.items():
            for path in list(paths):
                if any(not _canonical(path / f, home) for f in files.get(provider, ())):
                    del paths[path]
                # agy ignores ANTIGRAVITY_HOME. Never launch it from an isolated home.
                elif provider == 'agy' and path.is_dir():
                    del paths[path]
    return folders, defaults, implicit


def _pi_credentials(paths):
    for path, names in paths.items():
        auth = _auth(path)
        for prefix, upstream in _PI_OAUTH.items():
            item = auth.get(prefix)
            if (isinstance(item, dict) and item.get('type') == 'oauth'
                    and _valid_header(item.get('access'))):
                yield upstream, names, item


def _global_probe_config(home):
    if home is not None and not _canonical(Path(home) / 'profiles.json', home):
        return []
    config = load_usage_probes(home=home)
    return [] if config is None else config


def _credit_accounts(profiles, home, env):
    defaults = _credit_env(home, env, {})
    default_path = _codebuddy_path(home, defaults)
    default_key = _deepseek_key(home, defaults)
    accounts = {}
    if _is_file(default_path):
        accounts['codebuddy', default_path] = _Account('codebuddy', default=True, folders=[default_path],
                                                     api_base=defaults.get('CODEBUDDY_USAGE_API_BASE'))
    if default_key:
        accounts['deepseek', default_key] = _Account('deepseek', default=True, token=default_key)
    for name, profile in profiles.items():
        provider = profile.get('provider')
        if provider not in ('codebuddy', 'dsh'):
            continue
        options = _credit_env(home, env, profile)
        if provider == 'codebuddy':
            path = _codebuddy_path(home, options)
            if not path:
                continue
            account = accounts.setdefault(('codebuddy', path), _Account(
                'codebuddy', default=path == default_path, folders=[path]))
            api_base = options.get('CODEBUDDY_USAGE_API_BASE')
            if isinstance(api_base, str) and api_base.strip():
                account.api_base = api_base.strip()
        else:
            key = _deepseek_key(home, options)
            if not _dsh_official(profile, home, key):
                continue
            account = accounts.setdefault(('deepseek', key), _Account(
                'deepseek', default=key == default_key, token=key))
        account.names.add(name)
        account.linked.add(name)
    return accounts.values()


def _discover_accounts(home, env, *, codex_only=False, probe_config=None):
    profiles, preferred = _quota_profiles(home)
    if not codex_only and probe_config is None:
        try:
            probe_config = _global_probe_config(home)
        except (OSError, ProfileError):
            probe_config = []
    scoped = {_profile_name(spec.get('profile')) for spec in _normalize_probe_specs(probe_config)
              if isinstance(spec, dict)}
    targets = {name: (p.get('provider', 'claude'), name if name in scoped else None) for name, p in profiles.items()
               if isinstance(p.get('provider', 'claude'), str)}
    folders, defaults, implicit = _quota_folders(profiles, home, env)
    pi_tokens = list(_pi_credentials(folders.pop('pi', {})))
    accounts = []
    identities = {}

    # Collect local identities first, so duplicate tokens never need a profile request.
    claude_credentials = {}
    claude_profiles = {item['access']: (None, None) for p, _, item in pi_tokens if p == 'claude'}
    paths = folders.get('claude', {})
    if not codex_only and (len(paths) > 1 or claude_profiles or defaults.get('claude') not in paths):
        for path in paths:
            folder = None if 'claude' in implicit and path == defaults['claude'] else path
            token, error = _claude_credentials(folder)
            claude_credentials[path] = token, error
            if token:
                digest, masked = _local_claude_profile(folder, home)
                previous, email = claude_profiles.get(token, (None, None))
                claude_profiles[token] = previous or digest, email or masked
        if len(claude_profiles) > 1:
            for token, (digest, masked) in claude_profiles.items():
                if not digest:
                    digest, email = _read_claude_profile(token)
                    claude_profiles[token] = digest, masked or email

    def group(provider, token, id_token=None):
        identity = masked = None
        if provider == 'codex':
            identity, masked = _codex_identity(token)
            if not masked and id_token:
                _, masked = _codex_identity(id_token)
        elif provider == 'claude' and token:
            identity, masked = claude_profiles[token]
            if not identity:
                identity = ('token', hashlib.sha256(token.encode()).digest())
        account = identities.get((provider, identity))
        if account is None:
            account = _Account(provider)
            accounts.append(account)
            if identity:
                identities[provider, identity] = account
        if provider == 'claude' and token and token not in account.tokens:
            account.tokens.append(token)
        account.masked_email = account.masked_email or masked
        return account

    for provider, paths in folders.items():
        if codex_only and provider != 'codex':
            continue
        compare = len(paths) > 1 or any(upstream == provider for upstream, _, _ in pi_tokens)
        for path, names in paths.items():
            default = path == defaults[provider]
            folder = path
            if default:
                if home is not None:
                    folder = Path(home) / ('.' + provider)
                elif provider in implicit:
                    folder = None
            token = id_token = account_id = error = None
            if provider == 'codex':
                item = _auth(path).get('tokens')
                if isinstance(item, dict):
                    id_token = item.get('id_token')
                    if _valid_header(item.get('access_token')):
                        token = item['access_token']
                        account_id = item.get('account_id') or item.get('accountId')
            elif provider == 'claude':
                token, error = claude_credentials.get(path, (None, None))
            account = group(provider, token, id_token)
            if provider == 'claude' and not compare:
                _, account.masked_email = _local_claude_profile(folder, home)
            account.default |= default
            account.names.update(names)
            account.linked.update(names)
            account.folders.append(folder)
            account.credentials_checked = compare or not default
            if not account.token:
                account.token, account.account_id, account.error = token, account_id, error

    for upstream, names, item in pi_tokens:
        if codex_only and upstream != 'codex':
            continue
        account = group(upstream, item['access'])
        if not account.pi and (upstream != 'claude' or not account.token):
            account.token = item['access']
            account.account_id = item.get('accountId') or item.get('account_id') or account.account_id
        account.pi = True
        linked = {n for n in names if _pi_provider(profiles[n]) == upstream}
        account.linked.update(linked)
        account.names.update(linked or names)

    if not codex_only:
        accounts.extend(_credit_accounts(profiles, home, env))
    labels = {}
    for account in accounts:
        names = sorted(account.names, key=lambda n: (n != preferred, n))
        if not account.default:
            account.key = names[0] if names else 'pi'
            while not names and account.key in profiles:
                account.key += '-default'
        target = account.provider, account.key
        for name in account.linked:
            targets[name] = target
        for name in names:
            label = _short_label(profiles[name].get('account_label'))
            if label:
                labels[target] = label
                break
    for name, target in targets.items():
        label = _short_label(profiles[name].get('account_label'))
        if label:
            labels.setdefault(target, label)
    order = {provider: i for i, provider in enumerate(dict.fromkeys(a.provider for a in accounts))}
    accounts.sort(key=lambda a: (order[a.provider], not a.default))
    return accounts, targets, labels


def resolve_quota_target(profile_name, home=None, env=None, *, fallback_provider=None, targets=None):
    if targets is None:
        _, targets, _ = _discover_accounts(home, env)
    if profile_name in targets:
        return targets[profile_name]
    spec = profile_name or 'claude'
    if spec.startswith(('dsh/', 'dsh:')):
        provider, model = 'dsh', spec[4:]
    else:
        provider, model = _parse_spec(spec)
        provider = fallback_provider or provider
    if provider == 'dsh' and 'dsh' not in targets:
        key = _deepseek_key(home, _credit_env(home, env, {}))
        if _dsh_official({'model': model}, home, key):
            return 'deepseek', None
    return provider, None


def _usable_windows(rows):
    now = _utcnow()
    return bool(rows) and all(r.get('status') == 'ok' and not _quota_data_issue(
        r, _parse_ts(r.get('reset_at')), now) for r in rows)


def _local_windows(account, estimate=False):
    first = []
    for folder in account.folders:
        options = {'estimate_reset': True} if estimate else {}
        rows = read_codex_local_quota(*(() if folder is None else (folder,)), **options)
        if _usable_windows(rows):
            return rows
        first = first or rows
    return first


def _read_account(account, timeout, env, *, home=None):
    provider = account.provider
    if provider == 'codebuddy':
        return _codebuddy_rows(account.folders[0], account.api_base)
    if provider == 'deepseek':
        return _deepseek_rows(account.token) if account.token else []
    if provider == 'codex':
        if account.pi:
            live = read_codex_oauth_quota(account.token, account.account_id)
            if _usable_windows(live):
                return [dict(r, _oauth=True) for r in live]
        local = _local_windows(account)
        if _usable_windows(local):
            return local
        if account.pi:
            return [dict(r, _oauth=True) for r in live]
        if not account.default and account.token:
            return [dict(r, _oauth=True) for r in read_codex_oauth_quota(account.token, account.account_id)]
        return local
    if provider == 'claude':
        if account.tokens:
            first = None
            for token in account.tokens:
                rows = read_claude_local_quota(access_token=token)
                if rows and all(row.get('status') == 'ok' for row in rows):
                    return rows
                if first is None:
                    first = rows
            return first
        if account.error:
            return [_probe_error('claude-local', account.error, provider='claude')]
        folder = account.folders[0]
        if (home is None and sys.platform == 'darwin' and folder is not None
                and not (folder / '.credentials.json').exists()):
            return [_probe_error('claude-local', 'keychain unavailable', provider='claude')]
        if account.credentials_checked:
            return []
        reader, options = read_claude_local_quota, {}
    else:
        reader = read_agy_local_quota if provider == 'agy' else read_grok_local_quota
        options = {'timeout': timeout, 'env': env}
    folder = account.folders[0]
    return reader(*(() if folder is None else (folder,)), **options)


def _apply_labels(results, labels, accounts):
    emails = {(a.provider, a.key): a.masked_email for a in accounts if a.masked_email}
    groups = {}
    for row in results:
        provider = row.get('provider')
        if isinstance(provider, str):
            groups.setdefault((provider, row.get('account')), []).append(row)
    for target, rows in groups.items():
        label = next((r['account_label'] for r in rows if r.get('account_label')), labels.get(target))
        for row in rows:
            if label:
                row['account_label'] = label
            if target in emails:
                row['account_email'] = emails[target]
    return results


def with_codex_local_resets(probes, home=None, env=None):
    """Estimate expired local windows for display without replacing live results."""
    accounts, _, labels = _discover_accounts(home, env, codex_only=True)
    results = [dict(p) for p in probes]
    for account in accounts:
        if account.provider != 'codex' or not account.folders:
            continue
        rows = [r for r in results if r.get('provider') == 'codex' and r.get('account') == account.key]
        if any(r.get('_oauth') or (r.get('name') != 'codex-local' and r.get('status') == 'ok'
                                   and r.get('remaining_percent') is not None) for r in rows):
            continue
        try:
            estimated = _local_windows(account, estimate=True)
        except Exception:
            continue
        if not estimated:
            continue
        old = [r for r in rows if r.get('name') == 'codex-local']
        index = results.index(old[0]) if old else next((i for i, r in enumerate(results)
                if r.get('name') in ('claude-local', 'agy-local', 'grok-local')), len(results))
        results = [r for r in results if r not in old]
        results[index:index] = [dict(r, account=account.key) if account.key else r for r in estimated]
    return _apply_labels(results, labels, accounts)


def _route_dsh_probes(config, rows, accounts, targets, labels):
    """Route by the reported provider, preserving the official account for DeepSeek rows."""
    names = {name for name, (provider, _) in targets.items() if provider == 'dsh'}
    for account in accounts:
        if account.provider == 'deepseek':
            names.update(account.linked)
    bound = set()
    balances = set()
    for spec, row in zip(_normalize_probe_specs(config), rows):
        name = _profile_name(spec.get('profile')) if isinstance(spec, dict) else None
        if not name:
            continue
        # run_usage_probes keeps the configured provider hint on failure only.
        if row.get('provider') == 'dsh' and (name in names or name not in targets):
            row['account'] = name
            target = ('dsh', name)
            if targets.get(name) in labels:
                labels.setdefault(target, labels[targets[name]])
            targets[name] = target
            bound.add(name)
        elif (row.get('provider') == 'deepseek' and name in names
              and targets[name][0] == 'deepseek'):
            bound.add(name)
            balances.add(targets[name][1])
    if any(row.get('provider') == 'dsh' and not row.get('account') for row in rows):
        targets.setdefault('dsh', ('dsh', None))
        for name in names - bound:
            targets[name] = ('dsh', None)
    return balances


def load_and_run_usage_probes(home=None, timeout=15, include_builtin=True, *, strict=False, env=None, targets_out=None):
    """Run global probes and fill missing quota data separately for each account."""
    results = []
    try:
        config = _global_probe_config(home)
    except Exception:
        config = []
        results.append(_probe_error('usage_probes', 'invalid response'))
    accounts, targets, labels = _discover_accounts(home, env, probe_config=config)
    external = run_usage_probes(config, timeout=timeout, env=env, targets=targets)
    balances = _route_dsh_probes(config, external, accounts, targets, labels)
    results.extend(external)
    if isinstance(targets_out, dict):
        targets_out.clear()
        targets_out.update(targets)
    if not include_builtin:
        return _apply_labels(results, labels, accounts)
    now = _utcnow()
    for account in accounts:
        provider = account.provider
        matching = [r for r in results if _matches_account(r, account.key, strict)
                    and _matches_quota_provider(r, provider, strict)]
        if strict:
            for entry in matching:
                if entry.get('name') == provider + '-local':
                    entry['name'] = 'user-' + entry['name']
        # An official profile's external quota does not replace its wallet balance.
        if (not (provider == 'deepseek' and account.key in balances)
                and any(r.get('status') == 'ok' and r.get('provider') == provider
                        and (r.get('remaining_percent') is not None or _numeric(r.get('balance'))) for r in matching)
                and not (strict and any(r.get('status') != 'ok' or
                         _quota_data_issue(r, _parse_ts(r.get('reset_at')), now) for r in matching))):
            continue
        try:
            rows = _read_account(account, timeout, env, home=home)
        except Exception:
            rows = [_probe_error(provider + '-local', 'invalid response', provider=provider)]
        results.extend(dict(r, account=account.key) if account.key else r for r in rows)
    return _apply_labels(results, labels, accounts)
