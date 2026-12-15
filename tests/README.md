# Tests

## Application profiles and host resources

`python3 tests/mbox-app-policy.py` tests the real parser/re-exec, compact rules,
profile IDs, app homes, named abbreviations, private flock contention/release,
explicit migration and temporary-home creation/cleanup. No live apps or VMs.

`python3 tests/mbox-resources.py` uses a private HOME and synthetic fontconfig
output. Tests concurrent/atomic first-use `.mboxrc` creation, no overwrite of
files or dangling symlinks, strict compact-rule/legacy TOML validation, program-specific grants,
CLI override/command boundaries, read-only symlink destinations and collisions,
sh/bash/zsh/fish RC selection, and visual-only font copying. Full launcher dry-runs
use a private Unix socket without touching live input, profiles or VM state, and
cover the TTY relay decision: only an explicit desktop opt-in (-c or
--desktop-layout) gives an explicit command --no-tty, while terminal programs
such as pi keep the PTY (msb --no-tty stdin never reports EOF and would hang them).
This does not replace packaged VM/font-rendering tests. The headless Firefox
runtime test now makes its required font-directory grant explicitly.

`python3 tests/mbox-diagnostics.py` dry-runs the real launcher with
`--diagnostics` against a stub msb (private HOME/state, no VM): one 0600 log
per run, header/profile/mounts/session sections, teed stdout and stderr, the
MBOX_DIAGNOSTICS=1 guest environment argument, the exit-trap footer with the
msb system log, section order, and no logs directory without the flag.

`python3 tests/mbox-private.py` dry-runs the real launcher with `--private`
against a stub msb: the active directory mounts as the guest home at the
standardized path, the account is the generic `user` in passwd/group and the
environment, no host username, home path or canonical project path appears in
any guest-visible argument, the sandbox name hashes the guest-visible path,
`--project` selects the directory private mode presents, `-P` paths inside the
project keep home-relative guest destinations, `-d`/`-e` are refused, and a
default-mode control proves the harness detects the difference.

## Nested desktop lifetime regressions

- `python3 tests/mbox-desktop-session-policy.py` runs the real supervisor and
  disposable processes against private fake Sway IPC. Covers exit codes,
  signals, stdin, same-group background children, disabled vs destroyed output,
  pre-launch close, malformed/disconnected/stalled IPC, and an app ignoring TERM.
  Included in the flake policy gate.
- `python3 tests/mbox-desktop-session.py SWAY FOOT` runs two private real
  compositors. Covers windowless startup, last/secondary guest-window close,
  explicit outer-window close, output disable/enable, compositor failure, exit
  status, and an unrelated host-side fixture window surviving every case.
- `python3 tests/mbox-desktop-session-wrapper.py SWAY SATELLITE XIM IM_CACHE FONTCONFIG`
  renders the actual guest shell template with installed bridge binaries and
  runs it under bwrap with private `/tmp` and network namespace. Checks normal
  command exit, outer-window close, and wrapper cancellation; verifies app,
  supervisor, Sway, satellite and XIM descendants no longer run. On a harness
  supplying ambient capabilities, run under `capsh --caps= -- -c '…'` so bwrap
  can create its normal unprivileged namespace. The guest X display is picked
  per session from the wrapper pid with stale-lock cleanup and live-lock skip,
  not the old fixed `:20` a SIGKILLed box could strand a stale socket on.

All fixtures use disposable HOME/runtime and synthetic commands, not live apps,
input or profiles. These are component/integration tests, not proof of packaged
VM teardown or management unregistration. Detached process groups are ultimately
owned by the VM lifecycle, not by the supervisor's app process-group cleanup.

## Host clipboard and focus regressions

- `python3 tests/mbox-clipboard.py` and `python3 tests/mbox-clipboard-janitor.py`
  are the broker's policy tests without a clipboard, compositor or VM. The
  janitor test covers the bounded background helpers: the singleton janitor
  (expired buffers, dead/reused/corrupt session registrations, abandoned temps,
  duty-cycle exit), the watcher's invisible serial-0 keepalive and its
  broken-pipe termination, and PR_SET_PDEATHSIG parent-death handling. Both are
  included in the flake policy gate.
- `python3 tests/mbox-sway-focus.py` compiles the actual patch additions against
  a small seat/device fixture: removal restores a surviving keyboard (including
  grouped keyboards), healthy focus never cycles, and popups/layers/grabs/input
  denial stay untouched. This is a policy test, not a full Sway build.
- `python3 tests/mbox-host-clipboard.py SWAY WTYPE KEY WL_CLIPBOARD_BIN LIBGTK3`
  runs the production broker against real GTK in a private headless compositor.
  `KEY` is the compiled `programs/mbox/clipboard-key.c` helper. It checks Copy,
  actual Paste insertion, MIME alias negotiation and the old reversed-wtype
  chord as a negative control. It never touches live desktop sockets or profiles.
- `python3 tests/mbox-key-terminal.py ./result/bin/mbox` runs a private headless
  Sway with a GTK fixture that claims each `app_id`, then checks the chord the
  key helper resolves through `zwlr_foreign_toplevel_manager_v1`: a terminal
  (`foot`, `alacritty`, `xterm`) must get XF86Copy/XF86Paste and never Ctrl+C,
  which is SIGINT there, while editors and browsers keep Ctrl+C/Ctrl+V, `cut`
  keeps Ctrl+X, and `copy-foot` still forces the semantic chord.
- `tests/vkbd-sleep.c` is a manual seat tool, not an automated test: compile it
  (wayland-client + libxkbcommon, headers via wayland-scanner against
  `programs/mbox/protocol/virtual-keyboard-unstable-v1.xml`) and run it against
  a seat to keep one virtual keyboard attached forever. Headless compositors
  cannot deliver keys (seat caps 0), and a nested-Sway client that maps before
  any keyboard exists logs `ime::enter() before keyboard_enter` and confuses
  foot; holding a keyboard open avoids both, which is what the 2026-11-24
  delivery probes in the nixos-example evidence used. The keymap fd must be
  memfd/real-file backed — wlroots mmaps it and a pipe fails with a
  `no memory` protocol error.


## Focus caret and playback-device switching

`mbox-audio.py --runtime PULSEAUDIO PACTL` uses private servers/null devices.
Use the bridge's patched Pulse executable: stock Pulse intentionally fails the
playback-move assertion. It verifies moves to headphones and back, and rejects
moving granted microphone capture to a monitor. It does not exercise Bluetooth
hardware or the host's automatic routing policy.

`mbox-firefox-caret.py SWAY FIREFOX WTYPE TEST_IM IM_CACHE` uses disposable
profiles and headless Sway, never live input. Build its private IM acknowledgement
fixture with the input-method-v2 XML from Sway/wlroots' protocol source:

```sh
wayland-scanner client-header "$IM_V2_XML" im-protocol.h
wayland-scanner private-code "$IM_V2_XML" im-protocol.c
cc -I. tests/mbox-test-im.c im-protocol.c $(pkg-config --cflags --libs wayland-client) -o test-im
```

Pass `test-im` as TEST_IM and the packaged guest `immodules.cache` as IM_CACHE.
Pass `-` instead of the cache for the stock-GTK negative control. On Firefox
156.0.1 / GTK 3.24.52 that control fails because only the previous field's
rectangle is published. The patched module publishes the corrected rectangle
in the same focus epoch. This checks protocol geometry, not a visible popup.


From the repository root:

```sh
nix flake check             # evaluate flake outputs and available checks
nix build .#checks.x86_64-linux.policy --no-link  # explicit policy build gate
nix build .#test-fixture    # minimal private-runtime test package
python3 tests/mbox-exit-status.py ./result/bin/mbox
python3 tests/mbox-multifile-runtime.py ./result/bin/mbox
python3 tests/mbox-clipboard-runtime.py ./result/bin/mbox
MBOX_TEST_COMBINED_KEYS=1 python3 tests/mbox-clipboard-runtime.py ./result/bin/mbox
python3 tests/mbox-home-metadata.py  # host temporary FS needs user xattrs
```

Runtime tests require KVM access. Their compositors, HOME, runtime sockets,
clipboard and project data are private fixtures, not your live desktop. Test
tools resolve from this flake's pinned legacyPackages.x86_64-linux.

The restored full desktop suite includes `wayland-registry-probe.py` and additionally takes Sway, PulseAudio and Weston's
presentation-shm sample binaries, plus MBOX_TEST_UNFILTERED_WAYPIPE and
MBOX_TEST_WTYPE. Read its usage first; the wrapper must be `test-fixture`, not
production `mbox` or a raw `msb` binary. It validates its immutable fixture hook
before booting. Noctalia tests are intentionally not part of this project.

## Check tiers and source snapshots

The `checks.x86_64-linux.policy` derivation runs thirteen fast policy/helper scripts: source-package pins,
resolver mocks, network assembly, camera host harness, options, audio policy, desktop IM defaults, XIM wiring, file mounts,
home-project mounts, private-mode home assembly, clipboard policy and preview. Network assembly is distinct
from its explicit Nix evaluation below. Use the explicit `nix build` gate above:
flake-check summaries and cached/build-vs-run counts are not a test count.
It deliberately
does not boot VMs or claim that all shipped integration tests run in CI.
Source is an explicit fileset of tests/programs/modules/packages/patches, copied
to an immutable store snapshot; a dirty checkout's tracked edits can change that
snapshot but cannot mutate it during a build. Untracked files must be staged
before flake builds. No checkout is a substitute for committing/reviewing a
release. The snapshot excludes documentation and local evidence.

Additional restored tests:

- `mbox-network.py`: full Nix evaluation plus shell assembly.
- `mbox-source-package.py`: immutable backport/package guardrails, including the
  inactive-console event fix and its Cargo test wiring. The package's check phase
  runs `virtio::console::` as well as the focused vsock regressions. Also pins the
  GPU (virgl/venus) feature chain: the engine patch's `MSB_GPU_VIRGL_FLAGS` hook,
  the cargoPatches lock wiring, the mesa-venus/virglrenderer build inputs and the
  `embed-binaries,net,ssh,gpu` feature set. See
  [console startup regression](../docs/mbox-console-startup.md) for the reproduced
  panic, test scope, and deployment requirements.
- `mbox-vsock-runtime.py FIXTURE`: bulk integrity up to 16 MiB.
- `mbox-xwayland-presentation.py FIXTURE SWAY GRIM`: private host pixel checks.
- `mbox-fontconfig.py FIXTURE`: bwrap custom-image fallback contract.
- `mbox-statfs-runtime.py FIXTURE`: diagnostic accounting/timings, not a fix.
- `MBOX_CAMERA_BRIDGE=1 MBOX_CAMERA_PRODUCTION=1 python3 tests/mbox-camera-synthetic.py FIXTURE`:
  host synthetic frames through production guest source/portal/Firefox; no physical capture.
- Firefox visual/headless/startup and Pi fixtures retained with their explicit
  arguments/environment prerequisites; never use production credentials.

The review follow-up reran the full desktop suite, bulk integrity, font fallback,
production synthetic camera bridge and expanded pure checks. The synthetic camera
still emitted expected no-host-bus/RTKit warnings. Non-NixOS runtime and broad
lifecycle behavior remain unverified.

## Font/input/audio follow-up (local, not published)

- `python3 tests/mbox-audio.py --runtime PULSEAUDIO PACTL` runs real isolated
  host Pulse servers with synthetic source/sink devices. It checks all three
  playback/capture combinations and denies guest module loading and server exit.
  It does not read the live host microphone or play on host speakers.
- `mbox-nested-input.c` exercises real wlroots/xkb objects for Russian, Chinese,
  emoji, modifier/keymap restoration and malformed UTF-8. The guest wlroots
  derivation runs it in `postCheck`. A manual compile/run against installed
  wlroots 0.20.2 passed; the modified Nix derivation has not been built yet.
- Pure policy/helper scripts and shell syntax checks passed locally.
- Updated font fallback and desktop tests require a rebuilt fixture. No full
  VM, live IME/candidate, Xwayland, font-rendering or NixOS build result is claimed
  for this follow-up. Nested IME currently forwards commits only, not inline
  preedit or surrounding-text edits.

## Startup regression after the font/input/audio release

The reported Signal crash reproduced in a private GTK/Xwayland fixture with
`GTK_IM_MODULE=wayland`. The guest now clears backend-specific IM overrides:
GTK selects its own frontend, and nested X11 receives the existing commit relay.
`python3 tests/mbox-desktop-im.py SWAY XWAYLAND_SATELLITE LIBGTK3` passed for
both display backends with fatal GTK criticals enabled; its negative control
reproduces the old X11 assertion. No Signal profile is opened by this test.

The audio runtime test now requires `dbus-run-session` on PATH. It creates a
private fixture bus already occupied by the upstream Pulse daemon, checks the
bridge's separate bus and selected defaults, and rejects an unreachable upstream.
A mocked delayed-device test verifies that socket availability alone cannot
signal readiness. Both the pure and real Pulse tests passed locally. The bridge
uses a self-contained bus configuration, not the host `/etc/dbus-1` tree.

These are component regression tests, not a rebuilt VM or full Signal call test.

## Guest-local XIM follow-up

`python3 tests/mbox-xim.py SWAY SATELLITE XIM LIBX11 [ELECTRON]` creates a
headless private compositor, Xwayland and XIM server. An Xlib client verifies
Russian, Chinese, emoji and ASCII commits. The optional disposable Electron
app verifies Chinese/Russian text in an actual X11 textarea, including the
first commit with no preceding keypress. No Signal profile is opened.
Both passed locally using Electron 43.6.0 and xwayland-satellite 0.8.2.
The probe explicitly sets focus on its own private X window, since a headless
compositor has no physical keyboard; no live desktop input is injected.

The real GTK setup test also checks the legacy `GTK_IM_MODULE=xim` fallback on
both display backends with fatal criticals. Its optional fourth `IM_CACHE`
argument tests the new backend-aware `mbox` selector on X11 and Wayland. The wlroots unit checks H/N socket framing and
dead-bridge fail-closed behavior as well as native Unicode keys. Source policy
checks guard startup, cleanup, environment and packaged dependency wiring.

Not yet validated: rebuilt wlroots/Sway guest, host IME through the full VM to
XIM, live Signal X11, non-XIM applications, reconversion/preedit. Focus matching
is conservative; an XIM IC using an unrelated hidden window will not get text.
These limits must not be described as universal X11 compatibility.

## Candidate caret forwarding

- `cc -D_GNU_SOURCE tests/mbox-caret.c -lm -o /tmp/mbox-caret-test && /tmp/mbox-caret-test`
  tests surface/output offsets, fractional scale, XIM pixel conversion,
  stale/out-of-range geometry rejection and atomic record reads/writes.
- `mbox-xim.py` also checks a real Xlib IC's spot-location publication and
  invalidation after that client exits (with the optional Electron phase).
- Patched Sway `text_input.c` syntax-compiles against Sway 1.12/wlroots 0.20.2
  headers. The updated wlroots helper compiles and passes the existing Unicode
  tests. The GTK selector compiled and initialized on both private backends.
- `mbox-caret-protocol.c` runs a real wlroots text-input-v3 server and client
  over a private socketpair. It tests inactive/enable/disable acknowledgements,
  exact serials, a first rectangle arriving after enable, movement, and clearing
  stale geometry on re-enable. It uses the production state/ack helpers and runs
  in the nested wlroots derivation's `postCheck`.
- A disposable Electron 43.6.0 Wayland textarea reproduced the missing-`done`
  stall: no real caret without acknowledgements; `(153,216,0,15)` with them.
  This was a private headless Sway protocol probe, not the Signal profile.
- These are component results, **not** an observed host candidate popup or a
  rebuilt VM. Native client caret publication, final popup placement, window
  move/resize and HiDPI must still be exercised through the rebuilt guest.

## Extraction validation

- Standalone default, desktop preset and test-fixture builds.
- Pure parser, mount assembly, home-project and clipboard policy tests.
- Private VM direct-msb vs headless/visual/nested-clipboard exit codes
  0, 42, 127, 143, plus built-wrapper missing-argument guards.
- Private VM multiple file grants, guest write-through and adjacent-file denial.
- Private Sway/VM combined GTK copy/paste regression passed. The pre-existing
  teardown message `exec session ended without exit event` remains; this is not
  a claim of universal graceful lifecycle behavior.
- Optional NixOS adapter evaluated independently with a minimal configuration.

Logs are retained in `evidence/extraction/`. No live desktop was activated.

The initial pure check attempted xattr tests in the Nix build sandbox, which
returned EOPNOTSUPP. That environment-specific test remains a separate explicit
host test; it is not silently skipped or counted as passing in the pure check.

Non-NixOS runtime deployment, physical cameras, sustained audio/video,
Chromium/Electron and broad lifecycle coverage remain unverified in this
extraction. Historical evidence is documented in ../PROVENANCE.md, not treated
as a rerun of every test after packaging changes.

## Published ports and a guest loopback service

`tests/mbox-publish-forward.py` runs `programs/mbox/publish-forward.py` directly, so it
needs a real socket table and a real non-loopback address to bind, but no VM. It
checks that a listener on the guest's loopback (127.0.0.1 and ::1) is forwarded
through the guest's own address on a published port, that a listener on 0.0.0.0 is
left alone even when it starts after the forwarder has already polled, and that
stopping the loopback listener releases the port again. Run it on a host:

```sh
python3 tests/mbox-publish-forward.py
```

The Nix build sandbox has no non-loopback address, so this test is not part of the
`policy` check. The end-to-end path, a real VM with a server bound to the guest's
127.0.0.1, is recorded in `evidence/mbox-published-port-bind-address.log`.

## Bounded background work (2026-11-27)

The session's long-lived and per-operation helpers were made airtight: bounded
memory, no accumulation, no dangling processes.

- `programs/mbox/clipboard.py` no longer spawns one sleeping Python interpreter
  per copy (the old 300 s expirer). A single flock-guarded janitor sweeps the
  expired transfer buffer, dead/reused/corrupt `session-*.json` registrations
  (60 s mid-write grace) and abandoned activity temp files, exits when nothing
  remains, and is capped at 30 minutes. Every transfer path respawns it if it
  is gone.
- The `watch` stream helper (bar flash events) is bounded by its reader: a
  30 s serial-0 keepalive (ignored by the panel) breaks on a dead pipe, and
  `PR_SET_PDEATHSIG` kills it when the bar dies. Reloads and crashes can no
  longer accumulate 0.15 s pollers.
- `programs/mbox/manage.py`'s borders watcher prunes provably dead registry
  records (dead pid or pid/start mismatch) instead of skipping them forever;
  unreadable records are left to their writer.
- `programs/mbox/mbox.sh.in` sweeps this user's `/tmp/mbox-*` directories idle
  for more than a week at launch, so SIGKILLed boxes no longer leak runtime
  directories into `/tmp` until reboot.
- `programs/mbox/clipboard-desktop.sh.in` derives the guest X display from the
  wrapper pid (stale-lock cleanup, live-lock skip) instead of a fixed `:20`,
  which a SIGKILLed box could strand a stale socket on.
- `tests/mbox-clipboard-janitor.py` covers janitor expiry/pruning/duty-cycle,
  the singleton lock, the watcher keepalive and broken-pipe termination, and
  parent-death handling. Included in the flake policy gate.

Host-side long-lived user units (fcitx5, noctalia, mbox-window-borders) get
memory ceilings and restart policy in the nixos-example configuration; fcitx5
moves from an unsupervised XDG-autostart transient scope to a bounded systemd
unit with the autostart entry masked.

## Camera and microphone passthrough tests (2026-11-27)

- `python3 tests/mbox-mic-browser.py FIREFOX` drives a headless Firefox page
  that requests `getUserMedia({audio: ...})` with the processing constraints
  disabled, records a 7 s MediaRecorder clip (Firefox's capture graph has a
  cold-start delay; shorter windows record silence), probes the track with a
  ScriptProcessor analyser and lists `enumerateDevices()` audio inputs. Asserts
  the guest sees exactly one non-monitor input (host-side selection; the private
  server's own sink monitor is guest-local) and hears the host's default source.
  The plain-pulse relay proof (`parecPeak`) captures to a file: reading a pipe
  only after terminate loses the data.
- `python3 tests/mbox-mic-synthetic.py FIXTURE` combines the synthetic host
  Pulse server (null sink + virtual source + native protocol) with the
  production audio bridge and a real guest. It runs with `--audio --microphone`
  because Firefox's content-process audio graph is clocked by the output
  stream: with a mic-only server (no sink) the graph stays suspended and every
  browser-side measurement reads silence. Status: green — guest enumerates one
  host input, plain-pulse relay capture and Firefox's MediaRecorder both carry
  the tone, and the guest speaker loop reaches the host sink.
- `MBOX_CAMERA_NO_PREFS=1 MBOX_CAMERA_BRIDGE=1 MBOX_CAMERA_PRODUCTION=1
  python3 tests/mbox-camera-synthetic.py FIXTURE` proves the shipped
  `/etc/firefox/policies/policies.json` camera preference (the test no longer
  writes the pref into `user.js`). The camera host bridge is demand-driven:
  one reverse-bytes control channel (`0x01` capture, `0x00` release) on the
  same vsock, sessions per consumer, watchdog with 20 s first-frame and 5 s
  running grace, 5 consecutive zero-frame sessions stop the bridge, and any
  other reverse byte is a protocol violation with a non-zero exit.
