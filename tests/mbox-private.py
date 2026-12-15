#!/usr/bin/env python3
"""--private: the active directory is an anonymous standardized home.

Full launcher dry-run against a stub msb, private HOME/state, no VM and no
desktop. Private mode must mount the active directory as the guest home at the
standardized path, genericize the account, and name neither the host user, the
host home nor the canonical project path anywhere the guest can see. Also
covers the explicit incompatibilities, the --project variant, private-mode -P
translation and a default-mode control proving the harness detects the
difference.
"""
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'programs/mbox/mbox.sh.in').read_text()

PRIVATE_HOME = '/home/user'
PRIVATE_USER = 'user'
PRIVATE_NAME_HASH = hashlib.sha256(PRIVATE_HOME.encode()).hexdigest()[:12]


def make_launcher(tmp):
    source = (root / 'programs/mbox/mbox.sh.in').read_text()
    stub = tmp / 'msb-stub'
    # Absolute bash interpreter: sandboxed nix builds lack /usr/bin/env.
    stub.write_text('#!' + shutil.which('bash') + '\nexit 0\n')
    stub.chmod(0o700)
    tokens = {name: '' for name in re.findall(r'@@([A-Z_]+)@@', source)}
    tokens.update(PYTHON='python3', MSB=str(stub), IMAGE='fixture', CPUS='2',
                  MEMORY='1024M', NET_MODE='blocked', SHARE_STORE='1',
                  SHARE_PROFILE='0', RUN_AS_CALLER='1', ENV_BIN='/usr',
                  GUEST_BASH='/bin/bash', GUEST_SHELL_STORE='/bin/bash',
                  SWAP_MIB='8192', AGENT_WAIT='100')
    launcher = tmp / 'launcher'
    text = source
    for token, value in tokens.items():
        text = text.replace('@@' + token + '@@', value)
    text = text.replace('#!/usr/bin/env bash', '#!' + shutil.which('bash'), 1)
    launcher.write_text(text)
    launcher.chmod(0o700)
    return launcher


def destinations(argv):
    """Guest paths of every mount argument, mirroring the launcher's parser."""
    result = []
    for flag, arg in zip(argv, argv[1:]):
        if flag in ('--mount-dir', '--mount-file'):
            result.append(arg.split(':', 2)[1])
        elif flag in ('--tmpfs', '--mount-owned'):
            result.append(arg.split(':', 1)[0])
    return result


with tempfile.TemporaryDirectory(prefix='mbox-private-') as tmp_name:
    tmp = Path(tmp_name)
    home = tmp / 'host-home'
    project = home / 'project'
    project.mkdir(parents=True)
    (project / 'file.txt').write_text('fixture')
    launcher = make_launcher(tmp)
    state = tmp / 'state'
    environment = dict(os.environ, HOME=str(home), MBOX_SKIP_KVM_CHECK='1',
                       MSB_PATH=str(tmp / 'msb-stub'), MBOX_STATE_ROOT=str(state),
                       MSB_HOME=str(state / 'engine'))
    for key in ('MBOX_SANDBOX', 'MBOX_PROJECT', 'MBOX_DIAGNOSTICS'):
        environment.pop(key, None)
    host_user = subprocess.check_output(['id', '-un'], text=True).strip()

    def dry_run(*args):
        result = subprocess.run([str(launcher), '--dry-run', '--no-audio',
                                 '--no-config', *args, '--', 'true'],
                                cwd=project, env=environment,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        line = next(l for l in result.stdout.splitlines() if l.startswith('msb '))
        return shlex.split(line)

    # ---- private mode: the project becomes the standardized anonymous home --
    argv = dry_run('--private')
    def value_of(option):
        return argv[argv.index(option) + 1]
    assert value_of('--workdir') == PRIVATE_HOME
    assert '-e' in argv
    envs = {pair.split('=', 1)[0]: pair.split('=', 1)[1]
            for flag, pair in zip(argv, argv[1:]) if flag == '-e'}
    assert envs['HOME'] == PRIVATE_HOME
    assert envs['USER'] == PRIVATE_USER
    assert envs['LOGNAME'] == PRIVATE_USER
    assert envs['MBOX_PROJECT'] == PRIVATE_HOME
    mounts = [argv[i + 1] for i, flag in enumerate(argv) if flag == '--mount-dir']
    assert f'{project}:{PRIVATE_HOME}:rw,' in ' '.join(mounts) or \
        any(m.startswith(f'{project}:{PRIVATE_HOME}:rw,') for m in mounts), mounts
    # The canonical project path and the host home are mount sources only.
    for dest in destinations(argv):
        assert dest == PRIVATE_HOME or not (
            dest.startswith(str(home)) or f'/{host_user}' in dest), dest
    # The generic account, keyed to the caller's numeric ids, is all the guest
    # can resolve; the sandbox name derives from the guest-visible path.
    passwd = (state / 'passwd').read_text()
    group = (state / 'group').read_text()
    uid = os.getuid()
    assert passwd.startswith('root:x:0:0:root:/root:'), passwd
    assert f'{PRIVATE_USER}:x:{uid}:' in passwd, passwd
    fields = passwd.rstrip('\n').split('\n')[1].split(':')
    assert fields[0] == PRIVATE_USER and fields[2] == str(uid) and fields[5] == PRIVATE_HOME, fields
    assert f'root:x:0:\n{PRIVATE_USER}:x:' in group, group
    assert str(home) not in passwd and host_user not in passwd, passwd
    name = value_of('--name')
    assert name.startswith(f'mbox-{PRIVATE_NAME_HASH}-'), name
    # The private home replaces the per-project state home entirely.
    assert not any(m.startswith(str(state / 'projects') + '/') for m in mounts), mounts

    # ---- --project selects the directory private mode presents --------------
    other = tmp / 'elsewhere'
    other.mkdir()
    argv = dry_run('--private', '--project', str(other))
    mounts = [argv[i + 1] for i, flag in enumerate(argv) if flag == '--mount-dir']
    assert any(m.startswith(f'{other}:{PRIVATE_HOME}:rw,') for m in mounts), mounts

    # ---- -P inside the project keeps a home-relative guest path -------------
    argv = dry_run('--private', '-P', str(project / 'cache'))
    mounts = [argv[i + 1] for i, flag in enumerate(argv) if flag == '--mount-dir']
    assert any(m.split(':', 2)[1] == f'{PRIVATE_HOME}/cache' for m in mounts), mounts
    # The backing still lives outside the shared directory.
    backings = [Path(m.split(':', 2)[0]) for m in mounts
                if m.split(':', 2)[1] == f'{PRIVATE_HOME}/cache']
    assert backings and backings[0].is_relative_to(state), backings

    # ---- incompatibilities are explicit failures ----------------------------
    for args in (['--private', '-e'], ['--private', '-d']):
        result = subprocess.run([str(launcher), '--dry-run', '--no-audio',
                                 '--no-config', *args, '--', 'true'],
                                cwd=project, env=environment,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 2, (args, result.stdout, result.stderr)
        assert '--private' in result.stderr, (args, result.stderr)
        assert ('--ephemeral' in result.stderr or '--app-home' in result.stderr), (args, result.stderr)

    # ---- default-mode control: the same invocation names the host path ------
    argv = dry_run()
    envs = {pair.split('=', 1)[0]: pair.split('=', 1)[1]
            for flag, pair in zip(argv, argv[1:]) if flag == '-e'}
    assert envs['HOME'] == str(home) and envs['USER'] == host_user
    mounts = [argv[i + 1] for i, flag in enumerate(argv) if flag == '--mount-dir']
    assert any(m.startswith(f'{project}:{project}:rw,') for m in mounts), mounts
    assert not any(m.split(':', 2)[1] == PRIVATE_HOME for m in mounts), mounts

    # ---- private mode still keeps host-side diagnostics private (0600) ------
    result = subprocess.run([str(launcher), '--dry-run', '--no-audio',
                             '--no-config', '--private', '--diagnostics',
                             '--', 'true'],
                            cwd=project, env=environment,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    logs = list((state / 'logs').glob('diag-*.log'))
    assert len(logs) == 1, logs
    assert stat.S_IMODE(logs[0].stat().st_mode) == 0o600
    assert 'private: 1' in logs[0].read_text()

print('PASS: private mode mounts the active directory as an anonymous standardized home')
