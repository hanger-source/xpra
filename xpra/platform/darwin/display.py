# Modified by hanger-source on 2026-12-25 for Linux App on HL.
# This file is part of Xpra.
# Copyright (C) 2026 Antoine Martin <antoine@xpra.org>
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

from AppKit import NSApplicationDidChangeScreenParametersNotification, NSApplicationDidBecomeActiveNotification
from Foundation import NSObject, NSNotificationCenter
from Quartz.CoreGraphics import CGDisplayRegisterReconfigurationCallback, CGDisplayRemoveReconfigurationCallback
from Quartz import kCGDisplayBeginConfigurationFlag, kCGDisplaySetModeFlag

from xpra.log import Logger
from xpra.util.env import envbool

log = Logger("osx", "events")


class ScreenObserver(NSObject):
    def screensChanged_(self, notification) -> None:
        if notification.name() == NSApplicationDidBecomeActiveNotification:
            # The previous Space may have suspended layout updates without
            # delivering the matching resume when a monitor disappeared.
            self.display.resume_screen_size_change(notification)
        else:
            self.display.screen_size_changed()


class DarwinDisplayReconfigWatcher:
    """
    Watches for display (GPU) reconfiguration events, re-creating OpenGL
    windows when needed, feeding the `display` subsystem.
    """

    def __init__(self, display_client):
        self.display = display_client
        self.observer = None

    def setup(self) -> None:
        # CoreGraphics can finish before AppKit updates NSScreen, or while
        # the app is suspended. Reconcile on the main loop once the desktop
        # is available, also when returning to an app left in the background.
        self.observer = ScreenObserver.alloc().init()
        self.observer.display = self.display
        center = NSNotificationCenter.defaultCenter()
        for name in (NSApplicationDidChangeScreenParametersNotification, NSApplicationDidBecomeActiveNotification):
            center.addObserver_selector_name_object_(self.observer, b"screensChanged:", name, None)
        r = CGDisplayRegisterReconfigurationCallback(self.cg_display_change, self)
        if r != 0:
            log.warn("Warning: failed to register display reconfiguration callback")

    def cleanup(self) -> None:
        if self.observer:
            NSNotificationCenter.defaultCenter().removeObserver_(self.observer)
            self.observer.display = None
            self.observer = None
        try:
            r = CGDisplayRemoveReconfigurationCallback(self.cg_display_change, self)
        except ValueError as e:
            log("CGDisplayRemoveReconfigurationCallback: %s", e)
            # if we exit from a signal, this may fail
            r = 1
        if r != 0:
            # don't bother logging this as a warning since we are terminating anyway:
            log("failed to unregister display reconfiguration callback")

    def cg_display_change(self, display, flags, userinfo) -> None:
        log("cg_display_change%s", (display, flags, userinfo))
        if flags & ~kCGDisplayBeginConfigurationFlag:
            self.display.screen_size_changed()
        if not envbool("XPRA_OPENGL_REINIT_WINDOWS", True):
            return
        if not (flags & kCGDisplaySetModeFlag):
            # The display mode has not changed.
            return
        # opengl windows may need to be re-created since the GPU may have changed:
        opengl = self.display.get_subsystem("opengl")
        window = self.display.get_subsystem("window")
        if opengl and window and opengl.enabled:
            window.reinit_windows()
