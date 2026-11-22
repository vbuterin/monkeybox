#!/usr/bin/env python3
"""Clipboard latency path: one guest round trip per action, Paste waits for Copy.

The user-visible bugs were a Copy that stayed in flight for ~a second (clear,
inject, poll as three `msb exec` sessions), a Paste that refused to run while
that Copy still held the operation lock, and windows that froze for ~a second
while Copy/Paste ran. The freeze was the wait loop asking the application for
its selection data over and over: an Electron or X11 clipboard owner serves
every request on its UI thread, so a few hundred 10 ms requests stalled it.
"""
import fcntl
import importlib.util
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
spec = importlib.util.spec_from_file_location('broker', root / 'programs/mbox/clipboard.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

with tempfile.TemporaryDirectory(prefix='mbox-clipboard-latency-') as tmp:
    os.environ['XDG_RUNTIME_DIR'] = tmp
    os.environ['SWAYSOCK'] = '/fixture/sway.sock'
    d = b.directory()
    guest = (1, os.getpid(), {'enabled': True, 'sandbox': 'fixture'})
    calls = []

    def endpoint(target, action, data=None):
        calls.append((action, data))
        return b'fixture text' if action == 'copy' else b''

    def main(*argv):
        with patch.object(sys, 'argv', ['broker', *argv]), patch.object(subprocess, 'Popen'):
            b.main()

    # Copy from a registered guest is exactly one endpoint round trip: the guest
    # helper owns the clear/inject/wait sequence.
    with patch.object(b, 'focused', return_value=guest), patch.object(b, 'endpoint', side_effect=endpoint):
        main('copy')
    assert calls == [('copy', None)], calls
    assert json.loads((d / 'buffer.json').read_text())['text'] == 'fixture text'

    # Paste to a registered guest is also one round trip, and never consumes.
    calls.clear()
    with patch.object(b, 'focused', return_value=guest), patch.object(b, 'endpoint', side_effect=endpoint):
        main('paste')
        main('paste')
    assert calls == [('paste', b'fixture text')] * 2, calls
    assert (d / 'buffer.json').exists()

    # A Paste that lands while a Copy holds the operation lock waits for it
    # instead of failing with "another clipboard operation is already running".
    calls.clear()
    holder = (d / 'operation.lock').open('a')
    fcntl.flock(holder, fcntl.LOCK_EX)
    released = []

    def release():
        time.sleep(.3)
        released.append(time.monotonic())
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()

    thread = threading.Thread(target=release)
    started = time.monotonic()
    thread.start()
    with patch.object(b, 'focused', return_value=guest), patch.object(b, 'endpoint', side_effect=endpoint):
        main('paste')
    thread.join()
    assert calls == [('paste', b'fixture text')], calls
    assert released and released[0] - started >= .2, (released, started)

    # Copy keeps failing fast when it cannot take the lock: a second Copy must
    # not queue behind the first and clear its text later.
    holder = (d / 'operation.lock').open('a')
    fcntl.flock(holder, fcntl.LOCK_EX)
    calls.clear()
    started = time.monotonic()
    try:
        with patch.object(b, 'focused', return_value=guest), patch.object(b, 'endpoint', side_effect=endpoint):
            main('copy')
    except RuntimeError:
        pass
    else:
        raise AssertionError('concurrent Copy accepted')
    assert time.monotonic() - started < 1 and not calls
    fcntl.flock(holder, fcntl.LOCK_UN)
    holder.close()

# The shipped guest wrapper: clear, fixed Copy key, wait for the selection.
Path(tmp).mkdir(exist_ok=True)
fake = Path(tmp) / 'fake'
fake.mkdir()
served = fake / 'served'
keyed = fake / 'keyed'


def script(name, body):
    path = fake / name
    path.write_text('#!/bin/sh\n' + body)
    path.chmod(0o755)
    return str(path)


paste = script('wl-paste', f'[ -s {served} ] || exit 1\ncat {served}\n')
copy = script('wl-copy', f'case "$1" in\n  --clear) : > {served} ;;\n  --type) cat > {served} ;;\nesac\n')
key_copy = script('key-copy', f'printf %s "copied text" > {served}\n')
key_paste = script('key-paste', f'touch {keyed}\n')
key_silent = script('key-silent', 'exit 0\n')
template = (root / 'programs/mbox/clipboard-guest.sh.in').read_text()


def guest(action, key, paste_bin=paste, copy_bin=copy, data=None):
    out = fake / 'guest.sh'
    text = (template.replace('@@WL_PASTE@@', paste_bin).replace('@@WL_COPY@@', copy_bin)
            .replace('@@KEY@@', key).replace('@@PYTHON@@', '/bin/true')
            .replace('@@CUT@@', '/bin/true').replace('@@SWAYMSG@@', '/bin/true'))
    out.write_text(text)
    return subprocess.run(['bash', str(out), action], input=data,
                          capture_output=True, timeout=60)


contains = lambda done, needle: (needle in done.stderr, needle in done.stdout)
reads = fake / 'reads'


def counting(name, body):
    return script(name, f'echo read >> {reads}\n' + body)


served.write_text('stale previous text')
done = guest('copy', key_copy)
assert done.returncode == 0 and done.stdout == b'copied text', (done.returncode, done.stdout, done.stderr)
assert served.read_text() == 'copied text'
# Stage timings are diagnostics for the host log, never part of the payload.
assert contains(done, b'mbox diag [clipboard] guest copy') == (True, False), done

# A slow owner is asked ONCE and waited on. Asking again for every 10 ms is
# what stalled Electron/X11 windows for about a second per Copy.
reads.unlink(missing_ok=True)
slow_answer = counting('wl-paste-slow-answer', 'sleep 0.4\nprintf %s "slow text"\n')
served.write_text('stale previous text')
started = time.monotonic()
done = guest('copy', key_copy, paste_bin=slow_answer)
assert done.returncode == 0 and done.stdout == b'slow text', (done.returncode, done.stdout, done.stderr)
assert slow_answer and (reads.read_text().count('read')) == 1, reads.read_text()
assert time.monotonic() - started < 1.4

# An owner that publishes a selection and then never answers is not hammered:
# one retry, then Copy fails instead of freezing the window again.
reads.unlink(missing_ok=True)
slow_silent = counting('wl-paste-slow-silent', 'sleep 0.4\nexit 1\n')
done = guest('copy', key_copy, paste_bin=slow_silent)
assert done.returncode == 1 and not done.stdout, (done.returncode, done.stdout)
assert reads.read_text().count('read') <= 2, reads.read_text()

# No selection at all is a fast failure and costs no data request, so it is
# retried for the whole budget: the application may just not have answered yet.
reads.unlink(missing_ok=True)
fast_silent = counting('wl-paste-fast-silent', 'exit 1\n')
done = guest('copy', key_copy, paste_bin=fast_silent)
assert done.returncode == 1 and not done.stdout, (done.returncode, done.stdout)
assert reads.read_text().count('read') > 2, reads.read_text()

# An application that never answers is asked to copy twice: the second press
# covers a key press lost while the application was waking up from idle.
counted = fake / 'copy-keys'
key_counting = script('key-counting', f'printf "key\\n" >> {counted}\n')
done = guest('copy', key_counting, paste_bin=fast_silent)
assert done.returncode == 1 and not done.stdout, (done.returncode, done.stdout)
assert counted.read_text().count('key') == 2, counted.read_text()

# No new selection means no export: the broker must not see the old text.
served.write_text('stale previous text')
done = guest('copy', key_silent)
assert done.returncode == 1 and not done.stdout, (done.returncode, done.stdout)

# Paste imports first, then presses Paste only once this exact text is served.
keyed.unlink(missing_ok=True)
done = guest('paste', key_paste, data=b'imported text')
assert done.returncode == 0 and served.read_text() == 'imported text' and keyed.exists(), \
    (done.returncode, done.stderr)

# If the compositor never serves the payload, no Paste key is injected.
keyed.unlink(missing_ok=True)
served.unlink(missing_ok=True)
ignore = script('wl-copy-ignore', 'exit 0\n')
done = guest('paste', key_paste, copy_bin=ignore, data=b'imported text')
assert done.returncode == 1 and not keyed.exists(), (done.returncode, done.stderr)

# A compositor that keeps serving other text is not "our" text: no Paste key.
keyed.unlink(missing_ok=True)
stale = script('wl-paste-stale', 'printf %s "stale text"\n')
done = guest('paste', key_paste, paste_bin=stale, data=b'imported text')
assert done.returncode == 1 and not keyed.exists(), (done.returncode, done.stderr)

# Empty payloads are refused before any clipboard write.
served.unlink(missing_ok=True)
assert guest('paste', key_paste, data=b'').returncode == 1
print('PASS: one guest round trip per Copy/Paste, Paste waits for an in-flight Copy, '
      'guest wrapper clear/key/wait ordering, no stale export, no premature Paste key')
