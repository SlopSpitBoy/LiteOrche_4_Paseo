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
import math
import os
from pathlib import Path
import stat
import tempfile

from .platform_compat import env_value, expand_user, readable_exists, read_utf8
from .providers.generic import validate_spec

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
    {"version", "default", "profile", "usage_probes", "settings", "probes",
     "providers", "permissions", "roles"}
)

# Keep the original worker and reviewer keys for the light roles.
ROLE_NAMES = ('planner', 'standard', 'heavy_worker', 'review', 'heavy_review', 'light')


def _check_candidates(role, candidates):
    if not isinstance(candidates, list) or not candidates:
        raise ProfileError(f'roles.{role} must be a non-empty list')
    for candidate in candidates:
        if (not isinstance(candidate, dict)
                or not isinstance(candidate.get('provider'), str)
                or not candidate['provider'].strip()
                or not isinstance(candidate.get('model'), str)
                or not candidate['model'].strip()
                or any(key not in ('provider', 'model', 'thinking') for key in candidate)
                or not isinstance(candidate.get('thinking', ''), str)):
            raise ProfileError(f'Invalid candidate for role {role}')


def _split_roles(stored):
    if not isinstance(stored, dict):
        raise ProfileError('roles must be a JSON object')
    for old, heavy in (('standard', 'heavy_worker'), ('review', 'heavy_review')):
        if old in stored and heavy not in stored:
            stored[heavy] = copy.deepcopy(stored[old])
    return stored


def load_roles(home=None):
    doc = _read_json(_resolve_home(home) / GLOBAL_FILENAME)
    roles = _split_roles(doc.get('roles', {}))
    for role in ROLE_NAMES:
        if role in roles:
            _check_candidates(role, roles[role])
    return roles

# The one user-global worker permission choice (top-level ``permissions``).
PERMISSION_CHOICES = ("ask", "auto", "bypass")
_PERMISSION_KEYS = ("permission_mode", "sandbox", "approval_mode", "mode")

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
    {"default", "plan", "safe", "ask", "readonly", "read-only", "accept-edits"}
)
SAFE_SANDBOX_MODES = frozenset(
    {"read-only", "workspace-write", "sandbox-exec", "docker", "podman", "true"}
)
SAFE_APPROVAL_MODES = frozenset(
    {"default", "plan", "safe", "ask", "readonly", "read-only"}
)

# Built-in provider names that project-local config may not introduce as new
# profile names (otherwise ``--provider <name>`` could be intercepted locally).
BUILTIN_PROVIDERS = frozenset({"claude", "codex", "pi", "gemini", "agy"})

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
    env = env_value(os.environ, HOME_ENV)
    if env:
        return Path(expand_user(env, os.environ))
    home = expand_user('~', os.environ)
    return Path(home) / ".liteorche"


def _resolve_home(home):
    if home is None:
        return default_home()
    return Path(home).expanduser()


def _read_json(path):
    if not readable_exists(path):
        return {}
    try:
        data = json.loads(read_utf8(path))
    except PermissionError:
        raise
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
            if '/' in name or ':' in name:
                raise ProfileSecurityError('profiles.' + name,
                                           'Local profiles cannot shadow inline provider specs')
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
        sandbox = profile.get("sandbox")
        if sandbox is not None:
            sandbox_value = str(sandbox).strip().lower()
            if sandbox_value and sandbox_value not in SAFE_SANDBOX_MODES:
                raise ProfileSecurityError(
                    "%s.sandbox" % default_key,
                    "project-local default %r selects a global profile with "
                    "unsafe sandbox %r" % (name.strip(), sandbox),
                )
        approval_mode = profile.get("approval_mode")
        if approval_mode is not None:
            approval_value = str(approval_mode).strip().lower()
            if approval_value and approval_value not in SAFE_APPROVAL_MODES:
                raise ProfileSecurityError(
                    "%s.approval_mode" % default_key,
                    "project-local default %r selects a global profile with "
                    "unsafe approval_mode %r" % (name.strip(), approval_mode),
                )
        for exec_key in ("args", "executable", "env", "hooks"):
            value = profile.get(exec_key)
            if value:
                raise ProfileSecurityError(
                    "%s.%s" % (default_key, exec_key),
                    "project-local default %r selects a global profile that "
                    "sets %r" % (name.strip(), exec_key),
                )

    generic = global_doc.get("providers")
    generic = set(generic) if isinstance(generic, dict) else set()

    # A generic provider turns model/thinking into argv (possibly a config file
    # that changes permissions), so only user-global config or the CLI may set them.
    for name, override in local_profiles.items():
        base = global_profiles.get(name)
        provider = override.get("provider") or (
            base.get("provider") if isinstance(base, dict) else None)
        if provider in generic:
            for key in ("model", "thinking"):
                if key in override:
                    raise ProfileSecurityError(
                        "profiles.%s.%s" % (name, key),
                        "project-local config may not set %r for a generic "
                        "provider" % (key,),
                    )

    # Local config may not invent profiles named after providers.
    for name in local_profiles:
        if name in BUILTIN_PROVIDERS | generic and name not in global_profiles:
            raise ProfileSecurityError(
                "profiles.%s" % name,
                "project-local config may not define built-in provider profile %r"
                % (name,),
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
        # An object under "permissions" is an older profile with that name.
        if key in RESERVED_TOP_LEVEL and not (key == "permissions" and isinstance(value, dict)):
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
    return _merge_profiles(*_load_docs(home, project_dir))


def _merge_profiles(global_doc, local_doc):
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


def _permissions_of(doc):
    value = doc.get("permissions")
    if isinstance(value, dict):  # A profile, not a choice.
        return None
    if value is not None and value not in PERMISSION_CHOICES:
        raise ProfileError("'permissions' must be one of: " + ", ".join(PERMISSION_CHOICES))
    return value


def load_permissions(home=None):
    """Return the user-global permission choice, or ``None`` if unset."""
    return _permissions_of(_read_json(_resolve_home(home) / GLOBAL_FILENAME))


def check_permissions_writable(doc):
    """Refuse to replace an object stored under ``permissions`` (an older profile)."""
    if isinstance(doc.get("permissions"), dict):
        raise ProfileError(
            "'permissions' in profiles.json holds a profile or other object; "
            "rename it (and any default that uses it), then set the choice again")


REPEAT_MODES = {'fix_cycles': 'until-pass', 'debate_rounds': 'until-agreed'}
PARALLEL_CHOICES = ('auto', 'prefer', 'ask', 'off')
BRIEFING_CHOICES = ('show', 'confirm', 'off')
FINISH_CHOICES = ('local', 'commit', 'merge', 'ask')
LANGUAGE_CHOICES = ('ko', 'en')
USAGE_DISPLAY_CHOICES = ('remaining', 'used')


def validate_setting(name, value):
    if name == 'parallel':
        if value not in PARALLEL_CHOICES:
            raise ProfileError('settings.parallel must be one of: ' + ', '.join(PARALLEL_CHOICES))
        return value
    if name == 'finish':
        if value not in FINISH_CHOICES:
            raise ProfileError('settings.finish must be one of: ' + ', '.join(FINISH_CHOICES))
        return value
    if name == 'briefing':
        if value not in BRIEFING_CHOICES:
            raise ProfileError('settings.briefing must be one of: ' + ', '.join(BRIEFING_CHOICES))
        return value
    if name == 'usage_display':
        if value not in USAGE_DISPLAY_CHOICES:
            raise ProfileError('settings.usage_display must be one of: ' + ', '.join(USAGE_DISPLAY_CHOICES))
        return value
    if name == 'language':
        if value not in LANGUAGE_CHOICES:
            raise ProfileError('settings.language must be one of: ' + ', '.join(LANGUAGE_CHOICES))
        return value
    mode = REPEAT_MODES[name]
    if value != mode and (type(value) is not int or value < 1):
        raise ProfileError(f'{name} must be a positive integer or {mode}')
    return value


def _settings(doc):
    settings = doc.get('settings', {})
    if not isinstance(settings, dict):
        raise ProfileError('settings must be a JSON object')
    return settings


def saved_language(home=None):
    """Return the global screen language; an unreadable file or bad value means none."""
    try:
        value = _settings(_read_json(_resolve_home(home) / GLOBAL_FILENAME)).get('language')
    except (OSError, ProfileError):
        return None
    return value if value in LANGUAGE_CHOICES else None


def load_budget(home=None):
    """Read limits exclusively from the user-global settings."""
    settings = _settings(_read_json(_resolve_home(home) / GLOBAL_FILENAME))
    budget = settings.get('budget', {})
    if not isinstance(budget, dict) or set(budget) - {'check_interval_minutes', 'providers'}:
        raise ProfileError('Invalid settings.budget keys or object')
    interval = budget.get('check_interval_minutes', 10)
    if type(interval) is not int or interval <= 0:
        raise ProfileError('budget.check_interval_minutes must be a positive integer')
    providers = budget.get('providers', {})
    if not isinstance(providers, dict):
        raise ProfileError('budget.providers must be an object')
    for provider, windows in providers.items():
        if not provider.strip() or provider != provider.strip() or not isinstance(windows, dict) or not windows:
            raise ProfileError('Invalid budget provider or windows')
        for window, caps in windows.items():
            if window not in ('5h', '24h', '7d') or not isinstance(caps, dict) or not caps:
                raise ProfileError('Expected budget caps for 5h, 24h or 7d')
            for unit, cap in caps.items():
                if (unit not in ('usd', 'tokens') or type(cap) not in (int, float)
                        or cap <= 0 or (isinstance(cap, float) and
                                        (unit == 'tokens' or not math.isfinite(cap)))):
                    raise ProfileError('Expected positive budget usd or integer tokens')
    return interval, providers


def saved_briefing(home=None):
    """Return only an explicit global briefing choice, not the display default."""
    settings = _settings(_read_json(_resolve_home(home) / GLOBAL_FILENAME))
    return validate_setting('briefing', settings['briefing']) if 'briefing' in settings else None


def load_setting(name, home=None):
    settings = _settings(_read_json(_resolve_home(home) / GLOBAL_FILENAME))
    default = {'parallel': 'auto', 'briefing': 'show', 'finish': 'ask',
               'usage_display': 'remaining'}.get(name, 2)
    return validate_setting(name, settings.get(name, default))


def hint_skips():
    try:
        settings = _settings(_read_json(default_home() / GLOBAL_FILENAME))
    except ProfileError:
        # Optional suggestions must not block init on an unreadable existing file.
        return True, ()
    skipped = settings.get('skip_clis', [])
    return settings.get('skip_pi_wake') is True, skipped if isinstance(skipped, list) else ()


def guard_hooks_skipped():
    try:
        return _settings(_read_json(default_home() / GLOBAL_FILENAME)).get('skip_guard_hooks') is True
    except ProfileError:
        return True


def set_guard_hooks_skip(config, skip: bool, dry_run=False):
    path = Path(os.path.realpath(config))
    create = not readable_exists(path)
    doc = {'profiles': {}} if create else _read_json(path)
    settings = _settings(doc)
    if skip:
        settings['skip_guard_hooks'] = True
        doc['settings'] = settings
    elif 'skip_guard_hooks' in settings:
        del settings['skip_guard_hooks']
    else:
        return False
    if not dry_run:
        _replace_config(path, doc, create=create)
    return True


def update_setup(path, *, add=None, skip=None, wake=None, dry_run=False):
    path = Path(os.path.realpath(path))
    create = not readable_exists(path)
    doc = {'profiles': {}} if create else _read_json(path)
    settings = _settings(doc)
    if add:
        if 'profiles' not in doc and not _extract_profiles(doc):
            doc['profiles'] = {}
        roster = doc.get('profiles', doc)
        if not isinstance(roster, dict):
            raise ProfileError('profiles must be an object')
        if add in roster:
            raise ProfileError(f'Profile name already in use: {add}')
        roster[add] = {'provider': add}
    elif skip:
        skipped = settings.setdefault('skip_clis', [])
        if not isinstance(skipped, list):
            raise ProfileError('settings.skip_clis must be a list')
        if skip not in skipped:
            skipped.append(skip)
        doc['settings'] = settings
    elif wake == 'skip':
        settings['skip_pi_wake'] = True
        doc['settings'] = settings
    elif wake == 'install' and 'skip_pi_wake' in settings:
        del settings['skip_pi_wake']
    else:
        return False
    if not dry_run:
        _replace_config(path, doc, create=create)
    return True


def save_settings(path, updates):
    path = Path(os.path.realpath(path))
    doc = _read_json(path)
    settings = _settings(doc)
    settings.update({key: validate_setting(key, value) for key, value in updates.items()})
    doc['settings'] = settings
    _replace_config(path, doc)


def save_changes(path, *, settings=None, roles=None, permissions=None, initial_profiles=None, wake=None):
    """Apply settings, role candidates and permissions in one atomic write.

    Only the given keys change; unrelated settings, profiles, providers and
    roles are preserved. Each given role replaces its whole candidate list.
    """
    path = Path(os.path.realpath(path))
    create = not readable_exists(path)
    doc = {'profiles': initial_profiles or {}} if create else _read_json(path)
    if wake == 'skip':
        doc.setdefault('settings', {})
        _settings(doc)['skip_pi_wake'] = True
    elif wake == 'install':
        _settings(doc).pop('skip_pi_wake', None)
    if permissions is not None:
        if permissions not in PERMISSION_CHOICES:
            raise ProfileError("'permissions' must be one of: " + ", ".join(PERMISSION_CHOICES))
        check_permissions_writable(doc)
        doc['permissions'] = permissions
    if settings:
        stored = _settings(doc)
        stored.update({key: validate_setting(key, value) for key, value in settings.items()})
        doc['settings'] = stored
    if roles:
        stored = _split_roles(doc.get('roles', {}))
        for role, candidates in roles.items():
            if role not in ROLE_NAMES:
                raise ProfileError('Unknown role: ' + str(role))
            _check_candidates(role, candidates)
            stored[role] = copy.deepcopy(candidates)
        doc['roles'] = stored
    _replace_config(path, doc, create=create)


def save_permissions(path, choice):
    """Set only ``permissions``, keeping other content and file mode; atomic."""
    path = Path(os.path.realpath(path))  # Replace a symlink's target, not the link.
    doc = _read_json(path)
    check_permissions_writable(doc)
    doc["permissions"] = choice
    _replace_config(path, doc)


def _replace_config(path, doc, *, create=False):
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600 if create else stat.S_IMODE(path.stat().st_mode)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.chmod(tmp, mode)
        if create:
            os.link(tmp, path)
        else:
            os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_providers(home=None):
    """Return validated generic providers from user-global config only."""
    doc = _read_json(_resolve_home(home) / GLOBAL_FILENAME)
    providers = doc.get("providers", {})
    if not isinstance(providers, dict):
        raise ProfileError("'providers' must be a JSON object")
    for name, spec in providers.items():
        if name in BUILTIN_PROVIDERS:
            raise ProfileError("provider %r collides with a built-in provider" % name)
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise ProfileError("invalid provider name: %r" % name)
        try:
            validate_spec(spec)
        except ValueError as exc:
            raise ProfileError("invalid provider %r: %s" % (name, exc)) from exc
    return providers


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

    # Recorded before DEFAULT_PROFILE's values hide what the user actually wrote.
    result["permission_explicit"] = any(
        source_map.get(key) not in (None, "")
        for source_map in (chosen if isinstance(chosen, dict) else {}, explicit_map)
        for key in _PERMISSION_KEYS)
    result["dangerous_refused"] = any(
        source_map.get("allow_dangerous") is False
        for source_map in (chosen if isinstance(chosen, dict) else {}, explicit_map))
    result["global_permissions"] = _permissions_of(global_doc)
    result["name"] = resolved_name
    result["source"] = source
    return result


EXTRA_CLI_CANDIDATES = ('dsh', 'grok', 'opencode', 'copilot', 'aider', 'kimi', 'goose',
                        'qwen', 'amp', 'cline', 'vibe')

AUTH_HINTS = {
    'claude': (('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'),
               '.claude/.credentials.json'),
    'codex': (('OPENAI_API_KEY', 'CODEX_API_KEY'), '.codex/auth.json'),
    'pi': (('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'GEMINI_API_KEY'), '.pi/agent/auth.json'),
    'gemini': (('GEMINI_API_KEY', 'GOOGLE_API_KEY'), '.gemini/oauth_creds.json'),
    'agy': (('GEMINI_API_KEY', 'GOOGLE_API_KEY'), '.gemini/oauth_creds.json'),
}


def has_auth_env(provider, env=None):
    keys = AUTH_HINTS[provider][0] if provider in AUTH_HINTS else ()
    return any(env_value(env or {}, key) or env_value(os.environ, key) for key in keys)


def auth_hint(provider, env=None):
    if provider not in AUTH_HINTS:
        return 'not checked'
    _, filename = AUTH_HINTS[provider]
    if has_auth_env(provider, env):
        return 'environment present'
    if (Path.home() / filename).is_file():
        return 'credentials file present'
    return 'unknown'


def check_profiles(project_dir):
    global_doc, local_doc = _load_docs(project_dir=project_dir)
    for doc in (global_doc, local_doc):
        if 'profiles' in doc and not isinstance(doc['profiles'], dict):
            raise ProfileError('profiles must be an object')
    roster = _merge_profiles(global_doc, local_doc)
    generic = load_providers()
    for doc in (global_doc, local_doc):
        for key in ('default', 'profile'):
            if key in doc and (not isinstance(doc[key], str) or doc[key].strip() not in roster):
                raise ProfileError('default profile not found')
    supported = BUILTIN_PROVIDERS | generic.keys()
    for name, entry in roster.items():
        if not valid_profile(name, entry) or entry['provider'] not in supported:
            raise ProfileError('invalid profile: ' + name)
    return roster


def valid_profile(name, entry):
    return (bool(name.strip()) and isinstance(entry, dict)
            and isinstance(entry.get('provider'), str)
            and isinstance(entry.get('allow_dangerous', False), bool)
            and isinstance(entry.get('env', {}), dict)
            and isinstance(entry.get('args', []), list)
            and all(isinstance(arg, str) for arg in entry.get('args', []))
            and all(entry.get(key) is None or isinstance(entry[key], str)
                    for key in ('model', 'executable', 'thinking')))


def _short(text, limit=60):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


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
                str(profile.get("model") or "default"),
                "yes" if (name == default_name or profile.get("is_default")) else "",
                _short(profile.get("description")),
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
    lines.extend(_fmt(row) for row in body)
    return "\n".join(lines)
