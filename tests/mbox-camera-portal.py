#!/usr/bin/env python3
"""Unit tests for the guest camera portal wire behaviour.

The portal is the only camera surface inside the box, and its dialect has to
satisfy two client stacks at once: simple clients that build D-Bus messages
themselves (bare "a{sv}" options) and GLib/GDBus clients -- Firefox's
libwebrtc and gdbus among them -- which marshalling options dictionaries as
"(a{sv})" and introspect every proxy they create.  A handler that only
accepts one dialect answers the other with UnknownMethod, which Firefox turns
into a silent V4L2 fallback and, in a microVM with no /dev/video*, into a
camera that looks permanently broken.

Pure logic: no bus, no camera, no sandbox.  Needs dbus_next.
Usage: python3 tests/mbox-camera-portal.py
"""
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path

from dbus_next import Message, MessageType, Variant

REPO = Path(__file__).resolve().parents[1]


def load_camera_guest():
    """Import programs/mbox/camera-guest.py without running main()."""
    # The module parses sys.argv at import time (production passes five
    # service paths); give it a syntactically valid dummy argv.
    saved = sys.argv
    sys.argv = ['camera-guest.py', 'PW', 'WP', 'DBUS', 'SOURCE', 'CONFIG']
    try:
        spec = importlib.util.spec_from_file_location(
            'camera_guest', REPO / 'programs/mbox/camera-guest.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.argv = saved


def method_call(member, signature, body, *,
                path='/org/freedesktop/portal/desktop',
                interface='org.freedesktop.portal.Camera'):
    return Message(path=path, interface=interface, member=member,
                   message_type=MessageType.METHOD_CALL, serial=1,
                   signature=signature, body=body, sender=':1.42')


class FakeBus:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        # dbus_next.aio.MessageBus.send is a coroutine; the handler must await
        # it or the signal never leaves.
        self.sent.append(msg)


class PortalWireTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_camera_guest()
        self.bus = FakeBus()
        self.loop = asyncio.new_event_loop()
        self.portal = self.mod.Portal(self.bus, self.loop, Path('/nonexistent'))

    def drain(self):
        # Let the scheduled Response-signal task run to completion.
        self.loop.run_until_complete(asyncio.sleep(0.01))

    def tearDown(self):
        # Run (and retire) any Response task the handler still holds so the
        # interpreter does not report destroyed-but-pending tasks.
        self.drain()
        self.loop.close()

    # -- AccessCamera dialects ------------------------------------------------
    def test_access_camera_bare_signature(self):
        opts = {'handle_token': Variant('s', 'tok_bare')}
        reply = self.portal.handle(method_call('AccessCamera', 'a{sv}', [opts]))
        self.assertEqual(reply.signature, 'o')
        self.assertTrue(reply.body[0].endswith('/1_42/tok_bare'))
        self.assertIn(':1.42', self.portal.granted)

    def test_access_camera_glib_tuple_signature(self):
        # g_dbus_proxy_call marshals the parameter tuple verbatim: body is a
        # struct wrapping the options dict, not a bare dict.
        opts = {'handle_token': Variant('s', 'tok_glib')}
        reply = self.portal.handle(method_call('AccessCamera', '(a{sv})', [[opts]]))
        self.assertEqual(reply.signature, 'o')
        self.assertTrue(reply.body[0].endswith('/1_42/tok_glib'))
        self.assertIn(':1.42', self.portal.granted)

    def test_access_camera_emits_response_on_expected_path(self):
        opts = {'handle_token': Variant('s', 'tok_sig')}
        reply = self.portal.handle(method_call('AccessCamera', '(a{sv})', [[opts]]))
        self.drain()
        self.assertEqual(len(self.bus.sent), 1)
        sig = self.bus.sent[0]
        self.assertEqual(sig.path, reply.body[0])
        self.assertEqual(sig.interface, 'org.freedesktop.portal.Request')
        self.assertEqual(sig.member, 'Response')
        # Flat dialect, measured against Firefox: its GLib side wraps the
        # signal body one level before parsing, so the flat body is what
        # arrives as the (ua{sv}) libwebrtc's g_variant_get("(u@a{sv})")
        # demands; a struct-wrapped body arrives doubled and is rejected.
        self.assertEqual(sig.signature, 'ua{sv}')
        self.assertEqual(sig.body, [0, {}])
        self.assertEqual(sig.destination, ':1.42')

    def test_access_camera_default_token_when_options_empty(self):
        reply = self.portal.handle(method_call('AccessCamera', '(a{sv})', [[{}]]))
        self.assertTrue(reply.body[0].endswith('/1_42/camera'))

    def test_access_camera_rejects_bad_token(self):
        reply = self.portal.handle(
            method_call('AccessCamera', 'a{sv}', [{'handle_token': Variant('s', '../etc')}]))
        self.assertEqual(reply.error_name,
                         'org.freedesktop.portal.Error.InvalidArgument')

    # -- Introspection --------------------------------------------------------
    def test_introspect_answers_with_spec_xml(self):
        reply = self.portal.handle(method_call(
            'Introspect', '', [],
            interface='org.freedesktop.DBus.Introspectable'))
        self.assertEqual(reply.signature, 's')
        xml = reply.body[0]
        for needle in ('org.freedesktop.portal.Camera',
                       'name="AccessCamera"', 'name="OpenPipeWireRemote"',
                       'name="IsCameraPresent"', 'name="Response"'):
            self.assertIn(needle, xml)

    # -- Properties, revocation, unknown methods ------------------------------
    def test_properties_getall_reports_camera_present(self):
        reply = self.portal.handle(method_call(
            'GetAll', 's', ['org.freedesktop.portal.Camera'],
            interface='org.freedesktop.DBus.Properties'))
        self.assertEqual(reply.signature, 'a{sv}')
        props = reply.body[0]
        self.assertEqual(props['IsCameraPresent'].value, True)

    def test_unavailable_camera_answers_not_available(self):
        self.portal.camera_available = False
        reply = self.portal.handle(method_call('AccessCamera', 'a{sv}', [{}]))
        self.assertEqual(reply.error_name,
                         'org.freedesktop.portal.Error.NotAvailable')

    def test_unknown_method_stays_unknown(self):
        reply = self.portal.handle(method_call('Nonsense', '', []))
        self.assertEqual(reply.error_name, 'org.freedesktop.DBus.Error.UnknownMethod')

    def test_open_pipe_wire_requires_prior_access_camera(self):
        reply = self.portal.handle(method_call('OpenPipeWireRemote', '(a{sv})', [[{}]]))
        self.assertEqual(reply.error_name, 'org.freedesktop.DBus.Error.UnknownMethod')


if __name__ == '__main__':
    unittest.main(verbosity=2)
