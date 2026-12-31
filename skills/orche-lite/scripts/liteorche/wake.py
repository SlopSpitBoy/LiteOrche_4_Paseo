"""Notice that the program running a blocking wait has received user input.

Pi can publish a private pending flag. Otherwise look only at ancestor process
counters or the time their terminal was last read, never message text.
Experimental. Anything that cannot be read raises, and ``Detector`` then turns
into a plain sleep.
"""

from collections import namedtuple
import ctypes
import glob
import json
import os
from pathlib import Path
import re
import stat
import statistics
import sys
import time

from . import runtime as rt
from .platform_compat import PI_WAKE_ENV, acquire_lock, atomic_write_json
from .watch import _pid_alive

CAP = 270          # a longer wait would let a 5-minute prompt cache go cold
CALIBRATE = 45
TOKENS = 6
REFILL = 360
INTERVAL = .02
LOCK_WAIT = 1      # a stuck state lock must not hold up the wait
MERGE = .06
TYPED = 1.2
# Units of activity: macOS instructions, Windows cycles, scaled Linux counters.
FLOOR = 180_000
HUGE = 20_000_000
BURST_CAP = 60_000_000   # the burst threshold never rises above this
OUTLIERS = 2       # unrelated host work that calibration ignores
TICK = 1_000_000   # Linux: one CPU tick
SYSCALL = 2_000    # Linux: one read or write call

WRAPPERS = frozenset((
    'sh', 'bash', 'zsh', 'dash', 'ash', 'ksh', 'csh', 'tcsh', 'fish', 'pwsh', 'powershell',
    'cmd', 'py', 'env', 'rtk', 'sudo', 'timeout', 'nice', 'nohup', 'setsid', 'stdbuf',
    'time', 'xargs', 'uv', 'uvx', 'liteorche'))

# ``tty`` is a device number or None; ``start`` tells a reused pid apart.
Process = namedtuple('Process', 'pid ppid name start tty')


def pi_pending():
    """True or False from a live Pi extension; None selects the usual detector."""
    name = os.environ.get(PI_WAKE_ENV)
    if not name:
        return None
    try:
        path = Path(name)
        for attempt in range(3):
            try:
                info = path.lstat()
                # The extension refreshes the file every ten seconds, even when idle.
                if (not path.is_absolute() or not stat.S_ISREG(info.st_mode) or info.st_size > 128
                        or abs(time.time() - info.st_mtime) > 30):
                    return None
                with path.open('rb') as stream:
                    data = json.loads(stream.read(129))
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 2:
                    return None
                time.sleep(0.02)
        if not isinstance(data, dict):
            return None
        pid, pending = data.get('pid'), data.get('pending')
        if (type(pid) is int and 0 < pid < 2 ** 31 and type(pending) is bool
                and _pid_alive(pid)):
            return pending
    except (OSError, ValueError, OverflowError):
        pass
    return None


def is_wrapper(name):
    name = name.lstrip('-').lower()
    if name.endswith('.exe'):
        name = name[:-4]
    return name in WRAPPERS or re.fullmatch(r'python[\d.]*w?', name) is not None


class _Mac:
    def __init__(self):
        self.lib = ctypes.CDLL('/usr/lib/libproc.dylib')
        self.lib.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        self.lib.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                          ctypes.c_void_p, ctypes.c_int)
        u32, u64, i32 = ctypes.c_uint32, ctypes.c_uint64, ctypes.c_int32

        class Bsd(ctypes.Structure):      # proc_bsdinfo
            _fields_ = ([(n, u32) for n in 'flags status xstatus pid ppid uid gid ruid rgid '
                                           'svuid svgid rfu'.split()]
                        + [('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32)]
                        + [(n, u32) for n in 'nfiles pgid pjobc tdev tpgid'.split()]
                        + [('nice', i32), ('start_sec', u64), ('start_usec', u64)])

        class Usage(ctypes.Structure):    # rusage_info_v4
            _fields_ = [('uuid', ctypes.c_uint8 * 16)] + [(n, u64) for n in (
                'user sys idle_wakeups interrupt_wakeups pageins wired resident footprint '
                'started exited child_user child_sys child_idle_wakeups '
                'child_interrupt_wakeups child_pageins child_elapsed disk_read disk_written '
                'qos_default qos_maintenance qos_background qos_utility qos_legacy '
                'qos_initiated qos_interactive billed_time serviced_time logical_writes '
                'peak_footprint instructions cycles billed_energy serviced_energy '
                'interval_peak_footprint runnable_time').split()]

        class Task(ctypes.Structure):     # proc_taskinfo
            _fields_ = ([(n, u64) for n in 'vs rs tu ts thu ths'.split()]
                        + [(n, i32) for n in 'pol faults pageins cow msgs msgr sysm sysu '
                                             'csw nth run pri'.split()])

        self.Bsd, self.Usage, self.Task = Bsd, Usage, Task

    def info(self, pid):
        data = self.Bsd()
        size = ctypes.sizeof(data)
        if self.lib.proc_pidinfo(pid, 3, 0, ctypes.byref(data), size) != size:
            return None
        return Process(pid, data.ppid, data.comm.decode(errors='replace'),
                       '%d.%06d' % (data.start_sec, data.start_usec),
                       None if data.tdev in (0, 0xffffffff) else data.tdev)

    def tty_path(self, device):
        for path in glob.glob('/dev/tty*'):
            if os.stat(path).st_rdev & 0xffffffff == device:
                return path
        raise OSError('terminal device not found')

    def sample(self, pid):
        usage, task = self.Usage(), self.Task()
        if (self.lib.proc_pid_rusage(pid, 4, ctypes.byref(usage))
                or self.lib.proc_pidinfo(pid, 4, 0, ctypes.byref(task), ctypes.sizeof(task)) <= 0):
            raise OSError('process counters unavailable')
        # Instructions, logical writes, unix system calls. The only bytes-read counter
        # here covers disk reads, not input the process receives, so it stays 0.
        return usage.instructions, usage.logical_writes, 0, task.sysu


class _Linux:
    @staticmethod
    def _stat(pid):
        with open('/proc/%d/stat' % pid, 'rb') as stream:
            text = stream.read().decode(errors='replace')
        head, _, tail = text.rpartition(')')
        return head.partition('(')[2], tail.split()

    def info(self, pid):
        try:
            name, fields = self._stat(pid)
        except OSError:
            return None
        return Process(pid, int(fields[1]), name, fields[19], int(fields[4]) or None)

    def tty_path(self, number):
        device = os.makedev((number >> 8) & 0xfff, (number & 0xff) | ((number >> 12) & 0xfff00))
        for path in glob.glob('/dev/pts/*') + glob.glob('/dev/tty*'):
            if os.stat(path).st_rdev == device:
                return path
        raise OSError('terminal device not found')

    def sample(self, pid):
        with open('/proc/%d/io' % pid) as stream:
            io = dict(line.split(':') for line in stream)
        fields = self._stat(pid)[1]
        calls = int(io['syscr']) + int(io['syscw'])
        activity = (int(fields[11]) + int(fields[12])) * TICK + calls * SYSCALL
        return activity, int(io['wchar']), int(io['rchar']), calls


class _Windows:
    def __init__(self):
        from ctypes import wintypes
        self.kernel = kernel = ctypes.WinDLL('kernel32', use_last_error=True)

        handle, pointer = wintypes.HANDLE, ctypes.c_void_p
        for name, arguments, result in (
                ('OpenProcess', (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), handle),
                ('CloseHandle', (handle,), wintypes.BOOL),
                ('QueryFullProcessImageNameW',
                 (handle, wintypes.DWORD, wintypes.LPWSTR, pointer), wintypes.BOOL),
                ('GetProcessTimes', (handle,) + (pointer,) * 4, wintypes.BOOL),
                ('GetProcessIoCounters', (handle, pointer), wintypes.BOOL),
                ('QueryProcessCycleTime', (handle, pointer), wintypes.BOOL)):
            function = getattr(kernel, name)
            function.argtypes, function.restype = arguments, result
        # The parent pid of one process, without listing the others.
        self.query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
        self.query.argtypes = (handle, ctypes.c_int, pointer, wintypes.ULONG, pointer)
        self.query.restype = ctypes.c_long
        self.handle = self.pid = None

    def _open(self, pid):
        return self.kernel.OpenProcess(0x1000, False, pid)  # query limited information

    def info(self, pid):
        handle = self._open(pid)
        if not handle:
            return None
        try:
            times = (ctypes.c_uint64 * 4)()
            pointers = [ctypes.byref(times, 8 * index) for index in range(4)]
            basic = (ctypes.c_size_t * 6)()    # PROCESS_BASIC_INFORMATION; last is the parent
            path, length = ctypes.create_unicode_buffer(32768), ctypes.c_uint32(32768)
            if (not self.kernel.GetProcessTimes(handle, *pointers)
                    or self.query(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic), None) < 0
                    or not self.kernel.QueryFullProcessImageNameW(handle, 0, path,
                                                                  ctypes.byref(length))):
                return None
        finally:
            self.kernel.CloseHandle(handle)
        return Process(pid, basic[5], path.value.rpartition('\\')[2], times[0], None)

    def sample(self, pid):
        if self.pid != pid:
            self.handle, self.pid = self._open(pid), pid
        io, cycles = (ctypes.c_uint64 * 6)(), ctypes.c_uint64()
        if (not self.handle
                or not self.kernel.GetProcessIoCounters(self.handle, ctypes.byref(io))
                or not self.kernel.QueryProcessCycleTime(self.handle, ctypes.byref(cycles))):
            raise OSError('process counters unavailable')
        return cycles.value, io[4], io[3], io[0] + io[1]


def _platform():
    if sys.platform == 'darwin':
        return _Mac()
    if sys.platform.startswith('linux'):
        return _Linux()
    if os.name == 'nt':
        return _Windows()
    raise OSError('unsupported platform')


def ancestors(system):
    found, child = [], system.info(os.getpid())
    while child and child.ppid > 1 and len(found) < 40:
        parent = system.info(child.ppid)
        # A parent younger than its child is a reused pid (Windows).
        if not parent or (os.name == 'nt' and parent.start > child.start):
            break
        found.append(parent)
        child = parent
    return found


def _off(t, origin, period):
    """Seconds from ``t`` to the nearest beat."""
    steps = (t - origin) / period
    return abs(steps - round(steps)) * period


def heartbeat(times):
    """The period of a steady timer among event times, or None."""
    best = None
    periods = {round(b - a, 2) for i, a in enumerate(times) for b in times[i + 1:i + 3]
               if 2 < b - a < 20}
    for period in periods:
        hits = max(sum(_off(t, origin, period) < .12 for t in times) for origin in times)
        if (hits >= 5 and hits >= .6 * len(times)
                and hits >= .6 * ((times[-1] - times[0]) / period)):
            best = max(best or (0, 0), (hits, period))
    if not best:
        return None
    period = best[1]
    origin = max(times, key=lambda r: sum(_off(t, r, period) < .12 for t in times))
    on = [t for t in times if _off(t, origin, period) < .12]
    count = round((on[-1] - on[0]) / period) if on else 0
    return (on[-1] - on[0]) / count if count else None


def calibrate(events, duration):
    """What the idle host does, from ``(elapsed, activity, written, read)`` events."""
    quiet = [event for event in events if event[0] > 8]
    active = [event for event in quiet if event[1] >= FLOOR]
    period = heartbeat([event[0] for event in active if event[1] < HUGE])
    span = max(duration - 8, 1)
    loose = (len([e for e in active if e[1] < HUGE]) - (duration - 8) / period
             if period else len(active))
    sizes = sorted((event[1] for event in quiet), reverse=True)
    usual = max([HUGE] + sizes[OUTLIERS:])
    return dict(quiet_writes=sum(bool(event[2]) for event in quiet) <= OUTLIERS,
                quiet_reads=not any(event[3] for event in quiet),
                period=period, calm=loose / span < .15,
                burst=min(1.3 * usual, BURST_CAP))


class Watch:
    """Decide, from a frozen calibration, which event means input."""

    def __init__(self, calibration, past=()):
        self.c = calibration
        self.past = past          # [activity, elapsed, wait number] of earlier early returns
        self.at = None            # [activity, elapsed] of the event behind a result
        self.on = []
        self.hold = None
        self.held = 0

    def feed(self, event):
        c = self.c
        t, activity, written, read = event
        seen = {number for size, when, number in self.past
                if size > 0 and abs(t - when) < (1.5 if activity > HUGE else .15)
                and .5 < activity / size < 2}
        if len(seen) >= 2:        # the host's own habit; once could be a real message
            return None
        self.at = [activity, t]
        if c['quiet_writes'] and written and t > .5:
            return 'write'
        if c['quiet_reads'] and read and t > .5:
            return 'read'
        if activity > c['burst'] and t > 2:
            return 'burst'
        if not c['calm'] or activity < FLOOR or t < 2.6:
            return None
        period = c['period']
        if not period:
            return 'event'
        if any(_off(t, x, period) < .12 for x in self.on[-3:]):
            self.on.append(t)
        elif self.hold and abs(t - self.hold - period) < .12:
            self.on += [self.hold, t]
            self.hold = None
        elif self.on:
            return 'offbeat'
        elif not self.hold:
            self.hold, self.held = t, activity
        return None

    def tick(self, t):
        """A lone event that no heartbeat followed."""
        if self.hold and t - self.hold > self.c['period'] + .3:
            self.at = [self.held, self.hold]
            self.hold = None
            return 'held'
        return None


def _clock():
    """Monotonic and shared by processes; macOS ``time.monotonic`` starts near 0 in each."""
    if hasattr(time, 'CLOCK_MONOTONIC'):
        return time.clock_gettime(time.CLOCK_MONOTONIC)
    return time.monotonic()


class _State:
    """One private file per host process: budget, calibration, past early returns."""

    def __init__(self, process):
        name = rt._component('%d-%s' % (process.pid, process.start))
        folder = rt.runtime_root() / 'wake'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = folder / (name + '.json')
        self.lock = folder / (name + '.lock')

    def update(self, change):
        """Refill the budget, apply ``change`` and save, all under one lock."""
        give_up = time.monotonic() + LOCK_WAIT
        while True:
            try:
                lock = acquire_lock(self.lock)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise
                time.sleep(INTERVAL)
        with lock:
            try:
                data = rt._read_json(self.path)
            except (FileNotFoundError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            now = _clock()
            passed = max(0.0, now - data.get('stamp', now))
            data['tokens'] = min(TOKENS, data.get('tokens', TOKENS) + passed / REFILL)
            data['stamp'] = now
            change(data)
            atomic_write_json(self.path, data)
            return data


class Detector:
    """``pause`` sleeps like ``time.sleep`` but says when the wait should end early."""

    def __init__(self):
        self.failed = False
        try:
            self._start()
        except Exception:
            self.failed = True

    def _start(self):
        self.system = _platform()
        chain = ancestors(self.system)
        target = next((p for p in chain if not is_wrapper(p.name)), None)
        if target is None:
            raise OSError('no host process')
        self.pid = target.pid
        self.state = _State(target)
        data = self.state.update(lambda d: d.update(waits=d.get('waits', 0) + 1))
        self.number = data['waits']
        self.ready_at = time.monotonic() + max(0.0, 1 - data['tokens']) * REFILL
        tty = next((p.tty for p in chain if p.tty is not None), None)
        self.tty = None if tty is None else self.system.tty_path(tty)
        calibration = data.get('cal2')   # 'cal' was measured without outlier handling
        self.watch = (Watch(calibration, data.get('hist', []))
                      if calibration and self.tty is None else None)
        self.events, self.event, self.last, self.typed = [], None, None, None
        self.started = time.monotonic()

    def pause(self, seconds):
        """None after ``seconds``; 'input' or 'calibrated' as soon as either happens."""
        end = time.monotonic() + seconds
        while True:
            if not self.failed:
                try:
                    reason = self._step()
                except Exception:
                    self.failed = True
                else:
                    if reason:
                        return reason
            left = end - time.monotonic()
            if left <= 0:
                return None
            time.sleep(left if self.failed else min(INTERVAL, left))

    def _step(self):
        now = time.monotonic()
        calibrating = self.tty is None and self.watch is None
        if not calibrating and now < self.ready_at:   # out of budget
            self.last = self.event = self.typed = None
            return None
        if self.tty is not None:
            read_at = os.stat(self.tty).st_atime_ns
            if self.last is not None and read_at != self.last:
                self.typed = now
            self.last = read_at
            return 'input' if self.typed and now - self.typed > TYPED else None
        counters = self.system.sample(self.pid)
        delta = [max(0, new - old) for old, new in zip(self.last or counters, counters)]
        self.last = counters
        if any(delta):
            if self.event:
                self.event[1] = now
                self.event[2] = [a + b for a, b in zip(self.event[2], delta)]
            else:
                self.event = [now, now, delta]
        reason = None
        if self.event and (now - self.event[1] > MERGE or now - self.event[0] > .4):
            first, _, (activity, written, read, _) = self.event
            self.event = None
            event = (first - self.started, activity, written, read)
            if calibrating:
                self.events.append(event)
            else:
                reason = self.watch.feed(event)
        elapsed = now - self.started
        if calibrating:
            if elapsed < CALIBRATE:
                return None
            result = calibrate(self.events, elapsed)
            self.state.update(lambda d: d.update(cal2=d.get('cal2') or result))
            self.watch = Watch(result)    # calibrate once, even with no budget to return
            return 'calibrated'
        return 'input' if reason or self.watch.tick(elapsed) else None

    def spend(self):
        """Take one early return from the budget, or say that none is left."""
        taken = []

        def take(data):
            if data['tokens'] >= 1:
                data['tokens'] -= 1
                taken.append(True)
                if self.watch and self.watch.at:
                    data['hist'] = (data.get('hist', []) + [self.watch.at + [self.number]])[-30:]

        try:
            data = self.state.update(take)
        except Exception:
            self.failed = True
            return False
        if not taken:
            self.ready_at = time.monotonic() + (1 - data['tokens']) * REFILL
            self.typed = None
            if self.watch:
                self.watch.hold = None
        return bool(taken)
