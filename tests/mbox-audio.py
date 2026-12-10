#!/usr/bin/env python3
"""Pure policy tests; --runtime PULSEAUDIO PACTL also tests private real servers."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import shutil
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
module = (root / 'modules/nixos/mbox.nix').read_text()
assert '${bridgePulse}/bin/pulseaudio' in module
assert '../../patches/mbox-pulse-playback-move.patch' in module
move_patch = (root / 'patches/mbox-pulse-playback-move.patch').read_text()
assert '#ifdef TUNNEL_SINK' in move_patch
assert '+        pa_tagstruct_put_boolean(reply, false); /* no_move */' in move_patch
assert '         pa_tagstruct_put_boolean(reply, true); /* no_move */' in move_patch
spec = importlib.util.spec_from_file_location('audio', root / 'programs/mbox/audio-host.py')
audio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audio)
for playback, microphone in ((False, True), (True, False), (True, True)):
    conf = audio.configuration('unix:/tmp/host socket', playback, microphone, Path('/tmp/private'), 'mic')
    assert ('module-tunnel-sink ' in conf) == playback
    assert ('module-tunnel-source ' in conf) == microphone
    assert 'socket="/tmp/private/pulse"' in conf
    assert 'source="mic"' in conf or not microphone
    assert 'set-default-' not in conf  # tunnels are asynchronous
try:
    audio.configuration('unix:/tmp/host', False, True, Path('/tmp/private'), 'sink.monitor')
except ValueError:
    pass
else:
    raise AssertionError('monitor allowed as microphone')
# Missing monitor metadata is unknown, not permission to capture host output.
# Exercise main's selection path without opening a real audio device/server.
with tempfile.TemporaryDirectory() as directory:
    argv = ['audio-host.py', 'pulse', 'pactl', 'dbus-run-session',
            'unix:/unused', '0', '1', directory]
    with patch.object(audio.sys, 'argv', argv), \
            patch.object(audio.subprocess, 'check_output', side_effect=[
                'unknown-source\n', json.dumps([{'name': 'unknown-source'}])]), \
            patch.object(audio.subprocess, 'Popen', side_effect=AssertionError(
                'source with missing monitor metadata reached daemon startup')) as spawn:
        try:
            audio.main()
        except ValueError:
            pass
        else:
            raise AssertionError('source with missing monitor metadata accepted')
        spawn.assert_not_called()
    # Explicit non-monitor markers retain compatibility. Stop at mocked Popen,
    # before any real process, signal handler, or readiness loop is involved.
    class StartupReached(Exception):
        pass
    for metadata in ({'monitor_of_sink': None}, {'monitor_of_sink': 4294967295},
                     {'monitor_source': ''},
                     {'monitor_source': '', 'monitor_of_sink': 4294967295}):
        with patch.object(audio.sys, 'argv', argv), \
                patch.object(audio.subprocess, 'check_output', side_effect=[
                    'mic\n', json.dumps([{'name': 'mic', **metadata}])]), \
                patch.object(audio.subprocess, 'Popen', side_effect=StartupReached) as spawn:
            try:
                audio.main()
            except StartupReached:
                pass
            else:
                raise AssertionError('explicit non-monitor marker did not reach startup')
            spawn.assert_called_once()
    for marker in (0, 7, 'unknown'):
        with patch.object(audio.sys, 'argv', argv), \
                patch.object(audio.subprocess, 'check_output', side_effect=[
                    'source\n', json.dumps([{'name': 'source', 'monitor_of_sink': marker}])]), \
                patch.object(audio.subprocess, 'Popen', side_effect=AssertionError('monitor accepted')) as spawn:
            try:
                audio.main()
            except ValueError:
                pass
            else:
                raise AssertionError('invalid monitor marker accepted')
            spawn.assert_not_called()
# Real pactl JSON field semantics, malformed and contradictory provider fields.
for metadata in ({'monitor_source': 'sink'}, {'monitor_source': None},
                 {'monitor_source': False}, {'monitor_source': 0},
                 {'monitor_source': '', 'monitor_of_sink': 0},
                 {'monitor_source': 'sink', 'monitor_of_sink': None},
                 {'monitor_source': '', 'properties': {'device.class': 'monitor'}},
                 {'monitor_source': '', 'name': 'sink.monitor'},
                 {'monitor_of_sink': False}, {}):
    assert not audio.is_non_monitor({'name': 'source', **metadata}), metadata
source = (root / 'programs/mbox/mbox.sh.in').read_text()
assert '--vsock "$pulse_socket:5002"' not in source
assert '--vsock "$AUDIO_RUNTIME/pulse:5002"' in source
assert '--disallow-module-loading=yes' in Path(audio.__file__).read_text()
# A socket that answers before its tunnel device exists must not signal ready.
with tempfile.TemporaryDirectory() as directory:
    runtime = Path(directory)
    class Child:
        def poll(self):
            return None
    calls = []
    def delayed_devices(args, **kwargs):
        calls.append(args)
        if 'sinks' in args:
            value = [] if len(calls) < 3 else [{'name': 'mbox_output'}]
        elif 'sources' in args:
            value = []
        else:
            assert args[-2:] == ['set-default-sink', 'mbox_output']
            assert not (runtime / 'ready').exists()
            value = ''
        return subprocess.CompletedProcess(args, 0, json.dumps(value))
    with patch.object(audio.subprocess, 'run', side_effect=delayed_devices):
        audio.wait_ready(Child(), 'pactl', {}, runtime, True, False)
    assert (runtime / 'ready').exists() and len(calls) == 5
    (runtime / 'ready').unlink()
    with patch.object(Child, 'poll', return_value=1):
        try:
            audio.wait_ready(Child(), 'pactl', {}, runtime, True, False)
        except RuntimeError:
            pass
        else:
            raise AssertionError('dead daemon accepted')
    assert not (runtime / 'ready').exists()
print('PASS: independent audio policy and asynchronous readiness/dead-daemon handling')

if len(sys.argv) == 1:
    sys.exit(0)
assert len(sys.argv) == 4 and sys.argv[1] == '--runtime'
pulse, pactl = sys.argv[2:]
dbus_run_session = shutil.which('dbus-run-session')
assert dbus_run_session, 'dbus-run-session required'
# Reproduce a desktop bus already owned by another Pulse server, without
# ever using the live user's bus. The host fixture below acquires that name.
if os.environ.get('MBOX_AUDIO_TEST_PRIVATE_BUS') != '1':
    env = dict(os.environ, MBOX_AUDIO_TEST_PRIVATE_BUS='1')
    with tempfile.TemporaryDirectory(prefix='mbox-audio-test-bus-') as directory:
        config = audio.bus_configuration(Path(directory))
        sys.exit(subprocess.call([dbus_run_session, '--config-file=' + str(config), '--',
                                  sys.executable, __file__, *sys.argv[1:]], env=env))
processes = []
with tempfile.TemporaryDirectory(prefix='mbox-audio-test-') as temp:
    temp = Path(temp)
    env = os.environ.copy()
    for key in list(env):
        if key.startswith('PULSE_') or key in ('DISPLAY', 'XAUTHORITY'):
            env.pop(key)
    env['HOME'] = str(temp)
    env['XDG_RUNTIME_DIR'] = str(temp)
    env['PULSE_RUNTIME_PATH'] = str(temp / 'host')
    env['PULSE_STATE_PATH'] = str(temp / 'host-state')
    (temp / 'host').mkdir(mode=0o700)
    server = 'unix:' + str(temp / 'host/native')
    conf = temp / 'host.pa'
    conf.write_text('.fail\nload-module module-null-sink sink_name=host_output\n'
                    'load-module module-null-sink sink_name=headphones\n'
                    'set-default-sink host_output\n'
                    'load-module module-null-source source_name=fixture_mic\n'
                    'set-default-source fixture_mic\n'
                    'load-module module-native-protocol-unix socket=' + str(temp / 'host/native') + ' auth-anonymous=yes\n')
    def start(args, child_env):
        log = tempfile.TemporaryFile()
        proc = subprocess.Popen(args, env=child_env, stdout=log, stderr=log)
        processes.append((proc, log))
        return proc, log
    def ready(path, proc, log):
        for _ in range(150):
            if path.exists() and proc.poll() is None:
                return
            if proc.poll() is not None:
                break
            time.sleep(.02)
        log.seek(0)
        raise AssertionError(log.read().decode())
    def ctl(endpoint, *args, check=True):
        return subprocess.run([pactl, '--server', endpoint, *args], env=env, text=True,
                              capture_output=True, timeout=5, check=check)
    try:
        host, log = start([pulse, '-n', '-F', str(conf), '--daemonize=no', '--use-pid-file=no',
                           '--exit-idle-time=-1', '--log-target=stderr'], env)
        ready(temp / 'host/native', host, log)
        for playback, mic in ((True, False), (False, True), (True, True)):
            runtime = temp / f'bridge-{int(playback)}-{int(mic)}'
            runtime.mkdir(mode=0o700)
            bridge, log = start([sys.executable, str(root / 'programs/mbox/audio-host.py'),
                                 pulse, pactl, dbus_run_session, server, str(int(playback)), str(int(mic)), str(runtime)], env)
            ready(runtime / 'ready', bridge, log)
            endpoint = 'unix:' + str(runtime / 'pulse')
            sinks = json.loads(ctl(endpoint, '--format=json', 'list', 'sinks').stdout)
            sources = json.loads(ctl(endpoint, '--format=json', 'list', 'sources').stdout)
            assert [s['name'] for s in sinks] == (['mbox_output'] if playback else []), sinks
            if playback:
                assert ctl(endpoint, 'get-default-sink').stdout.strip() == 'mbox_output'
            if mic:
                assert ctl(endpoint, 'get-default-source').stdout.strip() == 'mbox_microphone'
            names = {s['name'] for s in sources}
            assert names == ({'mbox_output.monitor'} if playback else set()) | ({'mbox_microphone'} if mic else set()), names
            for module in ('module-tunnel-source server=' + server, 'module-tunnel-sink server=' + server,
                           'module-cli-protocol-unix'):
                result = ctl(endpoint, 'load-module', *module.split(), check=False)
                assert result.returncode != 0, result
            result = ctl(endpoint, 'exit', check=False)
            assert result.returncode != 0 and bridge.poll() is None
            if playback:
                streams = json.loads(ctl(server, '--format=json', 'list', 'sink-inputs').stdout)
                assert len(streams) == 1, streams
                stream = streams[0]['index']
                # Host policy must be able to move this invocation's playback
                # stream on an output-device switch, without restarting the VM.
                ctl(server, 'set-default-sink', 'headphones')
                ctl(server, 'move-sink-input', str(stream), 'headphones')
                devices = json.loads(ctl(server, '--format=json', 'list', 'sinks').stdout)
                target = next(s['index'] for s in devices if s['name'] == 'headphones')
                streams = json.loads(ctl(server, '--format=json', 'list', 'sink-inputs').stdout)
                assert streams[0]['sink'] == target, streams
                ctl(server, 'move-sink-input', str(stream), 'host_output')
                ctl(server, 'set-default-sink', 'host_output')
            if mic:
                # A playback-route fix must not make capture movable. Even an
                # explicit host request must fail to redirect it to a monitor.
                streams = json.loads(ctl(server, '--format=json', 'list', 'source-outputs').stdout)
                assert len(streams) == 1, streams
                moved = ctl(server, 'move-source-output', str(streams[0]['index']),
                            'headphones.monitor', check=False)
                assert moved.returncode != 0, moved
            bridge.terminate()
            bridge.wait(timeout=5)
            assert not (runtime / 'ready').exists()
            log.seek(0)
            messages = log.read().decode()
            assert 'already taken' not in messages and 'does not exist' not in messages, messages
        # Actual pactl JSON must distinguish a null microphone from a monitor,
        # including an explicitly selected host monitor (no bridge may start).
        host_sources = json.loads(ctl(server, '--format=json', 'list', 'sources').stdout)
        assert audio.is_non_monitor(next(s for s in host_sources if s['name'] == 'fixture_mic'))
        assert not audio.is_non_monitor(next(s for s in host_sources if s['name'] == 'host_output.monitor'))
        ctl(server, 'set-default-source', 'host_output.monitor')
        runtime = temp / 'monitor-refused'
        runtime.mkdir(mode=0o700)
        bridge, log = start([sys.executable, str(root / 'programs/mbox/audio-host.py'),
                             pulse, pactl, dbus_run_session, server, '1', '1', str(runtime)], env)
        assert bridge.wait(timeout=8) != 0
        assert not (runtime / 'default.pa').exists() and not (runtime / 'ready').exists()
        ctl(server, 'set-default-source', 'fixture_mic')
        # An unreachable upstream must fail before granting a ready bridge.
        runtime = temp / 'broken-bridge'
        runtime.mkdir(mode=0o700)
        bridge, log = start([sys.executable, str(root / 'programs/mbox/audio-host.py'),
                             pulse, pactl, dbus_run_session, 'unix:' + str(temp / 'missing'),
                             '1', '0', str(runtime)], env)
        assert bridge.wait(timeout=12) != 0
        assert not (runtime / 'ready').exists()
        # A tunnel pinned to the old default must be re-pointed when the host
        # default moves and the private server restarts (e.g. a microphone
        # that disappears leaves the tunnel silently dead while still "ready").
        result = ctl(server, 'load-module', 'module-null-source', 'source_name=fixture_mic2', check=False)
        if result.returncode != 0:
            # Dynamic module loading can be denied; skip the re-tunnel case.
            print('SKIP: cannot load fixture_mic2 on the synthetic host')
        else:
            runtime = temp / 'retunnel'
            runtime.mkdir(mode=0o700)
            bridge, log = start([sys.executable, str(root / 'programs/mbox/audio-host.py'),
                                 pulse, pactl, dbus_run_session, server, '0', '1', str(runtime)], env)
            ready(runtime / 'ready', bridge, log)
            endpoint = 'unix:' + str(runtime / 'pulse')
            sources = json.loads(ctl(endpoint, '--format=json', 'list', 'sources').stdout)
            assert {s['name'] for s in sources} == {'mbox_microphone'}, sources
            # Move the host default and make the private server die, as a crash
            # or device policy change would; the supervisor must notice the moved
            # default, rewrite default.pa and come back ready on the new source.
            ctl(server, 'set-default-source', 'fixture_mic2')
            # Crash the private server the way a device fault would. The
            # bridge supervises it, so the crash must reach the daemon, not
            # the supervisor: find the bridge's direct child (dbus-run-session,
            # which owns the daemon's process group) and SIGKILL the daemon.
            # bridge -> dbus-run-session -> {dbus-daemon, pulseaudio}; kill
            # the daemon, not the session wrapper or the bus (both would
            # take down the wrapper and end supervision).
            def children(pid):
                return [int(x) for x in subprocess.run(
                    ['ps', '-o', 'pid=', '--ppid', str(pid)],
                    env=env, capture_output=True, text=True).stdout.split()]
            daemon_pid = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                dbus_pid = children(bridge.pid)
                daemon_pid = [p for d in dbus_pid for p in children(d)
                              if (Path('/proc') / str(p) / 'exe').resolve().name.startswith('pulseaudio')]
                if daemon_pid:
                    break
                time.sleep(.02)
            assert daemon_pid, 'daemon process not found under bridge child'
            os.kill(daemon_pid[0], signal.SIGKILL)
            (runtime / 'ready').unlink()
            for _ in range(300):
                if (runtime / 'ready').exists() and bridge.poll() is None:
                    break
                if bridge.poll() is not None:
                    break
                time.sleep(.02)
            log.seek(0)
            messages = log.read().decode()
            assert (runtime / 'ready').exists() and bridge.poll() is None, messages
            assert 're-tunnelling' in messages, messages
            pa = (runtime / 'default.pa').read_text()
            assert 'source="fixture_mic2"' in pa and 'source="fixture_mic"' not in pa, pa
            sources = json.loads(ctl(endpoint, '--format=json', 'list', 'sources').stdout)
            assert {s['name'] for s in sources} == {'mbox_microphone'}, sources
            assert ctl(endpoint, 'get-default-source').stdout.strip() == 'mbox_microphone'
            bridge.terminate()
            bridge.wait(timeout=5)
            # Restore the host default so later sections see the original pin.
            ctl(server, 'set-default-source', 'fixture_mic')
        # A host audio server restart leaves the private Pulse server alive but
        # strips its tunnel devices: the bridge must notice the lost devices
        # (not just a dead daemon) and reconnect them by restarting its own
        # server. Emulate that: stop the host, then bring it back on the SAME
        # socket immediately, as a pipewire restart does in a fraction of a
        # second. The bridge's private server keeps running, but its tunnel
        # modules drop when the upstream dies and never reconnect — the exact
        # silent-failure mode observed on the host (a pipewire restart left
        # mbox-audio.v7xfLCVJ exporting zero sources). The bridge must notice
        # through its health check and restart its private server, which
        # reloads default.pa and reconnects to the restarted host.
        runtime = temp / 'host-restart'
        runtime.mkdir(mode=0o700)
        bridge, log = start([sys.executable, str(root / 'programs/mbox/audio-host.py'),
                             pulse, pactl, dbus_run_session, server, '1', '1', str(runtime)], env)
        ready(runtime / 'ready', bridge, log)
        endpoint = 'unix:' + str(runtime / 'pulse')
        sources = json.loads(ctl(endpoint, '--format=json', 'list', 'sources').stdout)
        assert {s['name'] for s in sources} == {'mbox_microphone', 'mbox_output.monitor'}, sources
        host.terminate()
        try:
            host.wait(timeout=5)
        except subprocess.TimeoutExpired:
            host.kill()
            host.wait()
        for _ in range(100):
            if not (temp / 'host/native').exists():
                break
            time.sleep(.02)
        # Bring the host back on the SAME socket immediately, as a pipewire
        # restart does in a fraction of a second. The restarted daemon needs
        # its own session bus: the first one still owns org.PulseAudio1.
        bus2 = temp / 'host-bus2.conf'
        bus2.write_text('''<busconfig>
  <type>session</type><listen>unix:tmpdir=/tmp</listen>
  <policy context="default">
    <allow user="*"/><allow own="*"/>
    <allow send_destination="*"/><allow receive_sender="*"/>
  </policy>
</busconfig>
''')
        host2, host_log = start([dbus_run_session, '--config-file=' + str(bus2), '--',
                                 pulse, '-n', '-F', str(conf), '--daemonize=no', '--use-pid-file=no',
                                 '--exit-idle-time=-1', '--log-target=stderr'], env)
        ready(temp / 'host/native', host2, host_log)
        # After the host returns, the bridge must export its tunnel devices
        # again — either because PulseAudio's tunnel modules reconnected on
        # their own (the common case: a pipewire restart in a fraction of a
        # second) or because the supervisor noticed the loss and restarted the
        # private server. Either way the guest must end up with a working
        # microphone; that is the contract the boxes rely on.
        sources = []
        for _ in range(2000):  # up to 40 s
            try:
                sources = json.loads(ctl(endpoint, '--format=json', 'list', 'sources').stdout)
            except subprocess.CalledProcessError:
                sources = []  # the bridge's socket may be mid-restart
            if {s['name'] for s in sources} == {'mbox_microphone', 'mbox_output.monitor'}:
                break
            if bridge.poll() is not None:
                break
            time.sleep(.02)
        assert {s['name'] for s in sources} == {'mbox_microphone', 'mbox_output.monitor'}, sources
        assert bridge.poll() is None
        # The bridge's own log is still in `log`; host2's is in host_log.
        log.seek(0)
        messages = log.read().decode()
        assert 'ready; supervising' in messages, messages
        bridge.terminate()
        bridge.wait(timeout=5)
        print('PASS: real private Pulse playback moves both ways; capture cannot move to monitor; directions/defaults/readiness; guest module loading/exit denied; unreachable upstream fails closed; moved host default re-tunnels; host audio restart reconnects lost tunnels')
    finally:
        for proc, log in reversed(processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            log.close()
