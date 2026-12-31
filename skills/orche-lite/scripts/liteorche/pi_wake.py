"""Install the optional wake extension in the coordinator's Pi configuration."""

import hashlib
import os
from pathlib import Path
import stat
import tempfile

SOURCE = Path(__file__).with_name('orche-lite-wake.ts')


def target():
    root = os.environ.get('PI_CODING_AGENT_DIR') or '~/.pi/agent'
    return Path(root).expanduser() / 'extensions' / SOURCE.name


def _with_header(body):
    digest = hashlib.sha256(body).hexdigest().encode('ascii')
    return b'// orche-lite-wake sha256: ' + digest + b'\n' + body


def _read(path):
    for item in (path.parent.parent, path.parent, path):
        if item.is_symlink():
            raise ValueError(f'Refusing a symlink in the Pi wake extension path: {item}')
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f'Not a regular Pi wake extension file: {path}')
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _state(content):
    if content is None:
        return 'missing'
    body = content.partition(b'\n')[2]
    if content != _with_header(body):
        return 'modified'
    return 'installed' if body == SOURCE.read_bytes() else 'outdated'


def status():
    try:
        return _state(_read(target()))
    except (OSError, ValueError):
        return 'modified'


def manage(action, dry_run):
    path = target()
    old = _read(path)
    state = _state(old)
    if state == 'modified':
        raise ValueError(f'Pi wake extension is modified; refusing to change it: {path}')
    if action == 'remove' and state == 'missing':
        return f'Pi wake extension already missing: {path}'
    if action == 'install' and state == 'installed':
        return f'Pi wake extension already installed: {path}'
    if action == 'install' and state == 'outdated':
        action = 'update'
    if dry_run:
        return f'Would {action} Pi wake extension: {path}'
    if action == 'remove':
        if _read(path) != old:
            raise ValueError(f'Pi wake extension changed; refusing to remove it: {path}')
        path.unlink()
        return f'Removed Pi wake extension: {path}'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(_with_header(SOURCE.read_bytes()))
        if old is None:
            os.link(tmp.name, path)  # Atomic create, never replace a new arrival.
        elif _read(path) == old:
            os.replace(tmp.name, path)
        else:
            raise ValueError(f'Pi wake extension changed; refusing to update it: {path}')
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    result = 'installed' if old is None else 'updated'
    return f'Pi wake extension {result}: {path}\nReload Pi with /reload, restart Pi, or open a new session if using an app.'
