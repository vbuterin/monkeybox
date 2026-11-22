#!/usr/bin/env python3
"""Copy/Paste chord choice: terminals get XF86Copy/XF86Paste, editors Ctrl+C/V.

The helper asks the compositor which toplevel is activated, because the same
chord cannot serve both: Ctrl+C is SIGINT in a terminal, and XF86Copy is unused
everywhere else. A terminal that received Ctrl+C would interrupt the running
command instead of copying.

    python3 tests/mbox-key-terminal.py /nix/store/...-mbox/bin/mbox
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

wrapper = str(Path(sys.argv[1]).resolve())
broker = re.search(r'(/nix/store/[^ ]+/bin/mbox-clipboard) register', Path(wrapper).read_text())[1]
source = Path(re.search(r'(/nix/store/[^ ]+-mbox-clipboard\.py)', Path(broker).read_text())[1]).read_text()
key_helper = re.search(r"'(/nix/store/[^']+-mbox-clipboard-key-[^']*)'", source)[1]
swaymsg = re.search(r"bounded\(\['([^']+swaymsg)'", source)[1]
sway = str(Path(swaymsg).with_name('sway'))
sys.path.insert(0, str(Path(__file__).parent))
from mbox_test_tools import tool
gtk = tool('gtk3', 'lib/libgtk-3.so.0',
           '/nix/store/ipf3pkb2853bklrmlq3f59pxhyrh44p4-gtk+3-3.24.52/lib/libgtk-3.so.0')

root = Path(tempfile.mkdtemp(prefix='mbox-key-terminal-'))
runtime = root / 'runtime'
runtime.mkdir(mode=0o700)
env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), HOME=str(root),
           WLR_BACKENDS='headless', WLR_RENDERER='pixman', WLR_LIBINPUT_NO_DEVICES='1')
for name in ('DISPLAY', 'WAYLAND_DISPLAY', 'SWAYSOCK'):
    env.pop(name, None)
(root / 'sway.conf').write_text('output * mode 1280x800\n'
                                'seat seat0 fallback true\n'
                                'seat seat0 keyboard_grouping none\n'
                                'default_border none\n'
                                'focus_follows_mouse no\n'
                                'xwayland disable\n')
log = (root / 'sway.log').open('w')
compositor = subprocess.Popen([sway, '-c', str(root / 'sway.conf')], env=env, stdout=log, stderr=log)
for _ in range(200):
    sockets = [p for p in runtime.glob('wayland-*') if p.is_socket()]
    ipcs = [p for p in runtime.glob('sway-ipc*') if p.is_socket()]
    if sockets and ipcs:
        break
    time.sleep(.05)
assert sockets and ipcs, (root / 'sway.log').read_text()[-2000:]
env.update(WAYLAND_DISPLAY=sockets[0].name, SWAYSOCK=str(ipcs[0]))
fixture = Path(__file__).parent / 'mbox-gtk-clipboard-app.py'
failures = []


def check(label, condition, detail=''):
    print(('PASS: ' if condition else 'FAIL: ') + label + (f' {detail}' if detail else ''), flush=True)
    if not condition:
        failures.append(label)


def walk(node):
    yield node
    for child in node.get('nodes', []) + node.get('floating_nodes', []):
        yield from walk(child)


def chord(action, program):
    """Return (app_id, chord) the helper resolves for the activated window."""
    home = root / f'app-{program}-{action}'
    home.mkdir(exist_ok=True)
    app = subprocess.Popen([sys.executable, str(fixture), gtk, str(home), program], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    targets = []
    for _ in range(200):
        if (home / 'entry-ready').exists():
            tree = json.loads(subprocess.run([swaymsg, '-r', '-t', 'get_tree'], env=env,
                                             capture_output=True).stdout)
            targets = [node for node in walk(tree) if node.get('pid') == app.pid]
            if targets:
                break
        time.sleep(.05)
    assert targets, f'{program} window never mapped'
    subprocess.run([swaymsg, f"[con_id={targets[0]['id']}] focus"], env=env, capture_output=True)
    time.sleep(.3)
    result = subprocess.run([key_helper, action], env=dict(env, MBOX_DIAGNOSTICS='1'),
                            capture_output=True, text=True)
    app.kill()
    app.wait()
    assert result.returncode == 0, (action, result.returncode, result.stderr)
    line = re.search(r'mbox diag \[clipboard-key\] app=(\S+) chord=(\w+)', result.stderr)
    assert line, result.stderr
    return line[1], line[2]


for program, expected in (('foot', 'semantic'), ('alacritty', 'semantic'), ('xterm', 'semantic'),
                          ('org.gnome.TextEditor', 'ctrl'), ('firefox', 'ctrl'), ('Signal', 'ctrl')):
    app_id, chord_name = chord('copy', program)
    check(f'{program} copy uses the {expected} chord', chord_name == expected, f'app={app_id} chord={chord_name}')

app_id, chord_name = chord('paste', 'foot')
check('foot paste uses the semantic chord', chord_name == 'semantic', f'app={app_id} chord={chord_name}')
app_id, chord_name = chord('paste', 'firefox')
check('firefox paste uses Ctrl+V', chord_name == 'ctrl', f'app={app_id} chord={chord_name}')
app_id, chord_name = chord('cut', 'foot')
check('cut stays on Ctrl+X in a terminal', chord_name == 'ctrl', f'app={app_id} chord={chord_name}')
app_id, chord_name = chord('copy-foot', 'firefox')
check('copy-foot forces the semantic chord', chord_name == 'semantic', f'app={app_id} chord={chord_name}')

compositor.terminate()
compositor.wait()
if failures:
    print(f'FAILED: {len(failures)} chord checks', flush=True)
    print((root / 'sway.log').read_text()[-3000:], flush=True)
else:
    print('KEY_TERMINAL_OK: terminal-aware Copy/Paste chords', flush=True)
sys.exit(1 if failures else 0)
