"""Camera-only guest PipeWire + private session bus. No host bus/socket grants."""
import asyncio
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

PW, WP, DBUS, SOURCE, CONFIG, *command = sys.argv[1:]
children = []

# Spec XML for the emulated desktop object.  GDBus -- the stack Firefox's
# libwebrtc uses -- introspects every proxy it creates, and clients that trust
# introspection data cannot call methods on an object that answers UnknownMethod.
# The XML mirrors the xdg-desktop-portal Camera interface so proxy-based clients
# see the same interface data they get from a real portal.
_INTROSPECT_XML = '''<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
  "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml" type="s" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.portal.Camera">
    <property name="version" type="u" access="read"/>
    <property name="IsCameraPresent" type="b" access="read"/>
    <method name="AccessCamera">
      <arg name="options" type="a{sv}" direction="in"/>
      <arg name="request_path" type="o" direction="out"/>
    </method>
    <method name="OpenPipeWireRemote">
      <arg name="options" type="a{sv}" direction="in"/>
      <arg name="fd" type="h" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.portal.Request">
    <method name="Close"/>
    <signal name="Response">
      <arg name="id" type="u"/>
      <arg name="results" type="a{sv}"/>
    </signal>
  </interface>
</node>
'''

# Single-dictionary "options" arguments reach us with different wire signatures
# depending on the client: a bare "a{sv}" (simple clients building the message
# themselves) or GLib's "(a{sv})" marshalling of the parameter tuple
# (g_dbus_proxy_call, i.e. Firefox/libwebrtc and gdbus).  Accept both; only the
# wrapper differs, the dict inside is identical.
OPTIONS_SIGNATURES = ('a{sv}', '(a{sv})')

def _options(msg):
    """The a{sv} options dict of a method call, however the client wrapped it."""
    body = msg.body
    while isinstance(body, list) and body and isinstance(body[0], list):
        body = body[0]
    if isinstance(body, list) and body and isinstance(body[0], dict):
        return body[0]
    if isinstance(body, dict):
        return body
    return {}

class Portal:
    """Stateful request handler for the camera portal.

    Kept out of main() so the wire behaviour (signatures, introspection, token
    paths, revocation) can be unit-tested without a bus or a camera.
    """

    def __init__(self, bus, loop, runtime):
        self.bus = bus
        self.loop = loop
        self.runtime = runtime
        self.granted = set()
        self.camera_available = True

    def handle(self, msg):
        if msg.message_type != MessageType.METHOD_CALL: return
        # One stderr line per request: the box's stderr reaches the user's
        # terminal, so this is the portal's only observable trace.  For
        # property calls the queried interface lives in body[0], which is
        # what separates "queried Camera" from "queried something else".
        arg0 = ''
        if msg.interface == 'org.freedesktop.DBus.Properties' and msg.body:
            arg0 = 'iface=' + repr(msg.body[0])[:60]
        print(f'mbox: portal {msg.member or msg.interface} sig={msg.signature!r} '
              f'sender={msg.sender} {arg0}', file=sys.stderr, flush=True)
        if msg.path == '/org/freedesktop/portal/desktop' and msg.interface == 'org.freedesktop.portal.Camera':
            if not self.camera_available:
                return Message.new_error(msg,'org.freedesktop.portal.Error.NotAvailable','Camera stream ended; relaunch to grant capture again')
            if msg.member == 'AccessCamera' and msg.signature in OPTIONS_SIGNATURES:
                options = _options(msg)
                token = options.get('handle_token',Variant('s','camera')).value
                if not isinstance(token,str) or not token or len(token)>128 or not all(c.isascii() and (c.isalnum() or c=='_') for c in token):
                    return Message.new_error(msg,'org.freedesktop.portal.Error.InvalidArgument','Invalid token')
                path='/org/freedesktop/portal/desktop/request/'+msg.sender[1:].replace('.','_')+'/'+token
                # Bound bookkeeping even if a guest creates many bus clients.
                if len(self.granted) >= 256 and msg.sender not in self.granted:
                    return Message.new_error(msg,'org.freedesktop.portal.Error.Failed','Too many clients')
                self.granted.add(msg.sender)
                async def respond():
                    # bus.send is a coroutine: scheduling it without awaiting
                    # would silently drop the Response signal and leave the
                    # client (Firefox waits forever) hanging.
                    # Flat 'ua{sv}', measured: Firefox's GLib side wraps the
                    # signal body one level before parsing, so a struct-wrapped
                    # '(ua{sv})' body arrives as '((ua{sv}))' and libwebrtc's
                    # g_variant_get("(u@a{sv})") rejects it (GLib-CRITICAL in
                    # the client, camera silently denied).  The flat body is
                    # what survives that wrap and parses.
                    await self.bus.send(Message(path=path,interface='org.freedesktop.portal.Request',member='Response',
                        message_type=MessageType.SIGNAL,signature='ua{sv}',body=[0,{}],destination=msg.sender))
                self.loop.create_task(respond())
                print(f'mbox: portal Response -> {path}', file=sys.stderr, flush=True)
                return Message.new_method_return(msg,'o',[path])
            if msg.member == 'OpenPipeWireRemote' and msg.signature in OPTIONS_SIGNATURES and msg.sender in self.granted:
                # Send only a guest-local remote FD. Await send completion before
                # closing our copy; repeated calls cannot leak descriptors.
                async def send_remote():
                    if not self.camera_available:
                        await self.bus.send(Message.new_error(msg,'org.freedesktop.portal.Error.NotAvailable','Camera stream ended'))
                        return
                    with socket.socket(socket.AF_UNIX) as remote:
                        remote.connect(str(self.runtime/'pipewire-0'))
                        # The fd travels in the method return's unix fd list;
                        # libwebrtc reads it from there, not from a Response
                        # signal (which it unsubscribed before this call).
                        await self.bus.send(Message.new_method_return(msg,'h',[0],unix_fds=[remote.fileno()]))
                        print('mbox: portal pipewire remote fd handed off', file=sys.stderr, flush=True)
                asyncio.create_task(send_remote())
                return True
        if (msg.interface == 'org.freedesktop.DBus.Introspectable'
                and msg.member == 'Introspect'
                and msg.path == '/org/freedesktop/portal/desktop'):
            return Message.new_method_return(msg,'s',[_INTROSPECT_XML])
        if msg.interface == 'org.freedesktop.DBus.Properties' and msg.body and msg.body[0]=='org.freedesktop.portal.Camera':
            props={'version':Variant('u',1),'IsCameraPresent':Variant('b',self.camera_available)}
            if msg.member=='GetAll': return Message.new_method_return(msg,'a{sv}',[props])
            if msg.member=='Get' and len(msg.body)==2 and msg.body[1] in props:
                return Message.new_method_return(msg,'v',[props[msg.body[1]]])
        if msg.interface == 'org.freedesktop.portal.Request' and msg.member=='Close':
            return Message.new_method_return(msg)
        print(f'mbox: portal UNHANDLED {msg.member} iface={msg.interface} '
              f'sig={msg.signature!r} arg0={arg0}', file=sys.stderr, flush=True)
        return Message.new_error(msg,'org.freedesktop.DBus.Error.UnknownMethod','Camera-only guest portal')

async def main():
    with tempfile.TemporaryDirectory(prefix='mbox-camera-') as tmp:
        runtime = Path(tmp)
        env = dict(os.environ, PIPEWIRE_RUNTIME_DIR=tmp, PIPEWIRE_REMOTE='pipewire-0',
                   DBUS_SESSION_BUS_ADDRESS='unix:path='+tmp+'/bus')
        # Preserve the private visual runtime for applications, but use a separate
        # local runtime for camera daemons. Never inherit a host PipeWire remote.
        daemon_env = dict(env, XDG_RUNTIME_DIR=tmp)
        def spawn(args, **kwargs):
            p = subprocess.Popen(args, env=daemon_env, stdin=subprocess.DEVNULL, **kwargs)
            children.append(p); return p
        dbus = spawn([DBUS,'--config-file='+str(Path(DBUS).parents[1]/'share/dbus-1/session.conf'),
                     '--nofork','--address='+env['DBUS_SESSION_BUS_ADDRESS']])
        pipewire = spawn([PW,'-c',CONFIG])
        for _ in range(100):
            if any(p.poll() is not None for p in children): raise RuntimeError('camera daemon failed')
            if (runtime/'bus').is_socket() and (runtime/'pipewire-0').is_socket(): break
            await asyncio.sleep(.05)
        if not (runtime/'bus').is_socket() or not (runtime/'pipewire-0').is_socket():
            raise RuntimeError('camera startup timeout')
        # Policy/linking only: do not enumerate ALSA, Bluetooth or V4L2 devices.
        wireplumber = spawn([WP,'--profile','policy'])
        stream = socket.socket(socket.AF_VSOCK,socket.SOCK_STREAM)
        stream.settimeout(5); stream.connect((2,5004)); stream.settimeout(None)
        source = subprocess.Popen([SOURCE,'--stdin'],env=daemon_env,stdin=stream)
        children.append(source); stream.close()
        bus = await MessageBus(bus_address=env['DBUS_SESSION_BUS_ADDRESS'],negotiate_unix_fd=True).connect()
        await bus.request_name('org.freedesktop.portal.Desktop')
        loop = asyncio.get_running_loop()
        portal = Portal(bus, loop, runtime)
        services = [('session bus', dbus), ('PipeWire', pipewire),
                    ('WirePlumber', wireplumber), ('frame source', source)]
        bus.add_message_handler(portal.handle)
        # All apps in this opted-in VM can access the camera. This portal is
        # compatibility plumbing, NOT per-application security isolation.
        app = subprocess.Popen(command,env=env)
        children.append(app)
        try:
            while app.poll() is None:
                failed = [(name, p.returncode) for name, p in services if p.poll() is not None]
                if portal.camera_available and failed:
                    portal.camera_available = False
                    portal.granted.clear()
                    print('mbox: camera unavailable (' + ', '.join(f'{name} exited {code}' for name, code in failed)
                          + '); keeping application open; relaunch to restore camera', file=sys.stderr, flush=True)
                    # Revoke even already-issued PipeWire FDs by stopping the private
                    # camera server. Keep the app and its session bus, not a stale
                    # source or a background reconnect loop. Closing source stdin
                    # propagates EOF through vsock to release host capture.
                    capture_services = [source, wireplumber, pipewire]
                    for p in capture_services:
                        if p.poll() is None:
                            try: p.terminate()
                            except ProcessLookupError: pass
                    deadline = loop.time() + 2
                    while any(p.poll() is None for p in capture_services) and loop.time() < deadline:
                        await asyncio.sleep(.05)
                    for p in capture_services:
                        if p.poll() is None:
                            try: p.kill()
                            except ProcessLookupError: pass
                    # poll() reaps exited children; final cleanup also waits for
                    # any delayed exits. Do not stall the app on blocked I/O.
                    for p in capture_services: p.poll()
                    if bus.connected:
                        try:
                            await bus.send(Message(path='/org/freedesktop/portal/desktop',
                                interface='org.freedesktop.DBus.Properties', member='PropertiesChanged',
                                message_type=MessageType.SIGNAL, signature='sa{sv}as',
                                body=['org.freedesktop.portal.Camera', {'IsCameraPresent':Variant('b',False)}, []]))
                        except Exception:
                            # A concurrently lost bus must not turn camera failure
                            # back into application termination.
                            print('mbox: camera-unavailable notification failed', file=sys.stderr)
                await asyncio.sleep(.1)
            return app.returncode
        finally: bus.disconnect()

def stop(signum, frame): raise SystemExit(128+signum)
signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
if __name__ == '__main__':
    try:
        sys.exit(asyncio.run(main()))
    finally:
        for p in reversed(children):
            if p.poll() is None: p.terminate()
        for p in reversed(children):
            try: p.wait(timeout=2)
            except subprocess.TimeoutExpired: p.kill(); p.wait()
