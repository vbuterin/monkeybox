#!/usr/bin/env python3
"""Clipboard latency path: one guest round trip per action, Paste waits for Copy.

The user-visible bug was a Copy that stayed in flight for ~a second (clear,
inject, poll as three `msb exec` sessions) plus a Paste that refused to run
while that Copy was still holding the operation lock.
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


served.write_text('stale previous text')
done = guest('copy', key_copy)
assert done.returncode == 0 and done.stdout == b'copied text', (done.returncode, done.stdout, done.stderr)
assert served.read_text() == 'copied text'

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
