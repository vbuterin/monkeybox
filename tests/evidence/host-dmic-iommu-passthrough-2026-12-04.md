# Host DMIC: ACP profile gap, IOMMU passthrough, and the latched-PDM failure

Host: v-amd (HP ZBook Ultra G1a), NixOS 26.11, kernel 7.3.4.
Internal microphone: AMD ACP PDM array, PCI 1022:15e2, ALSA card `acppdmmach` (hw:2,0).

## 1. Why the DMIC was invisible (fixed, commit 15c93e4 in nixos-example)

WirePlumber's device database has no ACP profile for this array, so the card was
never exposed and every recorder landed on the ALC245 codec inputs, which carry no
voice (flat -40 dBFS, measured). `modules/nixos/audio.nix` forces the generic ALSA
factory for `alsa_card.pci-0000_c3_00.5` (`api.alsa.use-acp = false`) and raises
`priority.session = 2000` so the resulting source is the default. A duplicate of the
same rule lives at `~/.config/wireplumber/wireplumber.conf.d/99-dmic.conf` (user
level); the system-level rule in `audio.nix` is the canonical one.

`iommu.passthrough=1` on the kernel cmdline was accepted as the cost of making the
PDM controller usable at all (owner sign-off, 2026-12-04). Do not revert.

Verified live 2026-12-10: default-source capture swings -6 -> -28 dBFS with speech;
the codec inputs stay flat.

## 2. The latched-PDM failure (2026-12-11, fixed by reboot)

Symptom: microphone silent on the host AND inside every mbox box, after working for
a day. Not a configuration regression: same binaries, same kernel (single boot
session spans the onset), same WirePlumber config.

Measured at the node: the DMIC capture node delivered a 2-lane stream in which
lane 0 carried a constant ~-24 dBFS pattern (peak pinned at 2832/2835 in s16,
~134e6 in s32, unchanged over minutes) while lane 1 carried real, voice-modulated
audio (RMS jumped 4.5e6 -> 5e7 during spoken windows). Mono consumers recorded the
downmix and heard the pattern, i.e. "dead mic". Stream throughput was also starved
(~2.7k frames/s against a 48k request).

Things that did NOT fix it: restarting pipewire/wireplumber/pipewire-pulse; killing
every stale audio client (about 60 orphaned `pulseaudio`/`audio-host.py` processes
from earlier debug sessions survived a pipewire restart by design and kept
reconnecting); removing the box audio tunnel.

Conclusion: the `acp_pdm_mach` PDM controller was latched into a bad training state.
A reboot resets it; after the reboot the default-source capture shows a living noise
floor and speech, on the host and in boxes alike. If this symptom ever returns
(constant pattern lane + starved throughput), the reset is a reboot or a
`snd_acp_mach` module reload; no config change helps.

## 3. Cleanup that accompanied the diagnosis (2026-12-11)

Killed by PID: three 29-hour-old `audio-host.py` supervisors and their
`dbus-run-session`/`pulseaudio` chains from debug sockets `/tmp/dbg20-*`,
`/tmp/dbg21-*`, plus ~55 orphaned `pulseaudio -n -F /tmp/{mbox,rt-debug,test-...}`
stubs. One killed supervisor (`n2pEel5A`) served an already-stopped box; no live
box lost its tunnel. Note the hazard: `pkill -f`/`pgrep -f` patterns that appear in
the killing shell's own cmdline kill the shell; always kill by saved PID.
