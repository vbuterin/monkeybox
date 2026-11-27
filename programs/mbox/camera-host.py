"""Invocation-scoped V4L2 -> fixed BGRA stream, driven by one-byte guest control.

The guest owns demand: it sends b'1' when a PipeWire consumer is streaming and
b'0' after an idle grace period. The host opens the capture device only for the
duration of a capture session, so the host's camera hardware indicator tracks
real use instead of application startup probes. No guest commands are accepted
beyond the two control bytes; any other reverse traffic is a violation.
"""
import ctypes
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time

FFMPEG, DEVICE, SOCKET = sys.argv[1:]
# MIPI cameras (laptop "Preview" units) routinely need seconds before the first
# frame; a capture session that has delivered nothing gets this long.
FIRST_FRAME_S = 20.0
# Once frames flow, this much silence from the capture child ends the session.
FRAME_S = 5.0
# Sessions that end without ever delivering a frame, in a row: the camera or
# driver is not usable this invocation, so stop rather than hot-loop.
MAX_EMPTY_SESSIONS = 5

validate = os.open(DEVICE, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
try:
    st = os.fstat(validate)
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != 81:
        raise SystemExit('mbox: camera must be a Video4Linux character device')
finally:
    os.close(validate)
# O_PATH above never invokes the driver open, so startup validation cannot
# power the camera; sessions below do the real open per capture.

listener = socket.socket(socket.AF_UNIX)
listener.bind(SOCKET); os.chmod(SOCKET, 0o600); listener.listen(1)
client = None
child = None
fd = -1
pending = bytearray()
last_progress = 0.0
delivered = False
empty_sessions = 0

def stop(signum, frame):
    raise SystemExit(128 + signum)

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
for sig in STOP_SIGNALS:
    signal.signal(sig, stop)

# Linux-only, single-threaded helper. Arm before exec; SIGKILL is deliberate:
# FFmpeg may ignore graceful termination after a camera/driver stall. It must
# not keep the camera when its supervising bridge is gone (including
# SIGKILL/OOM).
libc = ctypes.CDLL(None, use_errno=True)
parent_pid = os.getpid()

def capture_setup(old_mask):
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        os._exit(125)
    # Parent could have died between fork and prctl; don't miss that window.
    if os.getppid() != parent_pid:
        os._exit(125)
    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

def start_session():
    """Open the capture device and stream fixed BGRA frames to the guest."""
    global child, fd, last_progress, delivered
    # Revalidate per session: a path rename must not silently change devices.
    fd = os.open(DEVICE, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    st = os.fstat(fd)
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != 81:
        os.close(fd); fd = -1
        raise SystemExit('mbox: camera device changed to a non-V4L2 node')
    # Lower-resolution initial implementation: 7.68 MB/s at 25 fps, no
    # compressed guest parser and no dimension/format negotiation from the
    # guest. Don't let a termination handler interrupt Popen before its return
    # value is assigned; restore the mask in the child before exec as well as
    # in the supervisor after assignment.
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    try:
        child = subprocess.Popen([FFMPEG,'-nostdin','-hide_banner','-loglevel','error',
            '-f','v4l2','-i',f'/proc/self/fd/{fd}', '-an','-vf','scale=320:240,fps=25',
            '-pix_fmt','bgra','-f','rawvideo','pipe:1'], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, pass_fds=(fd,),
            preexec_fn=lambda: capture_setup(old_mask))
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    os.close(fd); fd = -1
    os.set_blocking(child.stdout.fileno(), False)
    selector.register(child.stdout, selectors.EVENT_READ)
    pending.clear()
    delivered = False
    last_progress = time.monotonic()

def end_session(count_empty):
    """Stop capture and release the host camera; the bridge keeps serving.

    Idempotent and signal-reentrant: a TERM during the terminate/escalate wait
    raises SystemExit into the finally, which re-enters this with the remaining
    child state and finishes the cleanup.
    """
    global child, fd, pending, delivered, empty_sessions
    if child is not None:
        try: selector.unregister(child.stdout)
        except (KeyError, ValueError): pass
        if child.poll() is None:
            child.terminate()
            try: child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait()
        child = None
    if fd >= 0:
        os.close(fd); fd = -1
    was_delivered = delivered
    pending.clear()
    delivered = False
    if count_empty and not was_delivered:
        empty_sessions += 1
        if empty_sessions >= MAX_EMPTY_SESSIONS:
            raise SystemExit('mbox: camera capture keeps failing')

selector = selectors.DefaultSelector()
try:
    client, _ = listener.accept()
    listener.close()
    client.setblocking(False)
    selector.register(client, selectors.EVENT_READ)
    while True:
        selector.modify(client, selectors.EVENT_READ |
                        (selectors.EVENT_WRITE if pending else 0))
        for key, events in selector.select(.2):
            if key.fileobj is client:
                if events & selectors.EVENT_READ:
                    data = client.recv(64)
                    if not data:
                        # Guest source gone: the whole service ends.
                        raise SystemExit(0)
                    for b in data:
                        if b == 0x31:  # '1': a guest consumer is streaming
                            if child is None:
                                start_session()
                        elif b == 0x30:  # '0': the guest released the camera
                            end_session(count_empty=False)
                        else:
                            raise SystemExit('mbox: invalid camera control byte')
                if events & selectors.EVENT_WRITE:
                    try: n = client.send(pending)
                    except BlockingIOError: continue
                    except (BrokenPipeError, ConnectionResetError):
                        raise SystemExit(0)
                    del pending[:n]; last_progress = time.monotonic()
                    delivered = True
            elif child is not None and key.fileobj is child.stdout:
                data = child.stdout.read(65536)
                if not data:
                    print('mbox: camera capture ended', file=sys.stderr, flush=True)
                    end_session(count_empty=True)
                    break
                pending.extend(data)
                # At most two frames buffered. A stalled guest ends capture;
                # it cannot request additional buffering or device controls.
                if len(pending)>2*320*240*4:
                    print('mbox: camera receiver is too slow', file=sys.stderr, flush=True)
                    end_session(count_empty=True)
                    break
        if child is not None and time.monotonic()-last_progress > (
                FIRST_FRAME_S if not delivered else FRAME_S):
            print('mbox: camera capture stalled', file=sys.stderr, flush=True)
            end_session(count_empty=True)
finally:
    # A second TERM/INT/HUP must not raise SystemExit out of the grace-period
    # wait and skip escalation/reaping. Outer launchers may signal us again.
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    listener.close()
    if client: client.close()
    if child is not None or fd >= 0 or pending:
        end_session(count_empty=False)
    Path(SOCKET).unlink(missing_ok=True)
