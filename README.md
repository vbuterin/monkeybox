# Monkeybox

Explicit-grant Linux microVM environments built on **microsandbox + libkrun**.
Run development tools and software-rendered desktop applications with a private
home, a read-only Nix store, and explicit file/network/desktop grants.

Experimental, initially **x86_64 Linux with Nix and KVM**. NixOS is not required.
This is a standalone flake: no parent checkout, Spaces, host configuration,
credentials, application accounts or personal shell hooks are imported.

## Install / run

Install Nix with flakes enabled, and ensure your account can read/write `/dev/kvm`.
Use your distribution's normal KVM group/udev setup; do not run Monkeybox as root
or make KVM world-writable. Internet access is needed for the initial Nix build
unless you already have its dependencies. The built-in guest image needs no
registry download. Docker is **not** required to run or build this image.

From this checkout:

```sh
nix run . -- --help
nix build .
./result/bin/mbox -- bash -c 'id; ls'
nix profile install .
```

After publication, replace `.` with `github:vbuterin/monkeybox`.
`mbox` is the primary command; `monkeybox` is an alias in the installed package.
Existing `MBOX_*` environment variables and `~/.local/state/mbox` state paths are
retained deliberately. Do not run the old and new wrappers concurrently against
the same project/state; use `MBOX_STATE_ROOT` to test separately.

The default package contains a small CLI userland. The **desktop preset** adds
Firefox, Evince, feh and MPlayer. Visual mode discovers system and bundled fonts
without browser-specific paths:

```sh
nix run .#desktop -- -vic -- firefox
nix run .#desktop -- -vf ~/Downloads/*.pdf -- evince ~/Downloads/*.pdf
nix run .#desktop -- -af ~/Music -- mplayer -shuffle ~/Music/*
```

Visual mode requires an existing Wayland session. Audio requires a local Pulse
socket (including PipeWire-Pulse). Combined clipboard transfer requires Sway;
shortcut installation is manual and opt-in. Ordinary filtered visual mode lacks
a protocol GTK needs: use `-vc` for Firefox/GTK with the current Sway adapter.
Software rendering only; no host GPU, X socket, session bus or native PipeWire
socket is shared. Hardware camera support is experimental; see [camera](docs/mbox-camera.md).

Reproduce any failure with `--diagnostics`: one 0600 log per run collecting
launcher decisions, the guest preamble, input/clipboard/wine traces and msb
system logs; see [diagnostics](docs/mbox-diagnostics.md).

## Grants

Without an application profile, networking is blocked. Shipped browser/agent
profiles opt into internet; inspect `~/.mboxrc` or use `--no-config` for bare
explicit-grant behavior. The current project is shared read-write at its
canonical path; launching in your home instead uses the private guest home.
`--private` shares only the active directory, and presents it as a standardized
anonymous home (see below). Choose a small project directory rather than a
directory full of sensitive files.

| Option | Grant |
|---|---|
| `-f PATH...` | Selected existing files/directories, same-path read-write |
| `--private` | Anonymous box: the active directory is the guest home at a standardized path (`/home/user`), the account is the generic unprivileged `user`; no host username, paths or state are visible |
| `-i` | Public internet egress |
| `-p PORT` | Guest access to one host TCP service (sbox's `--allow-port`) |
| `--expose-port PORT` | Host access to one guest TCP service, on the same loopback port |
| `-v` | Software Wayland bridge, host-font discovery/copy and bundled-font mounts |
| `--read-only PATH` | Selected file/directory read-only; symlinks retain logical guest path |
| `-b` | Existing host sh/bash/zsh/fish startup files read-only (not histories) |
| `-a` | Audio output only (guest may monitor its own playback) |
| `-r` | Microphone input, independent of `-a` |
| `-c` | Guest-local desktop plus explicit Sway clipboard transfers; requires `-v` |
| `--float-window` | Host places the `-v` window floating 1280x800 centered (private Sway only); opt-in for apps needing a guaranteed desktop-size viewport, e.g. appimage-run |
| `-l` | Selected host camera stream for invocation lifetime |
| `-C STORE_PATH` | Export realized closure to a temporary read-only offline Nix cache |

Short options cluster; only the last letter may take arguments. Values are
separate arguments. `-af ~/Music -im 15000` is valid; `-afm` is not. Memory numbers
without suffixes are MiB. `-f` consumes non-option arguments until the next option
or `--`; put `--` before the application. Shells expand globs, not Monkeybox.
Missing values error. Application arguments after `--` are never reparsed.

The two port options point opposite ways, as in sbox. `-p 8012` lets the guest reach
the host's 8012 (egress). `--expose-port 8080` opens host `127.0.0.1:8080` and forwards
it to the guest's 8080 (ingress). Publishing reopens only the ingress direction, so
a blocked sandbox stays offline in the outbound direction. A published port lives
exactly as long as the invocation that opened it, because each invocation boots its
own VM.

A published port arrives at the guest's *network* address, and Monkeybox forwards it
into the guest's loopback, so a service that listens on `localhost`/`127.0.0.1` is
reachable from the host exactly like one that listens on `0.0.0.0`. Nothing has to
change in the service and no extra step is needed per run: inside the guest, the
published ports are watched, and one whose only listener is on the guest's loopback
gets the guest's own address bound and forwarded into the loop. A port a service
already serves on the network address is left untouched, so that case keeps the port
for itself, and the forward is withdrawn when the loopback listener stops, so a
restart that binds the network address still gets the port. Both directions of a
single port are independent: `-p 8080 --expose-port 8080` publishes a guest service
and still lets the guest reach a host one.

## Per-application defaults and shell startup files

On the first normal launch, Monkeybox silently installs its commented
[template](programs/mbox/default.mboxrc) as `~/.mboxrc` (mode 0600). Creation is
atomic and never replaces an existing file or symlink. Upgrades never overwrite
user edits. `--no-config`, `--config FILE`, help and management commands do not
create it. The file is data, never sourced as shell code.

```text
firefox:  -dvaicx -m 8192 --optional-file ~/Downloads ~/Screenshots
wine:     -dvx -m 8192 --env WINEDLLOVERRIDES=mscoree,mshtml=
evince:   -vc --no-internet -m 2048
gimp:     -vc --no-internet -m 4096
--online: -b --host-loopback -p 8000 -p 8012 -p 8080 -p 8545 --network open
```

One `name: flags` entry per line. The name is the command's basename, so a
Windows program inherits the `wine` entry only when wine itself is the command
(`mbox -- /nix/store/…/bin/wine setup.exe`); `mbox -- ./setup.exe` does not. The
wine entry's `--env WINEDLLOVERRIDES=mscoree,mshtml=` keeps wine's mscoree from
launching the modal wine-mono install dialog on the first boot of a prefix, and
`-d`/`-x` give every wine app one private prefix that only one session uses.
Quotes and `#` comments work; commands, globs,
backticks and shell substitutions are **not** evaluated. `~`, `${HOME}` and
`${XDG_CONFIG_HOME}`, `${XDG_CACHE_HOME}`, `${XDG_STATE_HOME}` expand explicitly.
`-f PATH...` requires existing writable resources; `--optional-file PATH...`
skips absent writable resources; `--read-only PATH...` skips absent read-only
resources. These list forms are configuration syntax (CLI `--read-only` takes
one path). Use `--` to append default **application arguments**, for example:
`mplayer: -a --no-visual --no-internet -- -novideo`. User application arguments
follow those defaults. `--warn "text"` prints an informational warning.

Names beginning with `--` define abbreviations: `mbox --online` starts the normal
project shell; `mbox --online pi` runs Pi. They are recognized only before the
command, cannot shadow built-in options, recurse, or select an implicit command.
Precedence is application defaults, then abbreviations, then explicit CLI flags.
An abbreviation specifying host ports replaces the application's default host-port
list, so an offline abbreviation does not retain online-only ports. Explicit CLI
port grants remain additive. Existing version-1 TOML configurations remain readable.

Profiles match the executable basename, not application arguments or commands
inside `sh -c`. Missing optional resource paths are skipped. A supplied config
replaces all defaults, rather than inheriting hidden grants. Profile flags precede
CLI flags: `--no-internet`, `--no-visual`, `--no-clipboard`, `--no-shell-rc`, etc.
can override scalar defaults. Mount/port grants are additive: use `--no-config`
to discard a profile's grants. `--project PATH` or a positional directory overrides
its project choice. Read-only grants do not downgrade a read-write project mount.

Shipped profiles separate browser Downloads access from agent resources. No
`world_knowledge`, credentials, host service ports, camera, microphone, swap or
live Signal profile is automatically shared. The Pi profile shares selected
model/skill/MCP configuration only; it does not grant server access. Other
harnesses can be configured identically without launcher changes. Profiles do not
install applications.

### Home modes and exclusive use

- Default: share the project directory read-write, with a persistent project home.
- `-d` / `--app-home`: do **not** share cwd; start at a private persistent HOME,
  keyed by a versioned hash of command basename and profile ID. Nix-store upgrades
  do not change this key. `--profile ID` requires `-d`; default ID is empty.
  Interpreter commands such as `python script.py` need explicit profile IDs if
  their state should be separated. An explicit project directory selects project
  mode instead of an application's `-d` default.
- `-e` / `--ephemeral`: fresh mode-0700 host directory under `/tmp`, mounted at
  guest HOME and removed on normal exit, launch failure or handled termination.
  It still shares the project directory and honors explicit persistence/grants.
  It is incompatible with `-d`, including `-d` supplied by a profile. Use
  `--no-config -e ...` to bypass such defaults. SIGKILL/host crashes may leave the
  temporary directory behind. This is cleanup, not secure erasure.
- `--private`: the active directory **is** the guest home, mounted at the
  standardized path `/home/user`, and the guest account is the generic
  unprivileged `user` (the caller's numeric ids, so host-side file ownership is
  unchanged). Processes see an ordinary single-user container host — the shape
  of Docker's `/root` default and of CI runner homes — and nothing else: no
  host username, group, home path, canonical project path or persistent guest
  state. Whatever the invocation explicitly grants (`-f`, `-b`, `-P`, devices,
  ports) still arrives at its canonical path or content; private mode hides
  what is not granted, it does not rewrite grants. `-P` paths inside the
  project keep home-relative guest paths, backed by state outside the shared
  directory. Incompatible with `-d` and `-e`. Launching from the host home
  itself therefore publishes the host home's contents as the guest home, by
  definition of the mode; choose a small project directory.

**CLI change:** `-e` no longer passes environment variables; use `--env NAME=value`.

`-x` / `--exclusive` refuses simultaneous cooperating launches using the same home.
`--exclusive-path PATH` additionally locks a canonical shared host resource across
profiles and state roots. Locks are outside guest mounts, acquired before VM boot,
held by the launcher/children, and released on process exit; duplicate requests
are deduplicated. Lock files remain intentionally. These advisory locks do not
stop host applications or Monkeybox launches omitting the lock flag.

App homes live below `$MBOX_STATE_ROOT/apps/<hash>/home` (default state root:
`~/.local/state/mbox`); VM image caches remain shared. To reuse an old helper home,
stop **all** instances using it, then run e.g.:

```sh
mbox --migrate-home ~/.local/state/mbox-apps/firefox/projects"$HOME"/home firefox
```

This copies into an absent app home without deleting the original. Never copy a
live database. A profile's `--previous-home PATH` guards against silently opening
a blank default app home when a legacy home exists; it does not migrate by itself.
Old project-mode helper homes remain untouched; explicitly copy wanted settings
into the normal project home after stopping the old applications.

`-b` propagates existing `.profile`, `.shrc`, Bash startup files, zsh startup files
(from `ZDOTDIR` when set), and fish `config.fish`, `conf.d`, `functions` and
`completions` (from `XDG_CONFIG_HOME` when set). Zsh/fish files land at conventional
paths in the private guest home. Histories, `fish_variables`, and whole host config
directories are not shared. Symlinks resolve on the host while retaining guest
startup-file destinations. RC code runs in the guest and can contain secrets:
review it before granting access. External files/plugins it sources are not
implicitly granted. POSIX shells do not agree on interactive RC behavior; `.shrc`
may require explicit `--env ENV=...`. `-b` does not install/select a shell: e.g.
`mbox -b -- zsh -i` requires zsh to be available. The default interactive shell
remains Bash. The old `programs.mbox.bashrc` option is removed; use `-b` or an
explicit `--read-only` grant instead.

## Configure without NixOS

Create your own flake using our builder:

```nix
{
  inputs.monkeybox.url = "github:vbuterin/monkeybox";
  inputs.nixpkgs.follows = "monkeybox/nixpkgs";
  outputs = { self, monkeybox, nixpkgs }: let
    pkgs = import nixpkgs { system = "x86_64-linux"; };
    box = monkeybox.lib.mkMonkeybox {
      inherit pkgs;
      settings = {
        packages = [ pkgs.python3 pkgs.git ];
        memory = "4096M";
        cpus = 2;
        # Optional additional explicitly shared/persistent resources:
        # allowedTCPPorts = [ 8012 ];      # guest may reach host:8012
        # publishedTCPPorts = [ 8080 ];    # host may reach guest:8080
        # bindReadOnly."/path/to/reference-data" = {};
        # shellHook = "export MY_VARIABLE=value";
      };
    };
  in { packages.x86_64-linux.default = box.package; };
}
```

`box.wrapper`, `box.clipboardPackage`, `box.config` and `box.options` are also
available. Options remain under `programs.mbox`. This uses `lib.evalModules`, not
`nixosSystem`. Host profile sharing, shell-file sharing, binds and additional
packages are off/empty by default. Private home state persists across launches;
no automatic venv setup, Pi credentials or host home migration is performed.

## Optional NixOS adapter

Import `monkeybox.nixosModules.default`, enable `programs.mbox`, and select packages
through the same options. Add only intended users to the `kvm` group explicitly:

```nix
programs.mbox.enable = true;
users.users.YOUR_USERNAME.extraGroups = [ "kvm" ];
```

Creating the group alone grants nobody access. After activation, log out and
back in (including restarting the graphical session); existing sessions retain
old groups. Check `id -nG` and `test -r /dev/kvm && test -w /dev/kvm`.
The adapter
installs the wrapper/broker and KVM group permissions; it does not install Sway
bindings, Noctalia patches or host-service grants.

## Managing instances

Each running sandbox registers itself at `/run/user/$UID/monkeybox`; `mbox-manage`
is host-side tooling over that registry:

- `mbox-manage list` prints an aligned table (ID, label, memory used, swap,
  process count, name); `mbox-manage list --json` emits the machine-readable
  array with the same data plus raw fields.
- Memory and swap are sampled inside each guest and cached for about 15
  seconds. A guest that is still booting or unreachable shows `-`, never 0.
  Swap that the instance runs without reads `not enabled`. Host RSS stays in
  the JSON (`host_rss_bytes`) but can double-count shared pages and is not
  shown in the table.
- `diagnostics`, `kill` and `unregister` accept an instance ID or the label
  shown by `list`. A label must identify exactly one running instance;
  ambiguity and stale entries are refused with an explanation instead of a
  generic failure.
- All commands print human-readable text by default. `diagnostics --json` and
  `kill --json` emit the single-line JSON that tooling parses (the same shape
  the Noctalia plugin consumes); `unregister` stays silent in both modes and
  errors always print as `{"error": ...}`.
- `diagnostics` writes allowlisted numeric counters to a private file in
  `/tmp` and prints its path. No command lines, environments, clipboard
  payloads or file contents are collected.

## Boundaries and limitations

Read [security](SECURITY.md), [clipboard integration](docs/mbox-clipboard.md),
[desktop](docs/mbox-desktop.md), [diagnostics](docs/mbox-diagnostics.md),
[Nix cache](docs/mbox-nix-cache.md), and
[testing](tests/README.md). This is not a universal desktop sandbox or a claim of
Qubes parity. Backend statfs accounting/performance and broader vsock lifecycle
questions remain unresolved; selected font mitigations do not repair them.

Noctalia UI modifications and personal host configuration intentionally remain
in the original NixOS repository. The broker offers payload-free `watch` activity
and explicit `preview` reads for optional UI integrations; it does not observe
all application-local Copy/Cut/Paste actions.

## Provenance / publication

Extracted from `vbuterin/nixos-example` commit `937f215` with portable packaging
and defaults added here. See [provenance](PROVENANCE.md). Initial validation was
on a NixOS Linux host using standalone package evaluation and private fixtures;
a non-NixOS distribution has **not yet been runtime-tested**.

Licensing of newly extracted first-party code must be selected by the owner
before advertising this as an open-source release; see `LICENSE-NOTICE.md`.
