"""Per-worker state, single-writer event log and permission mailbox."""

from collections import deque
import json
import os
from pathlib import Path
import re

from .platform_compat import acquire_lock, atomic_write_json

STARTING = 'STARTING'
RUNNING = 'RUNNING'
WAITING_PERMISSION = 'WAITING_PERMISSION'
RETRY_WITH_APPROVAL = 'RETRY_WITH_APPROVAL'
WAITING_INPUT = 'WAITING_INPUT'
COMPLETED = 'COMPLETED'
FAILED = 'FAILED'
CANCELLED = 'CANCELLED'
CRASHED = 'CRASHED'
TERMINAL_STATES = frozenset((COMPLETED, FAILED, CANCELLED, CRASHED, RETRY_WITH_APPROVAL))


def runtime_root(root=None):
    if root is None:
        root = os.environ.get('LITEORCHE_HOME') or '~/.liteorche'
    return Path(root).expanduser()


def _component(value):
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', value) or value.endswith('.'):
        raise ValueError('Invalid identifier')
    return value


def _read_json(path):
    with path.open(encoding='utf-8') as stream:
        return json.load(stream)


class WorkerStore:
    def __init__(self, root, run_id, worker_id):
        self.run_id = _component(run_id)
        self.worker_id = _component(worker_id)
        self.worker_dir = runtime_root(root) / 'runs' / run_id / 'workers' / worker_id
        self.state_path = self.worker_dir / 'state.json'
        self._state_lock = self.worker_dir / 'state.lock'
        self.events_path = self.worker_dir / 'events.jsonl'
        self.lock_path = self.worker_dir / 'worker.lock'
        self.control_dir = self.worker_dir / 'control'
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self._control_lock = self.control_dir / 'control.lock'

    def write_state(self, state):
        """Replace the full snapshot. Session and attempt IDs have independent lifetimes."""
        with acquire_lock(self._state_lock, blocking=True):
            self._replace_state(state)

    def update_state(self, mutator):
        """Atomically apply a snapshot transform. None leaves the state unchanged."""
        with acquire_lock(self._state_lock, blocking=True):
            current = self.read_state()
            updated = mutator(current.copy())
            if updated is None:
                return current
            if current.get('status') in TERMINAL_STATES and not (
                    updated.get('status') == STARTING and
                    updated.get('attempt_id') != current.get('attempt_id')):
                return current
            return self._replace_state(updated)

    def _replace_state(self, state):
        snapshot = {'session_id': None, 'attempt_id': None, **state,
                    'run_id': self.run_id, 'worker_id': self.worker_id}
        if not snapshot.get('status'):
            raise ValueError('Missing worker status')
        atomic_write_json(self.state_path, snapshot)
        return snapshot

    def read_state(self):
        try:
            return _read_json(self.state_path)
        except FileNotFoundError:
            return {}

    def append_event(self, event_dict):
        line = json.dumps(event_dict, ensure_ascii=False, allow_nan=False)
        with self.events_path.open('a+b') as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
            stream.write((line + '\n').encode('utf-8'))

    def read_events(self, tail=None):
        try:
            with self.events_path.open('rb') as stream:
                # An active writer may not have finished the final record yet.
                events = deque(maxlen=tail)
                for line in stream:
                    if line.endswith(b'\n'):
                        try:
                            events.append(json.loads(line))
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                return list(events)
        except FileNotFoundError:
            return []

    def check_liveness(self):
        """Return effective status without writing over a restarting worker."""
        try:
            lock = acquire_lock(self.lock_path)
        except BlockingIOError:
            return self.read_state().get('status')
        with lock:
            status = self.read_state().get('status')
            if status in (None, WAITING_INPUT) or status in TERMINAL_STATES:
                return status
            return CRASHED

    def _paths(self, binding):
        directory = self.control_dir
        if binding['attempt_id'] is not None:
            directory /= _component(binding['attempt_id'])
        prefix = 'perm-' + _component(binding['req_id'])
        return (directory / (prefix + '.req.json'),
                directory / (prefix + '.res.json'))

    def _binding(self, req_id):
        return dict(run_id=self.run_id, worker_id=self.worker_id, req_id=req_id,
                    attempt_id=self.read_state().get('attempt_id'))

    @staticmethod
    def _validate(record, binding):
        if not binding.items() <= record.items():
            raise ValueError('Permission binding mismatch')

    def write_permission_request(self, req_id, data):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            req, res = self._paths(binding)
            if req.exists() or res.exists():
                raise FileExistsError('Permission ID already used')
            atomic_write_json(req, dict(binding, data=data, consumed=False,
                                        raw_request_id=data.get('raw_request_id', req_id)))

    def write_permission_response(self, req_id, decision, updated_input=None, *, attempt_id):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            if attempt_id != binding['attempt_id']:
                raise ValueError('Permission attempt mismatch')
            req, res = self._paths(binding)
            request = _read_json(req)
            self._validate(request, binding)
            if request['consumed'] or res.exists():
                raise FileExistsError('Permission already answered')
            atomic_write_json(res, dict(binding, decision=decision, updated_input=updated_input))

    def consume_permission_response(self, req_id):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            req, res = self._paths(binding)
            if not res.exists():
                return None
            request = _read_json(req)
            if request['consumed']:
                return None
            self._validate(request, binding)
            response = _read_json(res)
            self._validate(response, binding)
            # Mark first so a crash during cleanup cannot replay an approval.
            atomic_write_json(req, dict(request, consumed=True))
            res.unlink()
            return response
