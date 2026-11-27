"""Host-only explicit text transfer. No socket or clipboard API exposed to guests."""
from contextlib import ExitStack
import ctypes
import fcntl
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
import uuid

LIMIT = 1024 * 1024
TTL = 300
# A janitor wakes between sweeps and exits as soon as there is nothing left to
# clean, with a hard lifetime cap so even a pathological filesystem cannot keep
# one alive indefinitely. Exactly one janitor exists per user session.
JANITOR_SWEEP_S = 10
JANITOR_LIFETIME_S = 1800


def _diag(msg):
    # --diagnostics: the launcher tees this host daemon's stderr into the run's
    # single log file, so clipboard transfers leave a trace next to the input
    # and waypipe events around them.
    if os.environ.get('MBOX_DIAGNOSTICS') == '1':
        print(f'mbox diag [clipboard] {msg}', file=sys.stderr, flush=True)


def die_with_parent():
    # Background helpers must never outlive their launcher: the expirer used to
    # sleep for the whole TTL per copy, and a watcher spawned per bar/plugin
    # reload accumulated across the day. SIGKILL leaves no escape hatch.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
    if libc.getppid() == 1:  # parent died between fork and prctl
        os._exit(0)


class ClipboardFailure(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__('clipboard operation refused')


# Stable, payload-free failure categories shared with the notification wrapper.
FOCUS, SESSION, TEXT, EXPIRED = 20, 21, 22, 23


def bounded(argv, env=None, data=None, discard=False, limit=8):
    # Regular temporary stdin avoids bidirectional pipe deadlocks. Runtime dir
    # is private; contents are unlinked before the subprocess is started.
    import tempfile
    with tempfile.TemporaryFile(dir=directory()) as stdin:
        if data is not None:
            stdin.write(data)
        stdin.seek(0)
        # Diagnostics keep the endpoint's own stderr (the guest helper's
        # payload-free stage timings) instead of dropping it on the floor.
        p = subprocess.Popen(argv, env=env, stdin=stdin, stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
                             stderr=None if os.environ.get('MBOX_DIAGNOSTICS') == '1' else subprocess.DEVNULL,
                             start_new_session=True)
        out = bytearray()
        try:
            sel = selectors.DefaultSelector()
            if discard:
                if p.wait(timeout=limit):
                    raise RuntimeError('clipboard endpoint failed')
                return b''
            sel.register(p.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + limit
            while True:
                if time.monotonic() >= deadline:
                    raise RuntimeError('clipboard operation timed out')
                if not sel.select(.1):
                    continue
                block = os.read(p.stdout.fileno(), 65536)
                if not block:
                    break
                out.extend(block)
                if len(out) > LIMIT:
                    raise ClipboardFailure(TEXT)
            if p.wait(timeout=2):
                raise RuntimeError('clipboard endpoint failed (text may be unavailable)')
            return bytes(out)
        finally:
            sel.close()
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            if p.stdout:
                p.stdout.close()


def directory():
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    st = runtime.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError('XDG_RUNTIME_DIR must be private and caller-owned')
    path = runtime / 'mbox-clipboard'
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise RuntimeError('unsafe clipboard runtime directory')
    return path


def spawn_janitor(path):
    """Start the singleton janitor; an already-running one simply keeps working."""
    subprocess.Popen(['@@PYTHON@@', __file__, 'janitor'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def janitor(path):
    """Singleton bounded cleaner for this session's clipboard artifacts.

    Replaces the per-copy expirer: one interpreter total, not one sleeping per
    copy for the whole TTL. Sweeps the expired transfer buffer, stale session
    registrations (dead launchers, including pid reuse) and abandoned activity
    temp files. Exits when nothing remains, so an idle session carries no
    clipboard processes at all; the next operation respawns it.
    """
    os.umask(0o077)
    with (path / 'janitor.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # a janitor is already on duty
        deadline = time.monotonic() + JANITOR_LIFETIME_S
        while time.monotonic() < deadline:
            work = 0
            buffer = path / 'buffer.json'
            if buffer.exists():
                try:
                    if time.monotonic() >= json.loads(buffer.read_text())['expires']:
                        buffer.unlink()
                    else:
                        work += 1
                except (OSError, ValueError, KeyError):
                    # Corrupt buffer: it can never expire on its own; remove it.
                    buffer.unlink(missing_ok=True)
            for registration in path.glob('session-*.json'):
                pid = registration.stem.split('-')[1]
                try:
                    record = json.loads(registration.read_text())
                    if start_time(int(pid)) == record['start']:
                        work += 1  # live launcher; keep watching it
                        continue
                except (OSError, ValueError, KeyError, IndexError, RuntimeError):
                    # An unreadable but fresh record is its writer's mid-write,
                    # and a fresh record may name a launcher that just died;
                    # only stale ones are provably abandoned.
                    try:
                        if time.monotonic() - registration.lstat().st_mtime < 60:
                            work += 1
                            continue
                    except OSError:
                        pass
                registration.unlink(missing_ok=True)  # dead or reused pid
            for temp in path.glob('activity-*'):
                try:
                    if time.monotonic() - temp.lstat().st_mtime > 60:
                        temp.unlink()
                except OSError:
                    pass
            if not work:
                return
            time.sleep(JANITOR_SWEEP_S)


def start_time(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]


def focused():
    tree = json.loads(bounded(['@@SWAYMSG@@', '-r', '-t', 'get_tree']))
    def walk(n):
        yield n
        for child in n.get('nodes', []) + n.get('floating_nodes', []):
            yield from walk(child)
    nodes = [n for n in walk(tree) if n.get('focused') and n.get('pid')]
    if len(nodes) != 1:
        raise ClipboardFailure(FOCUS)
    node = nodes[0]
    pid = int(node['pid'])
    # Waypipe forks connection workers. Sway reports the worker's SO_PEERCRED
    # PID, not necessarily the registered launcher. Walk host /proc ancestry.
    owner = pid
    registration = directory() / f'session-{owner}.json'
    for _ in range(32):
        if registration.exists() or owner <= 1:
            break
        owner = int(Path(f'/proc/{owner}/stat').read_text().rsplit(')', 1)[1].split()[1])
        registration = directory() / f'session-{owner}.json'
    if registration.exists():
        session = json.loads(registration.read_text())
        if session['start'] != start_time(owner) or session['sway'] != os.environ.get('SWAYSOCK'):
            raise ClipboardFailure(SESSION)
        if not session['enabled']:
            raise ClipboardFailure(SESSION)
        return (node['id'], pid, session)
    # Never mistake an unregistered proxy window for a host clipboard endpoint.
    exe = os.readlink(f'/proc/{pid}/exe')
    if Path(exe.removesuffix(' (deleted)')).name == 'waypipe':
        raise ClipboardFailure(SESSION)
    return (node['id'], pid, None)


def endpoint(target, action, data=None):
    session = target[2]
    if session is None:
        # Let wl-paste negotiate a text MIME alias (GTK/X11 need not offer
        # exactly text/plain;charset=utf-8). text() still validates the bytes.
        argv = (['@@WL_PASTE@@', '--no-newline', '--type', 'text']
                if action == 'export' else ['@@WL_COPY@@', '--clear']
                if action == 'clear' else ['@@WL_COPY@@', '--type', 'text/plain;charset=utf-8'])
        return bounded(argv, data=data, discard=action != 'export',
                       limit=2 if action == 'export' and data is None else 8)
    env = dict(os.environ, MSB_HOME=session['msb_home'],
               MSB_LIBKRUNFW_PATH=session['firmware'])
    # A Copy waits where the selection lives, and an application that has just
    # been woken from idle can need a couple of seconds to answer.
    argv = [session['msb'], 'exec', session['sandbox'], '--no-tty', '--stream',
            '--quiet', '--timeout', '6s' if action == 'copy' else '5s',
            '--user', session['user'], '--', '@@GUEST@@', action]
    return bounded(argv, env=env, data=data)


def application_key(target, key, cut_identity=None):
    if focused() != target:
        raise ClipboardFailure(FOCUS)
    if target[2] is not None:
        # Do not relay wtype's temporary host keymap through Waypipe/nested Sway:
        # real guest GTK received Ctrl+Escape for Ctrl+C on that path. The host
        # selects a fixed action in its registered VM; no guest->host input API.
        if key == 'x':
            endpoint(target, 'key-cut', cut_identity)
        else:
            endpoint(target, 'key-copy' if key == 'c' else 'key-paste')
        if focused() != target:
            raise ClipboardFailure(FOCUS)
        return
    # Use the same complete-keymap, fixed-action helper on both desktops.
    # wtype's per-command keymap is unsuitable for GTK editing shortcuts.
    exe = Path(os.readlink(f'/proc/{target[1]}/exe'))
    action = {'c': 'copy', 'v': 'paste', 'x': 'cut'}[key]
    if key == 'x':
        require_cut_target(target)
    if exe.name == 'foot' and str(exe).startswith('/nix/store/'):
        # Semantic keys avoid shell Ctrl+C and global Ctrl+Shift+C/V bindings.
        action += '-foot'
    bounded(['@@KEY@@', action])
    if focused() != target:
        raise ClipboardFailure(FOCUS)


def require_cut_target(target):
    if target[2] is not None:
        return endpoint(target, 'check-cut')
    exe = Path(os.readlink(f'/proc/{target[1]}/exe')).name
    # Terminal selections aren't editable application selections. In particular
    # never send Readline's Ctrl+X prefix into a shell after copying scrollback.
    if exe in {'foot', 'footclient', 'alacritty', 'kitty', 'wezterm-gui',
               'gnome-terminal-server', 'konsole', 'xterm', 'rxvt', 'urxvt',
               'st', 'terminator', 'xfce4-terminal', 'tilix', 'ghostty'}:
        raise RuntimeError('cut is not supported in terminals')


def copy_selection(target):
    if target[2] is not None:
        # One guest exec does clear, fixed Copy and the wait for the selection:
        # three round trips cost ~3x the handshake and made an early Paste race.
        try:
            return text(endpoint(target, 'copy'))
        except ClipboardFailure:
            raise
        except RuntimeError:
            raise RuntimeError('application did not provide a text selection') from None
    # Do not export a previous clipboard when Copy has no selection or fails.
    # This deliberately clears the source local clipboard before requesting Copy.
    endpoint(target, 'clear')
    application_key(target, 'c')
    deadline = time.monotonic() + 3
    # Ask for the data at most twice. Every request makes an Electron or X11
    # owner serialise its whole clipboard on its UI thread, so the old 50 ms
    # poll (40 requests) froze Signal-like windows for about a second. A fast
    # failure only means the selection is not published yet: nothing was
    # requested, so retrying is free.
    asked = 0
    while time.monotonic() < deadline:
        started = time.monotonic()
        try:
            data = text(endpoint(target, 'export'))
            if focused() != target:
                raise ClipboardFailure(FOCUS)
            return data
        except ClipboardFailure:
            raise
        except RuntimeError:
            asked += 1
            if time.monotonic() - started > .3 and asked > 1:
                break
            if focused() != target:
                raise ClipboardFailure(FOCUS)
            time.sleep(.02)
    raise RuntimeError('application did not provide a text selection')


def text(data):
    if len(data) > LIMIT or b'\0' in data:
        raise ClipboardFailure(TEXT)
    try:
        data.decode('utf-8', errors='strict')
    except UnicodeError:
        raise ClipboardFailure(TEXT) from None
    return data


def main():
    with ExitStack() as resources:
        return run(resources)


def record_activity(path, operation, duration=None):
    # Payload-free UI metadata, not a clipboard history or synchronization.
    event = path / 'activity.json'
    temp = path / ('activity-' + uuid.uuid4().hex)
    record = dict(at=time.monotonic(), operation=operation)
    if isinstance(duration, int) and duration >= 0:
        # Duration only; this path is latency-sensitive, so keep it observable.
        record['ms'] = duration
    temp.write_text(json.dumps(record))
    temp.replace(event)


def run(resources):
    os.umask(0o077)
    started = time.monotonic()
    path = directory()
    action = sys.argv[1]
    if action == 'pulse':
        operation = sys.argv[2] if len(sys.argv) > 2 else 'copy'
        if operation not in ('copy', 'export', 'paste', 'import', 'clear', 'cut', 'write'):
            raise RuntimeError('invalid activity')
        duration = sys.argv[3] if len(sys.argv) > 3 else ''
        record_activity(path, operation, int(duration) if duration.isdigit() else None)
        return
    if action == 'watch':
        die_with_parent()
        # The panel starts one of these per plugin instance. Bounding is by
        # reader liveness, not trust in the plugin host's child reaping: a
        # keepalive line every 30 s breaks (BrokenPipeError) as soon as the
        # reader is gone, and PR_SET_PDEATHSIG covers the bar restarting. The
        # panel ignores serial 0, so the keepalive is invisible to it.
        previous = None
        heartbeat = 0
        while True:
            try:
                event = json.loads((path / 'activity.json').read_text())
                at, operation = event['at'], event['operation']
                current = (at, operation) if 0 <= time.monotonic() - at < 2 else (0, '')
            except (OSError, ValueError, KeyError):
                current = (0, '')
            if current != previous:
                line = json.dumps(dict(text='', icon='clipboard',
                                       activity=current[1], serial=current[0]))
                previous = current
            elif heartbeat >= 200:  # ~30 s at 0.15 s per tick
                line = json.dumps(dict(text='', icon='clipboard', activity='', serial=0))
                heartbeat = 0
            else:
                heartbeat += 1
                time.sleep(.15)
                continue
            try:
                print(line, flush=True)
            except BrokenPipeError:
                return  # reader gone: bounded lifetime, never a leak
            time.sleep(.15)
    if action == 'janitor':
        janitor(path)
        return
    if action == 'preview':
        # Explicit user click only. Never invoked by the background indicator.
        # Read the host clipboard and transfer buffer separately: bar focus is
        # not authority to introspect an arbitrary guest's local clipboard.
        result = dict(host='', transfer='', hostStatus='No supported host text',
                      transferStatus='Empty or expired')
        try:
            result['host'] = text(bounded(['@@WL_PASTE@@', '--no-newline', '--type', 'text'])).decode('utf-8')
            result['hostStatus'] = 'Host clipboard (snapshot)'
        except (RuntimeError, OSError):
            pass
        with (path / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            buffer = path / 'buffer.json'
            if buffer.exists():
                record = json.loads(buffer.read_text())
                if time.monotonic() < record['expires']:
                    result['transfer'] = text(record['text'].encode('utf-8')).decode('utf-8')
                    result['transferStatus'] = 'Mbox transfer buffer (snapshot; not consumed)'
                else:
                    buffer.unlink()
        print(json.dumps(result))
        return
    if action == 'register':
        pid, enabled, msb, sandbox, user = sys.argv[2:]
        record = dict(start=start_time(int(pid)), enabled=enabled == '1', msb=msb,
                      sandbox=sandbox, user=user, msb_home=os.environ['MSB_HOME'],
                      firmware=os.environ['MSB_LIBKRUNFW_PATH'], sway=os.environ.get('SWAYSOCK'))
        (path / f'session-{int(pid)}.json').write_text(json.dumps(record))
        _diag(f"registered session pid={pid} enabled={record['enabled']} sandbox={sandbox}")
        # Registrations must be pruned when their launcher dies uncleanly.
        spawn_janitor(path)
        return
    if action == 'unregister':
        (path / f'session-{int(sys.argv[2])}.json').unlink(missing_ok=True)
        _diag(f"unregistered session pid={sys.argv[2]}")
        return
    if action in ('copy', 'export', 'paste', 'import', 'clear', 'cut', 'write'):
        # Nested helpers (binding echoes, double triggers) must not interleave:
        # a second clear would destroy the first helper's copied text mid-poll.
        # A Paste that lands while a Copy is still in flight waits for that Copy
        # instead of refusing: pressing the two keys quickly is normal usage.
        operation = resources.enter_context((path / 'operation.lock').open('a'))
        deadline = time.monotonic() + (3 if action in ('paste', 'import') else 0)
        while True:
            try:
                fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('another clipboard operation is already running')
                time.sleep(.02)
    with (path / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        buffer = path / 'buffer.json'
        if action == 'clear':
            buffer.unlink(missing_ok=True)
            return
        # Explicit shell I/O does not infer authority from the focused window.
        # write always targets the host local clipboard, read only the buffer.
        target = None if action in ('write', 'read') else focused()
        cut_identity = require_cut_target(target) if action == 'cut' else None
        if action in ('export', 'copy', 'cut', 'write'):
            # Invalidate any earlier transfer even when the new export fails.
            buffer.unlink(missing_ok=True)
            if action == 'write':
                data = text(sys.stdin.buffer.read(LIMIT + 1))
                endpoint((None, None, None), 'import', data)
            else:
                data = copy_selection(target) if action in ('copy', 'cut') else text(endpoint(target, 'export'))
                if focused() != target:
                    raise ClipboardFailure(FOCUS)
                if action == 'cut' and not data:
                    raise RuntimeError('refusing to cut an empty selection')
            ident = uuid.uuid4().hex
            buffer.write_text(json.dumps(dict(id=ident, expires=time.monotonic()+TTL,
                                             text=data.decode('utf-8'))))
            # One bounded janitor owns expiry and stale-artifact cleanup; reads
            # also expire lazily, so a failed spawn can never strand data.
            spawn_janitor(path)
            if action == 'cut':
                # Buffer is safely published first. Never delete following a
                # failed copy/store, changed focus, or changed clipboard payload.
                if focused() != target:
                    raise ClipboardFailure(FOCUS)
                if require_cut_target(target) != cut_identity:
                    raise ClipboardFailure(FOCUS)
                if text(endpoint(target, 'export')) != data:
                    raise RuntimeError('selection clipboard changed before Cut')
                application_key(target, 'x', cut_identity)
            print(f'mbox clipboard: text exported; expires in {TTL} seconds', file=sys.stderr)
            _diag(f'{action}: {len(data)} bytes buffered (ttl {TTL}s, {round((time.monotonic() - started) * 1000)} ms)')
        elif action in ('import', 'paste', 'read'):
            if not buffer.exists():
                raise ClipboardFailure(EXPIRED)
            record = json.loads(buffer.read_text())
            if time.monotonic() >= record['expires']:
                # A stale buffer cannot be delivered later; remove it now.
                buffer.unlink()
                raise ClipboardFailure(EXPIRED)
            # The buffer survives Paste: one Copy can feed several guests until
            # it expires or an explicit clear removes it. Failed deliveries also
            # keep it, so the Paste can simply be retried on the right window.
            data = text(record['text'].encode('utf-8'))
            if action == 'read':
                sys.stdout.buffer.write(data)
                return
            if focused() != target:
                raise ClipboardFailure(FOCUS)
            if action == 'paste' and target[2] is not None:
                # Import and the fixed Paste key in one guest exec; the helper
                # presses only after the compositor serves the new text.
                endpoint(target, 'paste', data)
                _diag(f'paste: {len(data)} bytes delivered to {target}')
                print('mbox clipboard: text imported and Paste requested')
            else:
                endpoint(target, 'import', data)
                _diag(f'{action}: {len(data)} bytes delivered to {target}')
                if action == 'paste':
                    application_key(target, 'v')
                    print('mbox clipboard: text imported and Paste requested')
                else:
                    print('mbox clipboard: text imported; use ordinary Ctrl+V')
        else:
            raise RuntimeError('expected copy, cut, paste, export, import, write, read or clear')
        # The indicator flash is written by this process: a second interpreter
        # start used to add more latency than the transfer itself.
        record_activity(path, 'export' if action in ('cut', 'write') else action,
                        round((time.monotonic() - started) * 1000))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Never print guest output, payloads or arbitrary exception strings.
        reason = {
            FOCUS: 'focus changed or no application is focused',
            SESSION: 'sandbox session is unregistered, stale, or lacks --clipboard',
            TEXT: 'text exceeds 1 MiB or is not valid UTF-8 without NUL',
            EXPIRED: 'transfer buffer is empty or expired; copy text or pipe text to xi first',
        }.get(exc.code if isinstance(exc, ClipboardFailure) else None,
              'clipboard endpoint failed or timed out (Cut also requires an editable non-terminal selection)')
        print('mbox clipboard: ' + reason, file=sys.stderr)
        sys.exit(exc.code if isinstance(exc, ClipboardFailure) else 1)
