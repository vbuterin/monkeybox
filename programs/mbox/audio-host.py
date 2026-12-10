#!/usr/bin/env python3
"""Private, non-reconfigurable Pulse server; never export the host native socket.

Only trusted startup config can load tunnels. The guest can monitor its own
playback, but cannot load modules, discover host devices or connect new tunnels.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

RESTART_WAIT = 2.0
RECONNECT_ATTEMPTS = 3
RECONNECT_WAIT = 30.0


def quote(value):
    # Pulse's startup/module argument parser uses double quotes and backslashes.
    if any(c in value for c in '\n\r\0'):
        raise ValueError('invalid Pulse argument')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def is_non_monitor(source):
    """Accept explicit non-monitor markers from pactl, never absence/guesswork.

    PulseAudio pactl JSON calls this field monitor_source (a sink name or "").
    Some providers expose the underlying libpulse monitor_of_sink index instead.
    If both are present, both must explicitly describe a non-monitor.
    """
    if not isinstance(source, dict):
        return False
    name = source.get('name')
    if not isinstance(name, str) or not name or name.endswith('.monitor'):
        return False
    known = False
    if 'monitor_source' in source:
        known = True
        if source['monitor_source'] != '':
            return False
    if 'monitor_of_sink' in source:
        known = True
        marker = source['monitor_of_sink']
        if marker is not None and not (type(marker) is int and marker == 4294967295):
            return False
    properties = source.get('properties', {})
    if not isinstance(properties, dict) or properties.get('device.class') == 'monitor':
        return False
    return known


def configuration(server, playback, microphone, runtime, source=None):
    lines = ['.fail']
    if playback:
        lines.append('load-module module-tunnel-sink server=' + quote(server) + ' sink_name=mbox_output')
    if microphone:
        if not source or source.endswith('.monitor'):
            raise ValueError('microphone must be a non-monitor source')
        lines.append('load-module module-tunnel-source server=' + quote(server) +
                     ' source=' + quote(source) + ' source_name=mbox_microphone')
    lines.append('load-module module-native-protocol-unix socket=' + quote(str(runtime / 'pulse')) +
                 ' auth-anonymous=yes')
    return '\n'.join(lines) + '\n'


def wait_ready(child, pactl, env, runtime, playback, microphone, timeout=8):
    # Tunnel devices are created asynchronously after connecting to the remote
    # server. A listening native socket alone is not a usable audio bridge.
    # A bridge is usable only while its tunnel devices exist: a restart of the
    # host audio server silently unloads them in PulseAudio's tunnel modules,
    # leaving a live server that exports nothing. Health is therefore checked
    # continuously: wait_ready returns as soon as the devices are present, and
    # health() tells the supervisor when to tear the server down and restart it.
    endpoint = 'unix:' + str(runtime / 'pulse')
    deadline = time.monotonic() + timeout
    def ctl(*args):
        return subprocess.run([pactl, '--server', endpoint, *args], env=env,
                              capture_output=True, text=True, timeout=1, check=True).stdout
    def devices():
        # wait_ready must distinguish 'not yet created' from 'query failed':
        # both keep waiting, but only a failed query is a server-level problem.
        try:
            sinks = json.loads(ctl('--format=json', 'list', 'sinks'))
            sources = json.loads(ctl('--format=json', 'list', 'sources'))
        except (subprocess.SubprocessError, json.JSONDecodeError):
            return 'error'
        if playback and not any(s['name'] == 'mbox_output' for s in sinks):
            return 'missing'
        if microphone and not any(s['name'] == 'mbox_microphone' for s in sources):
            return 'missing'
        return True
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError('private Pulse server exited before audio devices were ready')
        state = devices()
        if state is not True:
            # 'error' (socket/query failure) and 'missing' both keep waiting,
            # but a stale socket left over from a killed host server must be
            # removed before the restarted server can claim it.
            if state == 'error':
                try:
                    (runtime / 'pulse').unlink(missing_ok=True)
                except OSError:
                    pass
            time.sleep(.05)
            continue
        if playback:
            ctl('set-default-sink', 'mbox_output')
        if microphone:
            ctl('set-default-source', 'mbox_microphone')
        if child.poll() is not None:
            raise RuntimeError('private Pulse server exited during audio setup')
        (runtime / 'ready').touch()
        return
    raise RuntimeError('timed out waiting for private Pulse audio devices')

def health(child, pactl, env, runtime, playback, microphone):
    """True while the bridge's tunnel devices exist; False after a confirmed loss.

    A query that cannot be answered (server down, socket gone, bad JSON) is
    not evidence of device loss — the supervisor handles dead servers through
    child.wait(). Only an answered listing that lacks the expected devices
    counts as unhealthy, so a busy server is never torn down on a timeout.
    """
    if child.poll() is not None:
        return False
    endpoint = 'unix:' + str(runtime / 'pulse')
    def devices():
        try:
            result = subprocess.run([pactl, '--server', endpoint, '--format=json', 'list', 'sinks'],
                                    env=env, capture_output=True, text=True, timeout=1)
            if result.returncode != 0:
                return None
            sinks = json.loads(result.stdout)
            result = subprocess.run([pactl, '--server', endpoint, '--format=json', 'list', 'sources'],
                                    env=env, capture_output=True, text=True, timeout=1)
            if result.returncode != 0:
                return None
            sources = json.loads(result.stdout)
        except (subprocess.SubprocessError, json.JSONDecodeError):
            return None
        if playback and not any(s['name'] == 'mbox_output' for s in sinks):
            return False
        if microphone and not any(s['name'] == 'mbox_microphone' for s in sources):
            return False
        return True
    for _ in range(3):
        state = devices()
        if state is None:
            time.sleep(.1)
            continue
        return state
    return None


def bus_configuration(runtime):
    # No /etc dependency, activation directories, host services or discovery.
    config = runtime / 'bus.conf'
    config.write_text('''<busconfig>
  <type>session</type><listen>unix:tmpdir=/tmp</listen>
  <policy context="default">
    <allow user="*"/><allow own="*"/>
    <allow send_destination="*"/><allow receive_sender="*"/>
  </policy>
</busconfig>
''')
    return config


def main():
    pulse, pactl, dbus_run_session, server, playback, microphone, directory = sys.argv[1:]
    runtime = Path(directory)
    env = os.environ.copy()
    # Never inherit a guest or application-specific client configuration.
    env.pop('PULSE_CLIENTCONFIG', None)
    env['PULSE_SERVER'] = server
    source = None
    # The tunnel pins one host source; a source that disappears (unplug,
    # session policy) leaves the tunnel silently dead while the bridge still
    # reports ready. Track the host default so the tunnel can be re-pointed
    # when the private server restarts after it moved.
    last_default = None
    if microphone == '1':
        source = subprocess.check_output([pactl, 'get-default-source'], env=env, text=True, timeout=5).strip()
        sources = json.loads(subprocess.check_output([pactl, '--format=json', 'list', 'sources'],
                                                     env=env, text=True, timeout=5))
        selected = next((s for s in sources if s['name'] == source), None)
        if not is_non_monitor(selected):
            raise ValueError('default source is a monitor or lacks monitor metadata; select a microphone on the host')
        last_default = source

    runtime.mkdir(mode=0o700, exist_ok=True)
    config = runtime / 'default.pa'
    config.write_text(configuration(server, playback == '1', microphone == '1', runtime, source))
    daemon_config = runtime / 'daemon.conf'
    daemon_config.write_text('enable-shm = no\nenable-memfd = no\n')
    env['PULSE_CONFIG'] = str(daemon_config)
    # Private state/runtime avoids touching the live host daemon. The tunnel alone
    # reads the host authentication cookie (if needed); no cookie goes to the VM.
    env['PULSE_RUNTIME_PATH'] = str(runtime)
    env['PULSE_STATE_PATH'] = str(runtime / 'state')
    # Never compete for org.pulseaudio.Server on the user's session bus, or
    # let a daemon without DBUS_SESSION_BUS_ADDRESS auto-discover that bus.
    child_args = [dbus_run_session, '--config-file=' + str(bus_configuration(runtime)), '--', pulse, '--daemonize=no', '--use-pid-file=no', '--exit-idle-time=-1',
                  '--disallow-exit=yes', '--disallow-module-loading=yes',
                  '--log-target=stderr',
                  '-n', '-F', str(config)]
    child = subprocess.Popen(child_args, env=env, start_new_session=True)

    def stop(signum, frame):
        print(f'[mbox-audio] received signal {signum}', file=sys.stderr, flush=True)
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def kill_child():
        # dbus-run-session and Pulse belong to this invocation's process group.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()

    def query_host_default():
        name = subprocess.check_output([pactl, 'get-default-source'], env=env, text=True, timeout=5).strip()
        sources = json.loads(subprocess.check_output([pactl, '--format=json', 'list', 'sources'],
                                                     env=env, text=True, timeout=5))
        selected = next((s for s in sources if s['name'] == name), None)
        return name if is_non_monitor(selected) else None

    def restart():
        nonlocal child
        (runtime / 'ready').unlink(missing_ok=True)
        kill_child()
        child = subprocess.Popen(child_args, env=env, start_new_session=True)

    try:
        wait_ready(child, pactl, env, runtime, playback == '1', microphone == '1')
        print('[mbox-audio] ready; supervising', file=sys.stderr, flush=True)
        # Two independent failure modes, both silently killing a "ready" bridge:
        #  * the private server dies (handled below via its exit code);
        #  * the host audio server restarts, and PulseAudio's tunnel modules
        #    unload without reconnecting, leaving a live server that exports
        #    no devices. The server stays alive through this, so exit-code
        #    supervision alone never notices; health polling does. Restarting
        #    the private server reloads default.pa and the tunnels reconnect.
        # A restart after a *retunnel* must not chase a second moved default
        # with the new pin; after a tunnel-loss restart it may (the server
        # died on the old config), so only the retunnel flag is one-shot.
        retunnelled = False
        reconnects = 0
        while True:
            # child.poll() first: a dead server must be reaped through wait()
            # and handled as an exit, not as tunnel loss.
            if child.poll() is not None:
                code = child.wait()
                if code == 0 or retunnelled:
                    return code
                # The private server died with a microphone tunnel pinned:
                # check whether the host default changed; if so, re-point the
                # tunnel and restart once (guest streams reconnect on their
                # side).
                try:
                    current = query_host_default()
                except (subprocess.SubprocessError, subprocess.CalledProcessError,
                        json.JSONDecodeError) as error:
                    print(f'[mbox-audio] host source query failed ({error})', file=sys.stderr, flush=True)
                    return code
                if current is None:
                    print('[mbox-audio] host default is not a usable microphone; keeping current tunnel',
                          file=sys.stderr, flush=True)
                    return code
                if current == last_default:
                    return code
                print(f'[mbox-audio] host default moved to {current}; re-tunnelling',
                      file=sys.stderr, flush=True)
                last_default = current
                config.write_text(configuration(server, playback == '1', True, runtime, current))
                retunnelled = True
                restart()
                try:
                    wait_ready(child, pactl, env, runtime, playback == '1', microphone == '1')
                    print('[mbox-audio] re-tunnelled; supervising', file=sys.stderr, flush=True)
                except RuntimeError as error:
                    print(f'[mbox-audio] re-tunnel failed: {error}', file=sys.stderr, flush=True)
                    return code
                continue
            # Server alive: are its tunnel devices still there?
            state = health(child, pactl, env, runtime, playback == '1', microphone == '1')
            if state is True:
                time.sleep(RESTART_WAIT)
                continue
            if state is None:  # unanswered health query; give it one more beat
                time.sleep(.5)
                continue
            # Bounded retries: a host that stays down must not spin forever.
            # Each attempt waits RECONNECT_WAIT for the host to come back; after
            # RECONNECT_ATTEMPTS the bridge gives up (the guest sees the socket
            # die and its apps reconnect or fail, as they would on any crash).
            reconnects += 1
            if reconnects > RECONNECT_ATTEMPTS:
                print('[mbox-audio] tunnel devices lost and the host never came back; giving up',
                      file=sys.stderr, flush=True)
                return 1
            print(f'[mbox-audio] tunnel devices lost (host audio server restarted?); restarting private server (attempt {reconnects}/{RECONNECT_ATTEMPTS})',
                  file=sys.stderr, flush=True)
            deadline = time.monotonic() + RECONNECT_WAIT
            while time.monotonic() < deadline:
                # Wait for the host's socket to answer again before restarting:
                # the private server's tunnel modules fail to load against a
                # dead upstream, and a restart while the host is down would
                # burn one of the bounded attempts pointlessly.
                try:
                    if health(child, pactl, env, runtime, playback == '1', microphone == '1') is True:
                        break
                except (subprocess.SubprocessError, json.JSONDecodeError):
                    pass
                # health() only probes the bridge's own server; probe the host
                # through the tunnel's own endpoint instead.
                try:
                    subprocess.run([pactl, '--server', server, 'stat'], env=env,
                                   capture_output=True, timeout=1, check=True)
                    break
                except (subprocess.SubprocessError, subprocess.CalledProcessError):
                    time.sleep(.2)
            restart()
            try:
                wait_ready(child, pactl, env, runtime, playback == '1', microphone == '1')
                print('[mbox-audio] reconnected; supervising', file=sys.stderr, flush=True)
            except RuntimeError as error:
                print(f'[mbox-audio] reconnect failed: {error}', file=sys.stderr, flush=True)
                return 1
    finally:
        (runtime / 'ready').unlink(missing_ok=True)
        kill_child()


if __name__ == '__main__':
    sys.exit(main())
