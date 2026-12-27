"""Profile loading and resolution for liteorche.

Configuration sources and precedence (highest first):
  1. Explicit CLI options (``explicit`` mapping / keyword overrides)
  2. Project-local ``<project_root>/.liteorche.json`` (safe keys only)
  3. User-global ``$LITEORCHE_HOME/profiles.json`` (default ``~/.liteorche``)
  4. Built-in defaults

Security hard rule: project-local configuration must never be able to point at
an executable, run external probes, relax permissions, or install hooks. Any
such key in the local file raises ``ProfileSecurityError`` and the whole local
file is ignored (never applied).

Standard library only, Python 3.9+.
"""

import copy
import json
import os
from pathlib import Path

HOME_ENV = "LITEORCHE_HOME"
GLOBAL_FILENAME = "profiles.json"
LOCAL_FILENAME = ".liteorche.json"

# Keys that project-local configuration is never allowed to set.
FORBIDDEN_LOCAL_KEYS = frozenset(
    {
        "executable",
        "command",
        "commands",
        "argv",
        "args",
        "extra_args",
        "usage_probes",
        "probes",
        "permission_mode",
        "permissions",
        "allow_dangerous",
        "dangerously_skip_permissions",
        "skip_permissions",
        "hooks",
        "hook",
        "env",
        "environment",
        "shell",
        "sandbox",
        "approval_mode",
    }
)

# Top-level metadata keys that are not profile entries.
RESERVED_TOP_LEVEL = frozenset(
    {"version", "default", "profile", "usage_probes", "settings", "probes"}
)

# Explicit allowlist for project-local configuration (security hard rule).
LOCAL_TOP_LEVEL_ALLOWED = frozenset({"version", "default", "profile", "profiles"})
LOCAL_PROFILE_ALLOWED = frozenset(
    {
        "provider",
        "model",
        "thinking",
        "notes",
        "description",
        "timeout",
    }
)

# Permission modes considered safe for a globally defined profile selected by a
# project-local default. Anything else (e.g. bypass, dangerously-skip) is denied.
SAFE_PERMISSION_MODES = frozenset(
    {"default", "plan", "safe", "ask", "readonly", "read-only"}
)

DEFAULT_PROFILE = {
    "provider": "claude",
    "model": None,
    "executable": None,
    "args": [],
    "permission_mode": "default",
    "allow_dangerous": False,
    "hooks": None,
    "env": {},
    "description": "",
}


class ProfileError(Exception):
    """Base error for profile loading/resolution."""


class ProfileSecurityError(ProfileError):
    """Raised when project-local config contains forbidden keys."""

    def __init__(self, key_path, message=None):
        self.key_path = key_path
        if message is None:
            message = (
                "project-local config may not set %r; move it to the user-global "
                "profiles.json" % (key_path,)
            )
        super().__init__(message)


def default_home():
    """Return the liteorche state home (``LITEORCHE_HOME`` or ``~/.liteorche``)."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".liteorche"


def _resolve_home(home):
    if home is None:
        return default_home()
    return Path(home).expanduser()


def _read_json(path):
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ProfileError("failed to read config %s: %s" % (path, exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProfileError("config %s must contain a JSON object" % (path,))
    return data


def _find_forbidden(value, prefix=""):
    """Recursively find the first forbidden key in a local config structure."""
    if isinstance(value, dict):
        for key, child in value.items():
            path = "%s.%s" % (prefix, key) if prefix else str(key)
            if str(key) in FORBIDDEN_LOCAL_KEYS:
                return path
            found = _find_forbidden(child, path)
            if found:
                return found
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            found = _find_forbidden(child, "%s[%d]" % (prefix, idx))
            if found:
                return found
    return None


def validate_local_config(doc):
    """Validate a project-local config document against the security hard rule.

    Project-local configuration uses an explicit allowlist: any unknown key
    (including all execution/permission keys) raises ``ProfileSecurityError``.
    """
    if not doc:
        return
    if not isinstance(doc, dict):
        raise ProfileError("project-local config must contain a JSON object")
    forbidden = _find_forbidden(doc)
    if forbidden:
        raise ProfileSecurityError(forbidden)
    for key in doc:
        if key not in LOCAL_TOP_LEVEL_ALLOWED:
            raise ProfileSecurityError(
                str(key),
                "project-local config key %r is not allowlisted" % (key,),
            )
    profiles = doc.get("profiles")
    if profiles is not None:
        if not isinstance(profiles, dict):
            raise ProfileError("project-local 'profiles' must be a JSON object")
        for name, override in profiles.items():
            if not isinstance(override, dict):
                raise ProfileError(
                    "project-local profile %r must be a JSON object" % (name,)
                )
            for key, value in override.items():
                path = "profiles.%s.%s" % (name, key)
                if key not in LOCAL_PROFILE_ALLOWED:
                    raise ProfileSecurityError(
                        path,
                        "project-local config key %r is not allowlisted" % (path,),
                    )
                if isinstance(value, (dict, list)):
                    raise ProfileSecurityError(
                        path,
                        "project-local config key %r must be a scalar value"
                        % (path,),
                    )


def _validate_local_against_global(local_doc, global_doc):
    """Validate local defaults/provider overrides against global profiles."""
    if not local_doc:
        return
    global_profiles = _extract_profiles(global_doc)
    local_profiles = _extract_profiles(local_doc)

    # Local defaults must never select a globally dangerous profile.
    for default_key in ("default", "profile"):
        name = local_doc.get(default_key)
        if not isinstance(name, str) or not name.strip():
            continue
        profile = global_profiles.get(name.strip())
        if not isinstance(profile, dict):
            continue
        if profile.get("allow_dangerous"):
            raise ProfileSecurityError(
                "%s.allow_dangerous" % default_key,
                "project-local default %r selects a dangerous global profile "
                "(allow_dangerous)" % (name.strip(),),
            )
        permission_mode = profile.get("permission_mode")
        if permission_mode is not None:
            mode = str(permission_mode).strip().lower()
            if mode and mode not in SAFE_PERMISSION_MODES:
                raise ProfileSecurityError(
                    "%s.permission_mode" % default_key,
                    "project-local default %r selects a global profile with "
                    "unsafe permission_mode %r" % (name.strip(), permission_mode),
                )
        profile_mode = profile.get("mode")
        if profile_mode is not None:
            mode_value = str(profile_mode).strip().lower()
            if mode_value and mode_value not in SAFE_PERMISSION_MODES:
                raise ProfileSecurityError(
                    "%s.mode" % default_key,
                    "project-local default %r selects a global profile with "
                    "unsafe mode %r" % (name.strip(), profile_mode),
                )
        for exec_key in ("args", "executable", "env", "hooks"):
            value = profile.get(exec_key)
            if value:
                raise ProfileSecurityError(
                    "%s.%s" % (default_key, exec_key),
                    "project-local default %r selects a global profile that "
                    "sets %r" % (name.strip(), exec_key),
                )

    # Local overrides may not change an existing global profile's provider.
    for name, override in local_profiles.items():
        base = global_profiles.get(name)
        if not isinstance(base, dict):
            continue
        if "provider" in override and override.get("provider") != base.get("provider"):
            raise ProfileSecurityError(
                "profiles.%s.provider" % name,
                "project-local config may not change provider of existing "
                "profile %r" % (name,),
            )


def _extract_profiles(doc):
    if not doc:
        return {}
    profiles = doc.get("profiles")
    if isinstance(profiles, dict):
        return copy.deepcopy(profiles)
    # Flat format: top-level keys (minus metadata) map to profiles.
    result = {}
    for key, value in doc.items():
        if key in RESERVED_TOP_LEVEL:
            continue
        if isinstance(value, dict):
            result[key] = copy.deepcopy(value)
    return result


def _deep_merge(base, override):
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _load_docs(home=None, project_dir=None):
    home_path = _resolve_home(home)
    global_doc = _read_json(home_path / GLOBAL_FILENAME)
    local_doc = {}
    if project_dir is not None:
        local_path = Path(project_dir).expanduser() / LOCAL_FILENAME
        local_doc = _read_json(local_path)
        validate_local_config(local_doc)
        _validate_local_against_global(local_doc, global_doc)
    return global_doc, local_doc


def load_profiles(home=None, project_dir=None):
    """Load merged profiles (project-local safely overrides user-global).

    Returns a dict mapping profile name to profile dict. Raises
    ``ProfileSecurityError`` if the project-local file contains forbidden keys.
    """
    global_doc, local_doc = _load_docs(home, project_dir)
    merged = _extract_profiles(global_doc)
    local_profiles = _extract_profiles(local_doc)
    for name, override in local_profiles.items():
        base = merged.get(name, {})
        merged[name] = _deep_merge(base, override)
    return merged


def load_usage_probes(home=None):
    """Return user-global ``usage_probes`` config only (local config ignored)."""
    home_path = _resolve_home(home)
    doc = _read_json(home_path / GLOBAL_FILENAME)
    return doc.get("usage_probes")


def _default_name(global_doc, local_doc):
    for doc in (local_doc, global_doc):
        for key in ("default", "profile"):
            value = doc.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return "default"


def _parse_spec(spec):
    """Parse an inline provider/model spec such as ``codex/gpt-5``."""
    text = str(spec).strip()
    for sep in ("/", ":"):
        if sep in text:
            provider, model = text.split(sep, 1)
            provider = provider.strip()
            model = model.strip() or None
            if provider:
                return provider, model
    return text, None


def resolve_profile(
    name_or_spec=None,
    home=None,
    project_dir=None,
    explicit=None,
    profiles=None,
    **overrides
):
    """Resolve one profile applying CLI > local > global > defaults.

    ``name_or_spec`` may be a profile name, ``provider/model`` (or
    ``provider:model``), or ``None`` to use the configured default. ``explicit``
    and keyword overrides are explicit CLI options and win over all files.
    """
    global_doc, local_doc = _load_docs(home, project_dir)
    if profiles is None:
        profiles = load_profiles(home=home, project_dir=project_dir)

    source = "default"
    chosen = None
    if name_or_spec is not None and str(name_or_spec).strip():
        text = str(name_or_spec).strip()
        if text in profiles:
            chosen = profiles[text]
            source = "profile"
            resolved_name = text
        else:
            provider, model = _parse_spec(text)
            chosen = {"provider": provider}
            if model is not None:
                chosen["model"] = model
            source = "spec"
            resolved_name = text
    else:
        default_name = _default_name(global_doc, local_doc)
        if default_name in profiles:
            chosen = profiles[default_name]
            source = "profile"
            resolved_name = default_name
        else:
            chosen = {}
            resolved_name = default_name

    result = copy.deepcopy(DEFAULT_PROFILE)
    if isinstance(chosen, dict):
        result.update(copy.deepcopy(chosen))

    explicit_map = {}
    if isinstance(explicit, dict):
        explicit_map.update(explicit)
    for key, value in overrides.items():
        if value is not None:
            explicit_map[key] = value
    if explicit_map:
        result.update(copy.deepcopy(explicit_map))
        source = "explicit"

    result["args"] = list(result.get("args") or [])
    if not isinstance(result.get("env"), dict):
        result["env"] = {}
    if not isinstance(result.get("allow_dangerous"), bool):
        result["allow_dangerous"] = bool(result.get("allow_dangerous"))
    if result.get("provider") is None:
        result["provider"] = DEFAULT_PROFILE["provider"]

    result["name"] = resolved_name
    result["source"] = source
    return result


def format_profiles_table(profiles):
    """Render profiles as an aligned plain-text table."""
    default_name = None
    if isinstance(profiles, dict) and "profiles" in profiles and isinstance(
        profiles.get("profiles"), dict
    ):
        default_name = profiles.get("default")
        profiles = profiles["profiles"]

    rows = []
    if isinstance(profiles, dict):
        for name, profile in profiles.items():
            rows.append((str(name), profile if isinstance(profile, dict) else {}))
    elif isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            name = str(profile.get("name", "?"))
            rows.append((name, profile))
    rows.sort(key=lambda item: item[0])

    headers = ("NAME", "PROVIDER", "MODEL", "DEFAULT", "DESCRIPTION")
    body = []
    for name, profile in rows:
        body.append(
            (
                name,
                str(profile.get("provider") or "-"),
                str(profile.get("model") or "-"),
                "yes" if (name == default_name or profile.get("is_default")) else "",
                str(profile.get("description") or ""),
            )
        )
    widths = [len(h) for h in headers]
    for row in body:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    def _fmt(row):
        cells = []
        for idx, cell in enumerate(row):
            if idx == len(row) - 1:
                cells.append(cell)
            else:
                cells.append(cell.ljust(widths[idx]))
        return "  ".join(cells).rstrip()

    lines = [_fmt(headers)]
    lines.append("  ".join("-" * w for w in widths).rstrip())
    lines.extend(_fmt(row) for row in body)
    return "\n".join(lines)
