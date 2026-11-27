#!/usr/bin/env python3
"""Bounded background work: the janitor singleton, the watcher's keepalive and
parent-death handling. No real clipboard, compositor or VM."""
import importlib.util
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('broker', root/'programs/mbox/clipboard.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def substitute(directory):
    """A runnable copy with the @@PYTHON@@ heredoc resolved (sandbox-safe)."""
    text = (root/'programs/mbox/clipboard.py').read_text()
    assert '@@PYTHON@@' in text
    path = directory/'broker.py'
    path.write_text(text.replace('@@PYTHON@@', sys.executable))
    return path


def run_janitor_ticks(directory, ticks):
    """Drive janitor() with fast-forwarded sleeps so a duty cycle is instant."""
    with patch.object(b.time, 'sleep', side_effect=[None]*(ticks-1) + [KeyboardInterrupt()]):
        try:
            b.janitor(directory)
        except KeyboardInterrupt:
            pass


# 1. The janitor prunes everything provably dead and keeps everything alive.
with tempfile.TemporaryDirectory(prefix='mbox-clipboard-janitor-') as tmp:
    os.environ['XDG_RUNTIME_DIR'] = tmp
    d = b.directory()
    live_start = b.start_time(os.getpid())
    now = time.monotonic()
    (d/'buffer.json').write_text(json.dumps(dict(id='expired', expires=now-1, text='')))
    (d/f'session-{os.getpid()}.json').write_text(json.dumps(dict(start=live_start)))
    (d/f'session-1.json').write_text(json.dumps(dict(start='not-my-start')))  # reused pid
    (d/'session-corrupt.json').write_text('{not json')  # fresh: mid-write grace
    (d/'activity-abandoned').write_text('{}')
    os.utime(d/'activity-abandoned', (0, 0))
    run_janitor_ticks(d, ticks=1)
    assert not (d/'buffer.json').exists(), 'expired buffer survived'
    assert not (d/'session-1.json').exists(), 'dead launcher record survived'
    assert (d/f'session-{os.getpid()}.json').exists(), 'live launcher record pruned'
    assert (d/'session-corrupt.json').exists(), 'mid-write record pruned'
    assert not (d/'activity-abandoned').exists(), 'abandoned temp survived'
    # A live buffer keeps the janitor on duty: it must sweep again, and exit
    # the moment nothing remains.
    (d/'buffer.json').write_text(json.dumps(dict(id='live', expires=now+60, text='')))
    run_janitor_ticks(d, ticks=3)
    assert (d/'buffer.json').exists(), 'live buffer removed'
    # The same corrupt record, stale: now it is provably abandoned.
    os.utime(d/'session-corrupt.json', (0, 0))
    (d/'buffer.json').unlink()
    run_janitor_ticks(d, ticks=1)
    assert not (d/'session-corrupt.json').exists(), 'abandoned record survived'

# 2. Singleton: the second janitor yields immediately while the first is on duty.
    (d/'buffer.json').write_text(json.dumps(dict(id='live', expires=time.monotonic()+60, text='')))
    broker = substitute(d)
    env = dict(os.environ, XDG_RUNTIME_DIR=tmp)
    on_duty = subprocess.Popen([sys.executable, str(broker), 'janitor'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        # Wait until on-duty PROVABLY holds the flock. The lock file itself is
        # left behind by earlier in-process janitor ticks, so its existence
        # proves nothing: probing it here avoids a startup race in which this
        # second janitor wins the lock and stays on duty for the live buffer.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            probe = (d / 'janitor.lock').open('a')
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            except BlockingIOError:
                break
            finally:
                probe.close()
            time.sleep(.05)
        else:
            raise AssertionError('first janitor never took the lock')
        started = time.monotonic()
        second = subprocess.run([sys.executable, str(broker), 'janitor'], env=env, timeout=10)
        assert second.returncode == 0, second.returncode
        assert time.monotonic() - started < 5, 'second janitor waited for the first'
        assert on_duty.poll() is None, 'first janitor exited early'
    finally:
        on_duty.terminate()
        on_duty.wait(timeout=10)
    print('JANITOR_OK: expired buffer, dead/reused/corrupt registrations, abandoned temps, duty cycle, singleton')

# 3. Watcher: emits the activity line, then a serial-0 keepalive, and a broken
#    reader pipe terminates it (bounded lifetime, never a leak).
class BurstyOut:
    def __init__(self, fail_after):
        self.lines = []
        self.fail_after = fail_after
    def write(self, text):
        self.lines.append(text)
        if len(self.lines) > self.fail_after:
            raise BrokenPipeError
        return len(text)
    def flush(self):
        pass

with tempfile.TemporaryDirectory(prefix='mbox-clipboard-watch-') as tmp:
    os.environ['XDG_RUNTIME_DIR'] = tmp
    d = b.directory()
    (d/'activity.json').write_text(json.dumps(dict(at=time.monotonic(), operation='paste')))
    out = BurstyOut(fail_after=2)
    with patch.object(b.time, 'sleep'), patch.object(sys, 'stdout', out), \
            patch.object(sys, 'argv', ['broker', 'watch']):
        thread = threading.Thread(target=lambda: b.run(None), daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(out.lines) < 3 and thread.is_alive():
            time.sleep(.01)
        assert not thread.is_alive(), 'watcher kept running after its reader left'
    first = json.loads(out.lines[0])
    assert (first['activity'], first['serial']) == ('paste', first['serial']), first
    keepalive = json.loads(out.lines[-1])
    assert keepalive['serial'] == 0 and keepalive['activity'] == '', keepalive
    print('WATCH_OK: activity line, invisible keepalive, broken-pipe termination')

# 4. Background helpers die with their launcher (PR_SET_PDEATHSIG).
helper = subprocess.Popen(
    [sys.executable, '-c',
     "import importlib.util, os, time\n"
     f"spec = importlib.util.spec_from_file_location('b', {str(root/'programs/mbox/clipboard.py')!r})\n"
     "module = importlib.util.module_from_spec(spec)\n"
     "spec.loader.exec_module(module)\n"
     "module.die_with_parent()\n"
     "print(os.getpid(), flush=True)\n"
     "time.sleep(60)"],
    stdout=subprocess.PIPE)
try:
    armed_pid = int(helper.stdout.readline().split()[0])
finally:
    helper.stdout.close()
try:
    helper.kill()
    helper.wait(timeout=10)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and Path(f'/proc/{armed_pid}').exists():
        time.sleep(.05)
    assert not Path(f'/proc/{armed_pid}').exists(), 'helper outlived its launcher'
    print('PDEATHSIG_OK: helper died with its launcher')
except subprocess.TimeoutExpired:
    raise AssertionError('helper refused to die')

print('CLIPBOARD_JANITOR_OK')
