# Box camera on Firefox 160: five root causes, one chain

Host v-amd, microsandbox boxes, Firefox 160.0. The box guest has no `/dev/video*`;
Firefox reaches the camera only through the guest PipeWire portal
(`programs/mbox/camera-guest.py`). Microphone worked throughout; camera did not.
Five independent faults stacked, each masked by the next. All fixed by 2026-12-11
23:5x; verified: `autocam-v6.html` reports `fake-video: OK` and `real-video: OK`
inside the box, and meet.jit.si captures.

## 1. Options marshalling dialect (`c7ac742`)

GLib clients (Firefox, gdbus) marshal a single-dict options argument and call
`Introspect` at proxy creation. The portal answered only bare `a{sv}` and had no
`Introspect`, so `AccessCamera` came back `UnknownMethod` and Firefox silently fell
back to its V4L2 path, which finds nothing in a microVM. Fixed by accepting both
`'a{sv}'` and `'(a{sv})'` and answering `Introspect` with spec XML.

## 2. Un-awaited Response send (`ed3c9dc`)

`bus.send()` is a coroutine; scheduling it without awaiting discarded the
`Request::Response` signal. Firefox hung instead of failing. Fixed with
`loop.create_task(respond())` + `await`.

## 3. Response wire dialect (`b46e833` then `cf78ced`) — the subtle one

libwebrtc (`camera_portal.cc`) parses the Response with
`g_variant_get(parameters, "(u@a{sv})", ...)` and ignores the return value, so any
mismatch leaves `portal_response` as stack garbage and the access is denied.

- A flat `ua{sv}` body was assumed wrong from source reading (struct-wrapped in
  `b46e833`, smoke-tested OK — but the smoke receiver was dbus-next, which parses
  symmetrically and cannot see a wrap).
- Measured against live Firefox: with the struct-wrapped body the client logs
  `GLib-CRITICAL ... the GVariant format string '(u@a{sv})' has a type of
  '(ua{sv})' but the given value has a type of '((ua{sv}))'` — Firefox's GLib side
  wraps the signal body one level before parsing. The flat `ua{sv}` body
  (`cf78ced`) is what arrives as the `(ua{sv})` the parse demands.
- Wire truth was captured with a private dbus-daemon plus `dbus-monitor` (a third
  party, not dbus-next): our message body renders as `struct { uint32 0; array [] }`.
  dbus-next-to-dbus-next tests cannot validate a wrap; only an asymmetric reader can.

## 4. Introspection (`c7ac742`)

See 1: proxy-based clients introspect first; now answered.

## 5. The pref never reached the startup-cached read (`51a59f1`)

`media.webrtc.camera.allow-pipewire=true` shipped as an enterprise policy at
`/etc/firefox/policies/policies.json`. Measured: Firefox 160 reads the pref before
policies land, enumerates via V4L2, finds zero cameras and rejects getUserMedia
before the portal is consulted — `NotFoundError` with RFP off, `NotAllowedError`
with RFP on (the two error faces of the same zero-device branch in `mm.cpp`).
A `user.js` with the same pref, read at profile open, is early enough. The desktop
wrapper now seeds that pref into every Firefox profile lacking it (explicit user
settings in `prefs.js` are respected); the policy file stays for readers that apply
policies early.

## Supporting traps worth remembering

- `flake.lock` pins the monkeybox `path:` input: every monkeybox commit needs
  `nix flake lock --update-input monkeybox` + commit, or builds ship stale code.
- Nix generation switches race user test runs: compare
  `/nix/var/nix/profiles/` link times against the user's timestamps before
  concluding a fix failed.
- `MOZ_LOG`/`MOZ_LOG_FILE` do not work for ad-hoc Firefox; portal stderr traces
  (which reach the user's `m firefox` terminal) are the only in-box ground truth.
- dbus-next `MessageBus.call()` in this build takes a `Message`, not kwargs; and
  messages without `destination` are answered by the daemon, not the named service.

## Manual verification procedure

1. `nixos-rebuild` check/apply in nixos-example; restart the box (`m firefox`).
2. Open `file:///home/v/Downloads/autocam-v6.html` in the box: expect
   `fake-video: OK` and `real-video: OK` (label `Internal Camera`).
3. Terminal must show `mbox: portal GetAll ... iface='org.freedesktop.portal.Camera'`,
   `AccessCamera`, `Response ->` and NO `GLib-CRITICAL` lines.
4. meet.jit.si: join and enable camera; expect live video.
