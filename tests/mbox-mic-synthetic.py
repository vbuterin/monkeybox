#!/usr/bin/env python3
"""End-to-end guest microphone/speaker check; synthetic host Pulse server only.

Runs a synthetic host PulseAudio server whose default source carries a 440 Hz
tone, then boots the real guest with the production audio bridge (audio-host.py
tunnels, socat relays, PULSE_CLIENTCONFIG) and a real Firefox that measures the
microphone, enumerates devices and plays toward the output.
Usage: python3 tests/mbox-mic-synthetic.py WRAPPER
"""
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from mbox_test_tools import tool

pulse = tool('pulseaudio', 'bin/pulseaudio', '')
pactl = tool('pulseaudio', 'bin/pactl', '')
parec = tool('pulseaudio', 'bin/parec', '')
paplay = tool('pulseaudio', 'bin/paplay', '')
run_session = tool('dbus.out', 'bin/dbus-run-session', '')
firefox = tool('firefox', 'bin/firefox', '')
python = tool('python3.withPackages (p: [ p.dbus-next ])', 'bin/python3', '')
root_repo = Path(__file__).resolve().parents[1]

def host_server():
    """Synthetic host Pulse: null sink + tone virtual source, default selected."""
    host = Path(tempfile.mkdtemp(prefix='mbox-mic-host-'))
    host.chmod(0o700)
    (host/'pulse').mkdir()
    (host/'config.pa').write_text(
        'load-module module-null-sink sink_name=tone_sink\n'
        'load-module module-virtual-source source_name=tone_source master=tone_sink.monitor\n'
        'load-module module-native-protocol-unix socket='+str(host/'pulse/native')+' auth-anonymous=yes\n')
    wav = host/'tone.wav'
    rate = 48000
    with wave.open(str(wav),'w') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b''.join(struct.pack('<h', int(20000*math.sin(2*math.pi*440*i/rate)))
                               for i in range(rate*300)))
    daemon = host/'daemon.conf'
    daemon.write_text('enable-shm = no\nenable-memfd = no\n')
    env = dict(os.environ, XDG_RUNTIME_DIR=str(host), PULSE_CONFIG=str(daemon))
    env.pop('PULSE_SERVER', None)
    synth_log = open(host/'pulse-synth.log','w')
    server = subprocess.Popen([pulse, '-n', '-F', str(host/'config.pa'),
                               '--daemonize=no', '--use-pid-file=no', '--exit-idle-time=-1',
                               '--disallow-exit=yes', '--disallow-module-loading=yes'],
                              env=env, stdout=subprocess.DEVNULL, stderr=synth_log)
    endpoint = 'unix:'+str(host/'pulse/native')
    try:
        for _ in range(200):
            if server.poll() is not None:
                raise RuntimeError('synthetic host pulse exited early')
            try:
                subprocess.run([pactl,'--server',endpoint,'set-default-source','tone_source'],
                               env=env, check=True, capture_output=True, timeout=1)
                break
            except subprocess.SubprocessError:
                time.sleep(.05)
        else:
            raise RuntimeError('synthetic host pulse never became ready')
        player = subprocess.Popen([str(Path(pactl).parent/'paplay'), '--server', endpoint, str(wav)],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return server, player, env, endpoint, wav
    except BaseException:
        server.kill(); server.wait(); raise

def feed_tone(player, wav, env, endpoint, stop):
    while not stop.is_set():
        if player.poll() is not None:
            player = subprocess.Popen([str(Path(pactl).parent/'paplay'), '--server', endpoint, str(wav)],
                                      env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

with tempfile.TemporaryDirectory(prefix='mbox-mic-synthetic-') as tmp:
    root = Path(tmp)
    (root/'home').mkdir(); (root/'project').mkdir()
    (root/'project/mic-browser.py').write_bytes((root_repo/'tests/mbox-mic-browser.py').read_bytes())
    rate = 48000
    with wave.open(str(root/'project/tone.wav'),'w') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b''.join(struct.pack('<h', int(20000*math.sin(2*math.pi*440*i/rate)))
                               for i in range(rate*5)))
    env = dict(os.environ, HOME=str(root/'home'), MBOX_STATE_ROOT=str(root/'state'), MSB_HOME=str(root/'state/engine'))
    for key in ('MSB_PATH','MBOX_SANDBOX','DBUS_SESSION_BUS_ADDRESS','PIPEWIRE_REMOTE','PIPEWIRE_RUNTIME_DIR','PULSE_SERVER','PULSE_CLIENTCONFIG'):
        env.pop(key,None)
    wrapper = sys.argv[1]
    server, player, hostenv, endpoint, wav = host_server()
    # Prove the tone is flowing before anything guest-related starts.
    tone_check = []
    r = subprocess.run([pactl,'--server',endpoint,'--format=json','list','sink-inputs'],
                       env=hostenv, capture_output=True, timeout=2)
    tone_check.append(('sink_inputs_at_start', len(json.loads(r.stdout or '[]'))))
    cp = subprocess.Popen([str(Path(pactl).parent/'parecord'),'--server',endpoint,'--raw',
                           '--format=s16le','--rate=48000','--channels=1','-d','tone_source',str(Path(tempfile.gettempdir())/'tonecheck.raw')],
                          env=hostenv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import time as _t; _t.sleep(1)
    cp.terminate(); cp.wait()
    _raw = (Path(tempfile.gettempdir())/'tonecheck.raw')
    cap_out = _raw.read_bytes() if _raw.exists() else b''
    _raw.unlink(missing_ok=True)
    import array as arr2
    a2 = arr2.array('h'); a2.frombytes(cap_out[:len(cap_out)//2*2])
    tone_check.append(('tone_source_direct_peak', max((abs(s) for s in a2), default=0)))
    r = subprocess.run([pactl,'--server',endpoint,'--format=json','list','sink-inputs'],
                       env=hostenv, capture_output=True, timeout=2)
    tone_check.append(('sink_input_state', r.stdout[:260]))
    for probe in ('sink-inputs','sinks','source-outputs'):
        r = subprocess.run([pactl,'--server',endpoint,'--format=json','list',probe],
                           env=hostenv, capture_output=True, timeout=2)
        tone_check.append((probe+'_full', r.stdout[:1200]))
    print('DIAG tone check', tone_check, 'player rc', player.poll(), flush=True)
    speaker_seen = threading.Event()
    pull_seen = threading.Event()
    synth_outs = 0
    direct_probe = []
    timeline = []
    t0 = time.monotonic()
    stop = threading.Event()
    def watch_speakers():
        import glob
        while not stop.is_set():
            try:
                r = subprocess.run([pactl,'--server',endpoint,'--format=json','list','sink-inputs'],
                                   env=hostenv, capture_output=True, timeout=2)
                inputs = json.loads(r.stdout or '[]')
                if inputs:
                    speaker_seen.set()
                timeline.append((round(time.monotonic()-t0,1), len(inputs), player.poll()))
                r = subprocess.run([pactl,'--server',endpoint,'--format=json','list','source-outputs'],
                                   env=hostenv, capture_output=True, timeout=2)
                outs = json.loads(r.stdout or '[]')
                if outs:
                    pull_seen.set()
                    for so in outs:
                        if so.get('name') != 'tone_source.monitor': pass
                synth_outs = len(outs)
                # While the guest is up, its private audio server lives at
                # /tmp/mbox-audio.*: check the tunnel pulls and capture it
                # directly from this side.
                for rt in glob.glob('/tmp/mbox-audio.*'):
                    sock = rt+'/pulse'
                    if not os.path.exists(sock): continue
                    r = subprocess.run([pactl,'--server=unix:'+sock,'--format=json','list','source-outputs'],
                                       env=hostenv, capture_output=True, timeout=2)
                    if r.returncode == 0 and json.loads(r.stdout or '[]'):
                        pull_seen.set()
                    if len(direct_probe) < 3:
                        try:
                            cap = subprocess.Popen([str(Path(pactl).parent/'parec'),'--server=unix:'+sock,'--raw',
                                                    '--format=s16le','--rate=48000','--channels=1','-d','mbox_microphone','-'],
                                                   env=hostenv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            import time as _t2; _t2.sleep(1.5)
                            cap.terminate()
                            cap_out = cap.stdout.read(); cap_err = cap.stderr.read()[:120]
                            cap_rc = cap.wait()
                            import array as arr
                            a = arr.array('h'); a.frombytes(cap_out[:len(cap_out)//2*2])
                            direct_probe.append((len(cap_out), max((abs(s) for s in a), default=0), cap_rc, cap_err))
                        except Exception as e:
                            direct_probe.append(('probe-exception', repr(e)[:120]))
            except Exception:
                pass
            stop.wait(.5)
    watcher = threading.Thread(target=watch_speakers); watcher.start()
    tone = threading.Thread(target=feed_tone, args=(player,wav,hostenv,endpoint,stop)); tone.start()
    try:
        result = subprocess.run([wrapper,str(root/'project'),'--memory','4G','--network','blocked',
                                 '--audio','--microphone','--',python,'mic-browser.py',firefox,parec,paplay],
                                env=dict(env, PULSE_SERVER=endpoint),
                                stdin=subprocess.DEVNULL,capture_output=True,timeout=600)
    finally:
        try:
            r = subprocess.run([pactl,'--server',endpoint,'--format=json','list','sink-inputs'],
                               env=hostenv, capture_output=True, timeout=5)
            print('DIAG post-run synthetic alive:', r.returncode, r.stdout[:120], r.stderr[:200], flush=True)
        except Exception as e:
            print('DIAG post-run synthetic UNRESPONSIVE:', repr(e)[:200], flush=True)
        stop.set(); watcher.join(timeout=2); tone.join(timeout=2)
        player.terminate(); server.terminate()
        try: server.wait(timeout=3)
        except subprocess.TimeoutExpired: server.kill(); server.wait()
    print(result.stdout.decode(errors='replace')); print(result.stderr.decode(errors='replace'))
    evidence = Path('/tmp/mbox-mic-synthetic-latest'); evidence.mkdir(exist_ok=True)
    for p in (root/'project').iterdir():
        if p.suffix in ('.log','.trace'):
            (evidence/p.name).write_bytes(p.read_bytes())
    if (root/'project/result.json').exists():
        (evidence/'result.json').write_bytes((root/'project/result.json').read_bytes())
    print('DIAG paplay timeline', timeline[-12:], 'player rc', player.poll(), flush=True)
    print('DIAG speaker_seen', speaker_seen.is_set(), 'tunnel_pull_seen', pull_seen.is_set(),
          'synth_source_outputs', synth_outs, 'direct_probes', direct_probe, flush=True)
    import glob as _glob
    _logs = sorted(_glob.glob('/tmp/mbox-mic-host-*/pulse-synth.log'), key=os.path.getmtime)
    print('DIAG synth log:', (Path(_logs[-1]).read_text(errors='replace')[-3000:] if _logs else 'MISSING'), flush=True)
    print('DIAG wrapper stderr:', repr(result.stderr.decode(errors='replace')[-4000:]), flush=True)
    assert result.returncode == 0, result.returncode
    assert speaker_seen.is_set(), 'guest playback never reached the host sink (speaker path broken)'
    print('PASS: guest speaker loop reached the host synthetic sink; microphone carried the host-selected source')