#!/usr/bin/env python3
"""Broker policy tests without a real clipboard, compositor, VM or credentials."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('broker', root/'programs/mbox/clipboard.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

# The guest fixed-action endpoint checks identity supplied by the host before Cut.
import io
import runpy
from types import SimpleNamespace
cut = runpy.run_path(str(root/'programs/mbox/clipboard-guest-cut.py'))
cut_globals = cut['main'].__globals__
# Exercise the actual guest query path without SWAYSOCK or a sway binary on PATH.
# Fake IPC sockets remain inside a private temporary runtime, never the desktop.
import socket
with tempfile.TemporaryDirectory(prefix='mbox-cut-ipc-') as runtime, \
        patch.dict(os.environ, XDG_RUNTIME_DIR=runtime, SWAYSOCK='/wrong/ambient.sock'):
    first = socket.socket(socket.AF_UNIX)
    second = socket.socket(socket.AF_UNIX)
    try:
        address = str(Path(runtime) / f'sway-ipc.{os.getuid()}.123.sock')
        first.bind(address)
        assert cut['socket_path']() == address
        tree = {'nodes': [{'id': 7, 'pid': os.getpid(), 'focused': True}]}
        with patch.object(subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(tree).encode())) as query:
            assert cut['focused']('/fixture/swaymsg') == [7, os.getpid()]
            assert query.call_args.args[0] == ['/fixture/swaymsg', '-s', address, '-t', 'get_tree', '-r']
        second.bind(str(Path(runtime) / f'sway-ipc.{os.getuid()}.456.sock'))
        try:
            cut['socket_path']()
        except ValueError:
            pass
        else:
            raise AssertionError('ambiguous compositor accepted')
        Path(address).unlink()
        Path(runtime, f'sway-ipc.{os.getuid()}.456.sock').unlink()
        try:
            cut['socket_path']()
        except ValueError:
            pass
        else:
            raise AssertionError('missing compositor accepted')
    finally:
        first.close()
        second.close()
with patch.dict(cut_globals, focused=lambda _: [7, 42]), \
        patch.object(sys, 'argv', ['cut', 'key-cut', 'swaymsg', 'key']), \
        patch.object(subprocess, 'run') as inject:
    with patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b'[7,42]'))):
        cut['main']()
        inject.assert_called_once_with(['key', 'cut'], check=True, timeout=2)
    inject.reset_mock()
    with patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b'[8,42]'))):
        try:
            cut['main']()
        except ValueError:
            pass
        else:
            raise AssertionError('changed guest focus accepted')
    inject.assert_not_called()

with tempfile.TemporaryDirectory(prefix='mbox-clipboard-policy-') as tmp:
    os.environ['XDG_RUNTIME_DIR'] = tmp
    os.environ['SWAYSOCK'] = '/fixture/sway.sock'
    d = b.directory()
    host = (1, os.getpid(), None)
    calls = []
    def endpoint(target, action, data=None):
        calls.append((target, action, data))
        return b'fixture text' if action == 'export' else b''
    def main(action):
        with patch.object(sys, 'argv', ['broker', action]):
            b.main()
    def category(code, fn):
        try:
            fn()
        except b.ClipboardFailure as exc:
            assert exc.code == code
            return
        raise AssertionError('expected categorized failure')
    def refused(fn):
        try:
            fn()
        except (RuntimeError, UnicodeError, FileNotFoundError):
            return
        raise AssertionError('expected refusal')
    # Bound untrusted stdout before decoding; also reject binary payloads.
    refused(lambda: b.bounded([sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"x"*1100000)']))
    refused(lambda: b.text(b'\xff'))
    refused(lambda: b.text(b'hello\0world'))
    category(22, lambda: b.text(b'x' * (b.LIMIT + 1)))
    category(22, lambda: b.text(b'\xff'))
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'endpoint', side_effect=endpoint), \
            patch.object(subprocess, 'Popen'):
        main('export')
        assert (d/'buffer.json').stat().st_mode & 0o077 == 0
        main('import')
        assert calls[-1][2] == b'fixture text'
        # Persistence: a second guest imports the same buffer without a new Copy.
        main('import')
        assert calls[-1][2] == b'fixture text'
        main('export')
        record = json.loads((d/'buffer.json').read_text())
        record['expires'] = time.monotonic()-1
        (d/'buffer.json').write_text(json.dumps(record))
        count = len(calls)
        refused(lambda: main('import'))
        assert len(calls) == count and not (d/'buffer.json').exists()
        main('export'); main('clear')
        assert not (d/'buffer.json').exists()
    with patch.object(b, 'focused', side_effect=[host, (2, os.getpid(), None)]), \
            patch.object(b, 'endpoint', side_effect=endpoint):
        category(20, lambda: main('export'))
        assert not (d/'buffer.json').exists()
    # Unregistered Waypipe cannot be misclassified as a host application.
    tree = {'nodes': [{'id': 1, 'pid': os.getpid(), 'focused': True}]}
    with patch.object(b, 'bounded', return_value=json.dumps(tree).encode()), \
            patch.object(os, 'readlink', return_value='/nix/store/test-waypipe/bin/waypipe'):
        category(21, b.focused)
    with patch.object(b, 'bounded', return_value=json.dumps(tree).encode()), \
            patch.object(os, 'readlink', return_value='/nix/store/not-waypipe/bin/editor'):
        assert b.focused()[2] is None
    record = dict(start=b.start_time(os.getpid()), enabled=False, sway='/fixture/sway.sock')
    (d/f'session-{os.getpid()}.json').write_text(json.dumps(record))
    with patch.object(b, 'bounded', return_value=json.dumps(tree).encode()):
        refused(b.focused)
        record['enabled'] = True
        record['start'] = 'wrong-start-time'
        (d/f'session-{os.getpid()}.json').write_text(json.dumps(record))
        refused(b.focused)
    calls.clear()
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'endpoint', side_effect=endpoint), \
            patch.object(b, 'application_key') as key, patch.object(subprocess, 'Popen'):
        main('copy')
        assert [c[1] for c in calls] == ['clear', 'export']
        key.assert_called_once_with(host, 'c')
        main('paste')
        assert calls[-1][1:] == ('import', b'fixture text')
        assert key.call_args.args == (host, 'v')
        # Paste never consumes the transfer buffer: one Copy can feed several
        # guests until it expires or an explicit clear removes it.
        assert (d/'buffer.json').exists()
        main('paste')
        assert calls[-1][1:] == ('import', b'fixture text')
        assert (d/'buffer.json').exists()
    # A slow application is asked once and waited on, not polled every 50 ms:
    # an Electron or X11 owner serves each request on its UI thread, and that
    # repeated work is what froze windows for about a second per Copy.
    asked = []
    def slow_export(target, action, data=None):
        if action != 'export':
            return b''
        asked.append(time.monotonic())
        time.sleep(.35)
        raise RuntimeError('clipboard endpoint failed')
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'endpoint', side_effect=slow_export), \
            patch.object(b, 'application_key'):
        try:
            b.copy_selection(host)
        except RuntimeError as exc:
            assert 'did not provide' in str(exc), exc
        else:
            raise AssertionError('Copy accepted a stalled application')
    assert len(asked) <= 2, asked
    assert asked[1] - asked[0] >= .3, asked
    # Shell I/O is explicit host clipboard access, independent of focus.
    import io
    from types import SimpleNamespace
    payload = b'line one\nline two\n'
    with patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(payload))), \
            patch.object(b, 'focused', side_effect=AssertionError('must not inspect focus')), \
            patch.object(b, 'endpoint') as local, patch.object(subprocess, 'Popen'):
        main('write')
        local.assert_called_once_with((None, None, None), 'import', payload)
        output = io.BytesIO()
        with patch.object(sys, 'stdout', SimpleNamespace(buffer=output)):
            main('read')
        assert output.getvalue() == payload and (d/'buffer.json').exists()
    # Copy/store must precede Cut. Reject terminals, empty text and races.
    def cut_key(target, key, identity):
        assert key == 'x'
        assert json.loads((d/'buffer.json').read_text())['text'] == 'fixture text'
    with patch.object(b, 'focused', return_value=host), \
            patch.object(os, 'readlink', return_value='/nix/store/fixture/bin/editor'), \
            patch.object(b, 'copy_selection', return_value=b'fixture text'), \
            patch.object(b, 'endpoint', side_effect=endpoint), \
            patch.object(b, 'application_key', side_effect=cut_key) as key, patch.object(subprocess, 'Popen'):
        main('cut')
        key.assert_called_once_with(host, 'x', None)
        key.reset_mock()
        with patch.object(b, 'copy_selection', side_effect=RuntimeError('copy failed')):
            refused(lambda: main('cut'))
        key.assert_not_called()
        with patch.object(b, 'copy_selection', return_value=b''):
            refused(lambda: main('cut'))
        key.assert_not_called()
        with patch.object(b, 'endpoint', return_value=b'changed'):
            refused(lambda: main('cut'))
        key.assert_not_called()
        with patch.object(b, 'focused', side_effect=[host, host, (2, host[1], None)]):
            category(20, lambda: main('cut'))
        key.assert_not_called()
        with patch.object(os, 'readlink', return_value='/nix/store/fixture/bin/foot'):
            refused(lambda: main('cut'))
        key.assert_not_called()
    guest = (1, host[1], {'enabled': True})
    with patch.object(b, 'focused', return_value=guest), \
            patch.object(b, 'copy_selection', return_value=b'fixture text'), \
            patch.object(b, 'endpoint', side_effect=endpoint) as remote, \
            patch.object(subprocess, 'Popen'):
        main('cut')
        assert [c.args[1] for c in remote.call_args_list] == ['check-cut', 'check-cut', 'export', 'key-cut']
        with patch.object(b, 'require_cut_target', side_effect=[b'[1,2]', b'[3,4]']):
            remote.reset_mock()
            category(20, lambda: main('cut'))
            assert not any(c.args[1] == 'key-cut' for c in remote.call_args_list)
    # A failed Copy cannot export the old buffer.
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'endpoint', side_effect=endpoint), \
            patch.object(b, 'application_key', side_effect=RuntimeError('focus changed')):
        refused(lambda: main('copy'))
        assert not (d/'buffer.json').exists()
    # Host Foot gets semantic clipboard keys, never Ctrl+C (SIGINT) or the
    # globally bound Ctrl+Shift+C/V. A guest title cannot select this path.
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'bounded') as send, \
            patch.object(os, 'readlink', return_value='/nix/store/fixture-foot/bin/foot'):
        b.application_key(host, 'c')
        assert send.call_args.args[0] == ['@@KEY@@', 'copy-foot']
        b.application_key(host, 'v')
        assert send.call_args.args[0] == ['@@KEY@@', 'paste-foot']
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'bounded') as send, \
            patch.object(os, 'readlink', return_value='/nix/store/fixture/bin/editor'):
        b.application_key(host, 'x')
        assert send.call_args.args[0] == ['@@KEY@@', 'cut']
    # Host GTK uses the same complete-keymap helper as guests. Do not regress
    # to wtype's tiny keymap (or its easily reversed modifier CLI flags).
    with patch.object(b, 'focused', return_value=host), patch.object(b, 'bounded') as send, \
            patch.object(os, 'readlink', return_value='/nix/store/fixture-evince/bin/evince'):
        b.application_key(host, 'c')
        assert send.call_args.args[0] == ['@@KEY@@', 'copy']
        b.application_key(host, 'v')
        assert send.call_args.args[0] == ['@@KEY@@', 'paste']
    # Text MIME negotiation accepts aliases, never arbitrary binary formats.
    with patch.object(b, 'bounded', return_value=b'plain text') as read:
        assert b.endpoint(host, 'export') == b'plain text'
        assert read.call_args.args[0] == ['@@WL_PASTE@@', '--no-newline', '--type', 'text']
    guest_target = (1, os.getpid(), {'sandbox': 'fixture'})
    with patch.object(b, 'focused', return_value=guest_target), patch.object(b, 'bounded') as send, \
            patch.object(b, 'endpoint') as guest_endpoint:
        b.application_key(guest_target, 'c')
        guest_endpoint.assert_called_once_with(guest_target, 'key-copy')
        b.application_key(guest_target, 'v')
        assert guest_endpoint.call_args.args == (guest_target, 'key-paste')
        send.assert_not_called()  # Never inject guest editing keys on the host.
print('CLIPBOARD_POLICY_OK: host Foot semantic keys,  copy/paste sequencing, stale-copy invalidation,  bounds, encoding, expiry, paste persistence, focus change, stale PID, disabled/unregistered proxy')
