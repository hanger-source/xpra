# SPDX-License-Identifier: Apache-2.0
"""Show an AppKit backdrop only where the Xpra window has no pixels yet."""
import weakref

import AppKit
import Quartz
import cairo
import objc
from xpra.client.gui.window_base import ClientWindowBase
from xpra.client.gtk3.opengl.drawing_area import GLContext, GLDrawingArea
from xpra.client.gtk3.window.base import GTKClientWindowBase
from xpra.client.subsystem.window.manager import WindowManagerClient
from xpra.opengl import backing as gl
from xpra.os_util import gi_import
from xpra.platform.darwin.gui import get_nsview

Rect = cairo.RectangleInt
GLib = gi_import("GLib")
POPUPS = {"MENU", "POPUP_MENU", "DROPDOWN_MENU", "TOOLTIP", "COMBO", "DIALOG", "UTILITY"}
# Drop low-opacity shadow pixels and keep the antialiased edge of the panel.
PANEL_ALPHA = bytes(max(0, 2 * a - 255) for a in range(256))


class LAOHGlassView(AppKit.NSGlassEffectView):
    def hitTest_(self, point):
        # The host GTK view retains drag, pointer and menu tracking.
        return None


class WindowGlass:
    def __init__(self, window, view, popup, alpha):
        self.window = weakref.ref(window)
        self.view = view
        self.effects = []
        self.size = window._backing.size
        self.early_size = None
        # A settings panel can be a normal top-level X11 window. Every new
        # backing starts empty regardless of the window manager hints.
        self.missing = cairo.Region(Rect(0, 0, *self.size))
        ns = view.window()
        ns.setOpaque_(False)
        ns.setBackgroundColor_(AppKit.NSColor.clearColor())
        # Retain Qt's own feathered shadow on translucent menus.
        self.mask = None
        self.shaped = alpha and not ns.styleMask() & AppKit.NSWindowStyleMaskTitled
        self.opening_popup = self.shaped and popup
        if self.shaped:
            if popup:
                ns.setHasShadow_(False)
            # X11 window bounds include Qt's shadow margin. Until we know
            # the contour, leave the transparent area unobstructed.
            window._backing._glass_shape = self
        else:
            self.update()

    def contour(self, backing, size, opacity):
        win = self.window()
        if not self.view or not win or win._backing is not backing or self.size != size:
            return False
        backing._glass_shape = None
        width, height = size
        if opacity:
            rgba = bytearray(width * height * 4)
            rgba[3::4] = opacity.translate(PANEL_ALPHA)
            provider = Quartz.CGDataProviderCreateWithCFData(bytes(rgba))
            self.mask = Quartz.CGImageCreate(width, height, 8, 32, width * 4,
                Quartz.CGColorSpaceCreateDeviceRGB(), Quartz.kCGImageAlphaPremultipliedLast,
                provider, None, False, Quartz.kCGRenderingIntentDefault)
        self.update()
        return False

    def resized(self, backing):
        # GdkQuartzView rounds its bounds up to the next allocation block.
        # Only the Xpra backing has the same pixel dimensions as window-size.
        size = backing.size
        if min(size) < 1 or size == self.size:
            return
        # Keep exactly the pixels preserved by Xpra's resize blit, including
        # outstanding holes during a second resize or a change of gravity.
        sx, sy, dx, dy, w, h = backing.gravity_copy_coords(*self.size, *size)
        self.missing.intersect(Rect(sx, sy, w, h))
        self.missing.translate(dx - sx, dy - sy)
        added = cairo.Region(Rect(0, 0, *size))
        added.subtract(Rect(dx, dy, w, h))
        self.missing.union(added)
        self.size = size
        if self.shaped:
            # The old alpha outline belongs to a different Qt surface.
            # Never stretch it or cover the shadow with a rectangular view.
            self.mask = None
            backing._glass_shape = self if not self.missing.is_empty() else None
        self.update()
        if self.early_size == size and not self.missing.is_empty():
            # A draw for the new dimensions can beat GTK's configure and be
            # clipped to the old drawable. Re-request just that lost frame.
            self.window().refresh_window()
        self.early_size = None

    def painted(self, backing, rect, size):
        win = self.window()
        if not self.view or not win or win._backing is not backing:
            return
        # The packet may beat configure or be rounded to whole Retina
        # points. The GL blit still wrote its intersection with this backing.
        self.early_size = size if size != self.size else None
        blit = getattr(backing, "_glass_blit", None)
        backing._glass_blit = None
        self.missing.subtract(Rect(*(blit or rect)))
        if self.missing.is_empty():
            self.opening_popup = False
            backing._glass_shape = None
        # A GL upload can precede the actual swap. Metal completes its
        # native commit before the mmap callback and never issues a GL blit.
        if blit and backing._glass_gl_pending:
            backing._glass_upload = self
        else:
            self.update()

    def update(self):
        waiting = getattr(self.window()._backing, "_glass_shape", None) is self
        count = 0 if waiting else self.missing.num_rectangles()
        while len(self.effects) > count:
            self.effects.pop().removeFromSuperview()
        if not count:
            self.mask = None
            return
        bounds = self.view.bounds()
        ww, wh = self.window()._backing.render_size
        sx, sy = ww / self.size[0], wh / self.size[1]
        for i in range(count):
            r = self.missing.get_rectangle(i)
            y = r.y if self.view.isFlipped() else self.size[1] - r.y - r.height
            frame = ((bounds.origin.x + r.x * sx, bounds.origin.y + y * sy),
                     (r.width * sx, r.height * sy))
            if i < len(self.effects):
                effect = self.effects[i]
                effect.setFrame_(frame)
            else:
                effect = LAOHGlassView.alloc().initWithFrame_(frame)
                effect.setWantsLayer_(True)
                effect.setStyle_(AppKit.NSGlassEffectViewStyleClear)
                effect.setCornerRadius_(0)
                self.view.addSubview_(effect)
                self.effects.append(effect)
            if self.mask:
                mask = Quartz.CALayer.layer()
                mask.setFrame_(effect.bounds())
                mask.setContents_(self.mask)
                w, h = self.size
                mask.setContentsRect_(((r.x / w, r.y / h), (r.width / w, r.height / h)))
                effect.layer().setMask_(mask)

    def close(self):
        self.mask = None
        for effect in self.effects:
            effect.removeFromSuperview()
        self.effects.clear()
        self.view = None


def attach(window, popup, alpha):
    if (ptr := get_nsview(window)) and window._backing:
        window._glass = WindowGlass(window, objc.objc_object(c_void_p=ptr), popup, alpha)


def detach(window):
    if glass := getattr(window, "_glass", None):
        window._glass = None
        glass.close()


def install():
    # Xpra 7.0.3 allocates its window and resize targets separately from
    # the upload textures. Preserve transparency only in unwritten pixels.
    # BGRX still uploads via RGB8 (opaque), BGRA keeps the original alpha.
    gl.ALWAYS_RGBA = True
    clear = gl.glClearColor
    original_swap = GLDrawingArea.do_gl_show
    original_painted = GLDrawingArea.painted
    original_upload = GLDrawingArea.ui_paint_rgb
    original_show = WindowManagerClient.show_window
    original_resize = GTKClientWindowBase._set_backing_size
    original_draw = ClientWindowBase.draw_region

    def init_drawable(self):
        self.context = GLContext(True)

    def clear_backing(red, green, blue, alpha):
        # Only Xpra's backing module clears here, never the application's
        # GL/Metal contexts. Keep the renderer's actual pixel data intact.
        clear(red, green, blue, 0 if red == green == blue == 0 else alpha)

    def gl_painted(self, context, x, y, w, h, flush):
        # Shared Metal also owns a GLDrawingArea, but bypasses this method.
        # Its successful mmap completion already includes the native commit.
        self._glass_blit = (x, y, w, h)
        self._glass_gl_pending = True
        return original_painted(self, context, x, y, w, h, flush)

    def swap(self, rect_count):
        original_swap(self, rect_count)
        self._glass_gl_pending = False
        if glass := getattr(self, "_glass_upload", None):
            self._glass_upload = None
            if glass.view:
                glass.update()

    def upload(self, encoding, fmt, data, x, y, w, h, rw, rh, stride, options, callbacks):
        # Read only the first alpha plane, before the mmap slot is released.
        # AppKit objects stay on the main thread. No texture readback.
        glass = getattr(self, "_glass_shape", None)
        # A popup's first full frame supplies both the outline and the menu.
        # Inserting a backdrop ahead of that same upload flashes for a frame.
        # Keep the clear drawable until the pixels land. Resizes still use glass.
        if (glass and not glass.opening_popup and encoding == "mmap"
                and (x, y) == (0, 0) and (w, h) == glass.size
                and stride == 4 * w and len(data) == h * stride):
            opacity = memoryview(data)[3::4].tobytes() if fmt == "BGRA" else None
            GLib.idle_add(glass.contour, self, (w, h), opacity, priority=GLib.PRIORITY_HIGH_IDLE)
        return original_upload(self, encoding, fmt, data, x, y, w, h, rw, rh, stride, options, callbacks)

    def show(self, wid, window, metadata, override_redirect):
        popup = (override_redirect or metadata.intget("transient-for", 0) > 0
                 or not POPUPS.isdisjoint(metadata.strtupleget("window-type")))
        alpha = metadata.boolget("has-alpha", False)
        window.connect_after("realize", attach, popup, alpha)
        window.connect("unrealize", detach)
        if window.get_realized():
            attach(window, popup, alpha)
        return original_show(self, wid, window, metadata, override_redirect)

    def resize(self, ww, wh):
        original_resize(self, ww, wh)
        if glass := getattr(self, "_glass", None):
            glass.resized(self._backing)

    def draw(self, x, y, width, height, coding, data, stride, options, callbacks):
        # Decode runs off the UI thread. Keep the existing paint and ACK
        # chain intact. Never retain the shared buffer or look at its colors.
        glass = getattr(self, "_glass", None)
        if (glass and (glass.effects or getattr(self._backing, "_glass_shape", None)
                       or options.get("window-size", glass.size) != glass.size)
                and coding == "mmap" and options.boolget("paint", True)):
            backing = self._backing
            size = options.intpair("window-size", glass.size)

            def done(success, message=""):
                # The mmap upload and its completion run on the GTK thread.
                if success == 1:
                    glass.painted(backing, (x, y, width, height), size)

            callbacks.append(done)
        return original_draw(self, x, y, width, height, coding, data, stride, options, callbacks)

    GLDrawingArea.init_gl_config = init_drawable
    GLDrawingArea.ui_paint_rgb = upload
    gl.glClearColor = clear_backing
    GLDrawingArea.painted = gl_painted
    GLDrawingArea.do_gl_show = swap
    WindowManagerClient.show_window = show
    GTKClientWindowBase._set_backing_size = resize
    ClientWindowBase.draw_region = draw
