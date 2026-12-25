# SPDX-License-Identifier: Apache-2.0
"""Xpra 7.0.3 seamless display: Xorg writes straight into the Mac mapping.

Only draw packets use these slots. Keep Xpra's damage scheduler, window
lifecycle, authenticated mmap negotiation, normal paint callbacks and ACKs.
"""
import ctypes as c
import os
import runpy
import weakref
from collections import deque
from time import monotonic

from gi.repository import GLib, GObject
from xpra.net.common import BACKWARDS_COMPATIBLE
from xpra.server.source import mmap as server_mmap
from xpra.server.source.window import WindowsConnection
from xpra.server.window.compress import WindowSource
from xpra.util.objects import typedict
from xpra.x11.dispatch import add_catchall_receiver
from xpra.x11.error import xlog, xswallow
from xpra.x11.subsystem.window import SeamlessWindowServer


class Cookie(c.Structure):
    _fields_ = [("sequence", c.c_uint32)]


class ImageReply(c.Structure):
    _fields_ = [("response", c.c_uint8), ("depth", c.c_uint8), ("sequence", c.c_uint16),
                ("length", c.c_uint32), ("visual", c.c_uint32), ("size", c.c_uint32)]


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


ptr, u32, u16, i16, u8 = c.c_void_p, c.c_uint32, c.c_uint16, c.c_int16, c.c_uint8
xcb = c.CDLL("libxcb-shm.so.0")
xlib = c.CDLL("libX11.so.6")
flush_x = bind(xlib, "XFlush", c.c_int, ptr)
set_background = bind(xlib, "XSetWindowBackground", c.c_int, ptr, c.c_ulong, c.c_ulong)
xext = c.CDLL("libXext.so.6")


class SyncValue(c.Structure):
    _fields_ = [("hi", c.c_int), ("lo", u32)]


sync_init = bind(xext, "XSyncInitialize", c.c_int, ptr, ptr, ptr)
sync_set = bind(xext, "XSyncSetCounter", c.c_int, ptr, c.c_ulong, SyncValue)
sync_query = bind(xext, "XSyncQueryCounter", c.c_int, ptr, c.c_ulong, c.POINTER(SyncValue))
connection = bind(c.CDLL("libX11-xcb.so.1"), "XGetXCBConnection", ptr, ptr)
free = bind(c.CDLL(None), "free", None, ptr)
memcmp = bind(c.CDLL(None), "memcmp", c.c_int, ptr, ptr, c.c_size_t)
generate_id = bind(xcb, "xcb_generate_id", u32, ptr)
attach = bind(xcb, "xcb_shm_attach_fd_checked", Cookie, ptr, u32, c.c_int, u8)
check = bind(xcb, "xcb_request_check", ptr, ptr, Cookie)
detach = bind(xcb, "xcb_shm_detach", Cookie, ptr, u32)
capture = bind(xcb, "xcb_shm_get_image", Cookie, ptr, u32, i16, i16, u16, u16, u32, u8, u32, u32)
image_reply = bind(xcb, "xcb_shm_get_image_reply", c.POINTER(ImageReply), ptr, Cookie, c.POINTER(ptr))


# Hold the exact fd Xpra validated, including its owner and link checks.
# The Mac unlinks the name after negotiation, before the first draw.
map_file = server_mmap.init_server_mmap
pending_files = weakref.WeakKeyDictionary()


def map_pixels(fd, size):
    mapping, length = map_file(fd, size)
    if mapping is not None:
        pending_files[mapping] = os.fdopen(os.dup(fd), "r+b", buffering=0)
    return mapping, length


def x_error(error):
    code = c.cast(error, c.POINTER(u8))[1]
    free(error)
    return code


class Frames:
    """UI-thread ownership. Never recycle by age or by a newer frame's ACK."""

    def __init__(self, area):
        from xpra.x11.bindings.display_source import get_display_ptr
        self.display = get_display_ptr()
        self.conn = connection(self.display) if self.display else None
        if not self.conn:
            raise RuntimeError("Xpra has no XCB display connection")
        self.seg = generate_id(self.conn)
        flush_x(self.display)
        with pending_files.pop(area.mmap) as file:
            # XCB takes ownership of the descriptor passed to AttachFd.
            error = check(self.conn, attach(self.conn, self.seg, os.dup(file.fileno()), 0))
        if error:
            raise RuntimeError(f"MIT-SHM AttachFd failed ({x_error(error)})")
        # Xpra reserves bytes [0,8) for its legacy ring pointers. Its reader
        # still advances the read pointer. Only paint ACKs grant reuse here.
        self.stride = ((area.size - 8) // 3) & ~3
        self.available = deque(8 + i * self.stride for i in range(3))
        self.sent = {}
        self.waiting = {}
        self.next_sequence = 1
        print("LAOH Xorg shared frames ready", flush=True)

    def close(self):
        from xpra.x11.bindings.display_source import get_display_ptr
        if self.seg and get_display_ptr() == self.display:
            detach(self.conn, self.seg)
            flush_x(self.display)
        self.seg = 0
        self.waiting.clear()
        self.sent.clear()
        return False

    def release(self, wid, sequence):
        offset = self.sent.pop((wid, sequence), None)
        if offset is None:
            return False
        self.available.append(offset)
        while self.waiting:
            source = next(iter(self.waiting))
            del self.waiting[source]
            if not source.is_cancelled() and not source.suspended and source.window.is_managed():
                source.refresh()
                break
        return False

    def draw(self, source, damage_time, x, y, w, h, options, flush):
        if not self.seg:
            return
        if not self.available:
            # Keep damage, not an old frame. Request the current contents
            # once the slow reader finishes. Never block Xpra's UI thread.
            self.waiting[source] = None
            return
        width, height = source.may_update_window_dimensions()
        composite = source.window._composite
        handle = composite.get_contents_handle() if composite else None
        if not handle:
            return
        right = min(x + w, width, handle.get_width())
        bottom = min(y + h, height, handle.get_height())
        x, y = max(0, x), max(0, y)
        w, h = right - x, bottom - y
        if w <= 0 or h <= 0:
            return
        size = w * h * 4
        if size > self.stride:
            raise RuntimeError("Xorg surface exceeds the negotiated frame size")
        offset = self.available[0]
        started = monotonic()
        flush_x(self.display)
        # GetImage is synchronous with the Xorg write. No Python pixel
        # object exists: only the reply header and chunk coordinates move.
        cookie = capture(self.conn, handle.get_drawable(), x, y, w, h, 0xffffffff, 2, self.seg, offset)
        error = ptr()
        result = image_reply(self.conn, cookie, c.byref(error))
        if error:
            code = x_error(error)
            if code in (3, 8, 9):  # window resized or destroyed during capture
                composite.invalidate_pixmap()
                return
            raise RuntimeError(f"MIT-SHM GetImage failed ({code})")
        if not result:
            raise ConnectionError("Xorg closed the MIT-SHM connection")
        try:
            depth, actual = result.contents.depth, result.contents.size
        finally:
            free(result)
        if depth not in (24, 32) or actual != size:
            raise ValueError("unexpected Xorg ZPixmap layout")
        alpha = depth == 32 and not source.discard_alpha
        if (alpha and source.is_OR and not source.is_tray and source._sequence == 1
                and (x, y, w, h) == (0, 0, width, height)):
            # CreateWindow and MapWindow can arrive in the same XCB batch.
            # In that case XComposite may already have copied the opaque
            # black root into the ARGB popup. Recognize only an exact full
            # fill, never infer it from dark corners or from a timeout.
            # Leave the slot free until the application damages the pixmap.
            first = u32.from_buffer(source._mmap.mmap, offset)
            if first.value == 0xff000000:
                start = c.addressof(first)
                if memcmp(start, start + 4, size - 4) == 0 and is_popup(source):
                    return
        fmt = "BGRA" if alpha else "BGRX"
        # The profile's tray reader consumes native BGRA before acknowledging.
        if fmt not in source.rgb_formats and not source.is_tray:
            if fmt == "BGRA" and "BGRX" in source.rgb_formats and not source.supports_transparency:
                fmt = "BGRX"
            else:
                raise RuntimeError(f"client does not accept {fmt} shared pixels")
        source.image_depth = depth
        source.pixel_format = fmt
        source._sequence += 1
        source._damage_packet_sequence = max(source._damage_packet_sequence, self.next_sequence)
        chunks = ((offset, size),)
        # A multi-rectangle update may exhaust the pool before its last
        # packet. Flush what fits so that the client can return the slots.
        meta = {"rgb_format": fmt, "chunks": chunks, "flush": min(flush, len(self.available) - 1)}
        opts = typedict(options)
        opts["window-size"] = (width, height)
        packet = source.make_draw_packet(x, y, w, h, "mmap", chunks if BACKWARDS_COMPATIBLE else b"",
                                         w * 4, meta, opts)
        key = packet.get_wid(), packet.get_u64(8)
        self.next_sequence = key[1] + 1
        self.sent[key] = self.available.popleft()
        source.global_statistics.mmap_bytes_sent += size
        source.global_statistics.mmap_free_size = self.stride * len(self.available)
        source.call_in_encode_thread(source.queue_damage_packet, packet, damage_time, started, opts)


original_ack = WindowsConnection.client_ack_damage
original_cleanup = server_mmap.MMAP_Connection.cleanup
original_clamp = SeamlessWindowServer.client_clamp_window
original_add = SeamlessWindowServer._add_new_window

POPUPS = {"MENU", "POPUP_MENU", "DROPDOWN_MENU", "TOOLTIP", "COMBO", "DIALOG", "UTILITY"}
SYNC_REQUEST = "_NET_WM_SYNC_REQUEST"


class ResizeSync:
    """Pair client-driven resizes with the application's EWMH repaint counter."""
    def __init__(self, display, counter):
        self.display = display
        self.counter = counter
        self.serial = 0
        self.pending = False
        self.deadline = 0
        sync_set(display, counter, SyncValue())

    def request(self, server, window):
        from xpra.x11.bindings.window import X11WindowBindings
        x11 = X11WindowBindings()
        xid = window.get_property("xid")
        self.serial += 1
        with xlog:
            now = x11.get_server_time(window.corral_xid)
            x11.sendClientMessage(xid, xid, False, 0, "WM_PROTOCOLS", SYNC_REQUEST,
                                  now, self.serial & 0xffffffff, self.serial >> 32, 0)
        self.deadline = monotonic() + 1.0
        if not self.pending:
            self.pending = True
            GLib.timeout_add(16, self.check, server, window)

    def check(self, server, window):
        if not window.is_managed() or not server.get_wid(window):
            self.pending = False
            return False
        value = SyncValue()
        ok = False
        with xlog:
            ok = sync_query(self.display, self.counter, c.byref(value))
        if not ok or (value.hi << 32 | value.lo) != self.serial:
            if ok and monotonic() < self.deadline:
                return True
            # A disappearing counter or hung client must not block later paints.
            print("Xpra resize acknowledgement failed", window.get_property("xid"),
                  self.serial, flush=True)
        self.pending = False
        server.refresh_window(window)
        return False


def is_popup(source):
    if not POPUPS.isdisjoint(source.window_type):
        return True
    # Qt also uses untyped override-redirect windows for custom popups.
    # QXcbWindow requests SaveUnder for them, unlike ordinary surfaces.
    from xpra.x11.bindings.window import X11WindowBindings
    with xswallow:
        attrs = X11WindowBindings().getWindowAttributes(source.window.get_property("xid"))
        return bool(attrs and attrs["save-under"])
    return False


class PopupBackground(GObject.GObject):
    # Override-redirect menus bypass the WM's map request and _add_new_window.
    # Initialize the ARGB background on creation, before XComposite copies
    # the opaque root into the new backing. Never clear a painted window.
    __gsignals__ = {"x11-create-event": (GObject.SignalFlags.RUN_LAST, None, (GObject.TYPE_PYOBJECT,))}

    def do_x11_create_event(self, event):
        from xpra.x11.bindings.core import get_root_xid
        from xpra.x11.bindings.display_source import get_display_ptr
        from xpra.x11.bindings.window import X11WindowBindings
        if event.delivered_to != get_root_xid():
            return
        with xswallow:
            attrs = X11WindowBindings().getWindowAttributes(event.window)
            if (attrs and attrs["override-redirect"] and attrs["save-under"]
                    and attrs["depth"] == 32 and not attrs["map-state"]):
                set_background(get_display_ptr(), event.window, 0)


def add_window(self, window):
    from xpra.x11.bindings.display_source import get_display_ptr
    display = get_display_ptr()
    # The client is still inside an unmapped Xpra corral. An ARGB popup
    # with no X background can inherit opaque pixels from its 24-bit parent
    # on map. Initialize those exposed pixels before the first damage.
    if window.has_alpha() and (window.get_property("transient-for")
                               or not POPUPS.isdisjoint(window.get_property("window-type"))):
        with xlog:
            set_background(display, window.get_property("xid"), 0)
    if SYNC_REQUEST in (window.get_property("protocols") or ()):
        counters = window.array_get(SYNC_REQUEST + "_COUNTER", "u32", ignore_errors=True)
        if counters and counters[0] and sync_init(display, c.byref(c.c_int()), c.byref(c.c_int())):
            with xlog:
                window._resize_sync = ResizeSync(display, counters[0])
    return original_add(self, window)


def clamp_window(self, proto, wid, window, x, y, w, h):
    # Qt may change a fixed size while the initial map is in flight.
    # Constrain the client's geometry before Xpra stores it. Otherwise
    # X11 keeps the new size but the delayed resize echoes the old one.
    hints = window.get_property("size-constraints") or {}
    fixed = hints.get("minimum-size")
    if fixed and fixed == hints.get("maximum-size") and (w, h) != fixed:
        w, h = window.calc_constrained_size(w, h, hints)
    geometry = original_clamp(self, proto, wid, window, x, y, w, h)
    sync = getattr(window, "_resize_sync", None)
    if sync and window.get_property("shown") and geometry != window.get_property("client-geometry"):
        size = window.calc_constrained_size(*geometry[2:4], hints)
        if size != window.get_dimensions():
            sync.request(self, window)
    return geometry


def draw(source, damage_time, x, y, w, h, coding, options, flush=0):
    if source.suspended or source.is_cancelled() or not source.window.is_managed():
        return
    # Xorg damage also includes the unpainted padding created by a resize.
    # Keep the existing pixels and native backdrop until the client repaints.
    sync = getattr(source.window, "_resize_sync", None)
    if sync and sync.pending:
        return
    area = source._mmap
    if not area:
        raise RuntimeError("Xpra shared frame handshake missing")
    if not hasattr(area, "frames"):
        area.frames = Frames(area)
    area.frames.draw(source, damage_time, x, y, w, h, options, flush)


def ack(self, sequence, wid, width, height, decode_time, message):
    frames = getattr(self.mmap_write_area, "frames", None)
    if frames:
        GLib.idle_add(frames.release, wid, sequence)
    return original_ack(self, sequence, wid, width, height, decode_time, message)


def cleanup(self):
    frames = getattr(self.mmap_write_area, "frames", None)
    if frames:
        GLib.idle_add(frames.close)
    return original_cleanup(self)


server_mmap.init_server_mmap = map_pixels
add_catchall_receiver("x11-create-event", PopupBackground())
server_mmap.MMAP_Connection.cleanup = cleanup
WindowSource.process_damage_region = draw
WindowsConnection.client_ack_damage = ack
SeamlessWindowServer.client_clamp_window = clamp_window
SeamlessWindowServer._add_new_window = add_window
runpy.run_path("/usr/bin/xpra", run_name="__main__")
