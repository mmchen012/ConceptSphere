"""Announce screen off and primary display orientation on wake (NVDA 2026.2).

Uses Windows lid notifications, independently of WM_DISPLAYCHANGE. The first
lid notification is a baseline, not an opening. No keyboard or focus is changed.
"""

import ctypes
import sys
import time
import uuid

import api
import braille
import core
import globalPluginHandler
import queueHandler
import speech
import windowUtils
from logHandler import log
from scriptHandler import script
from winAPI import _displayTracking, secureDesktop


WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 4
PBT_APMRESUMESUSPEND = 7
PBT_APMRESUMEAUTOMATIC = 18
PBT_POWERSETTINGCHANGE = 0x8013
LID_GUID = uuid.UUID("BA3E0F4D-B817-4094-A2D1-D56379E6A0F3").bytes_le
DISPLAY_GUID = uuid.UUID("2B84C20E-AD23-4DDF-93DB-05FFBD7EFCA5").bytes_le
CONSOLE_DISPLAY_GUID = uuid.UUID("6FE69556-704A-47A0-8F24-C28D936FDA47").bytes_le
POWER_SETTINGS = {LID_GUID: "lid", DISPLAY_GUID: "session display", CONSOLE_DISPLAY_GUID: "console display"}


def _schedule(delay, callback, *args):
    if delay == 0:
        # Use NVDA's immediate core queue, not a zero-interval wx timer or
        # reentrant speech inside the Windows power-notification callback.
        queueHandler.queueFunction(queueHandler.eventQueue, callback, *args, _immediate=True)
    else:
        core.callLater(delay, callback, *args)


class _PowerHeader(ctypes.Structure):
    _fields_ = [("guid", ctypes.c_ubyte * 16), ("length", ctypes.c_uint32)]


def _readPowerSetting(address):
    # Consume the OS-owned data synchronously: lParam expires on return.
    if not address:
        return None
    header = _PowerHeader.from_address(address)
    guid = bytes(header.guid)
    if guid not in POWER_SETTINGS or header.length != 4:
        return None
    value = ctypes.c_uint32.from_address(address + ctypes.sizeof(_PowerHeader)).value
    if value not in ((0, 1) if guid == LID_GUID else (0, 1, 2)):
        return None
    return guid, value


class LidState:
    """Main-thread state machine; injectable clock/scheduler for event-order tests."""

    def __init__(self, schedule, announce, ready, clock=time.monotonic, announceScreenOff=None):
        self.schedule = schedule
        self.announce = announce
        self.ready = ready
        self.clock = clock
        self.announceScreenOff = announceScreenOff
        self.alive = True
        self.lid = None
        self.display = None
        self.displayBySource = {}
        self.offSources = set()
        self.suspended = False
        self.pending = False
        self.generation = 0
        self.started = 0.0
        self.announcedSinceClose = False
        self.lastSpoken = float("-inf")
        self.lastStyle = None
        self.waitReason = None
        self.screenOffActive = False
        self.screenOffPending = False
        self.screenOffGeneration = 0
        self.screenOffStarted = 0.0

    def lidChanged(self, opened):
        previous = self.lid
        self.lid = bool(opened)
        log.info("Lid orientation: lid=%s previous=%s", self.lid, previous)
        if not opened:
            if previous is not False:
                self.announcedSinceClose = False
            self.cancel()
        elif previous is False:
            self._cancelScreenOff()
            self.suspended = False
            # A screen-on callback can speak before the lid-open callback.
            # Merge those reports, but let each fresh close/open speak even
            # within the normal four-second fallback deduplication window.
            self.request("lid opened", force=not self.announcedSinceClose)
        # An initial open snapshot and repeated open notifications stay silent.

    def displayChanged(self, value, source="session display"):
        previous = self.displayBySource.get(source)
        self.displayBySource[source] = value
        self.display = value != 0
        log.info("Lid orientation: %s=%s previous=%s", source, value, previous)
        if value == 0:
            self.offSources.add(source)
            if previous in (1, 2):
                # Require an actual transition from this same source. Initial
                # snapshots from different GUIDs must not invent a transition.
                self.cancel()
                if not self.screenOffActive:
                    self.screenOffActive = True
                    self._requestScreenOff(source)
        elif previous == 0:
            # Dim is no longer off. Rearm even for off->dim->off cycles.
            self.screenOffActive = False
            self._cancelScreenOff()
        if value == 1 and source in self.offSources:
            self.offSources.discard(source)
            # Screen wake is independent of system sleep and lid events. A
            # fresh screen-on transition can recover from a missed lid-open.
            self.suspended = False
            self.request("%s off to on" % source)
        # Initial on and dim->on without a preceding off are not wake events.

    def _requestScreenOff(self, source):
        if not self.alive or self.suspended or self.announceScreenOff is None:
            return
        self.screenOffGeneration += 1
        self.screenOffPending = True
        self.screenOffStarted = self.clock()
        log.info("Lid orientation: pending Screen off (%s)", source)
        self.schedule(0, self._deliverScreenOff, self.screenOffGeneration)

    def _deliverScreenOff(self, generation):
        if not self.alive or not self.screenOffPending or generation != self.screenOffGeneration:
            return
        self.screenOffPending = False
        # Do not replay a stale off report after sleep or after a blocked queue.
        # Unlike orientation on wake, this is a one-shot transition message.
        if self.suspended or self.clock() - self.screenOffStarted > 2.0 or not self.ready():
            log.info("Lid orientation: skipped Screen off; speech unavailable or event stale")
            return
        try:
            if self.announceScreenOff():
                log.info("Lid orientation: submitted Screen off to NVDA speech, elapsed=%.3fs",
                         self.clock() - self.screenOffStarted)
            else:
                log.info("Lid orientation: skipped Screen off; speech entry unavailable")
        except Exception:
            log.exception("Lid orientation: Screen off announcement failed")

    def _cancelScreenOff(self):
        self.screenOffPending = False
        self.screenOffGeneration += 1

    def suspend(self):
        self.suspended = True
        self.cancel()
        self._cancelScreenOff()

    def resume(self, interactive):
        self._cancelScreenOff()
        self.suspended = False
        log.info("Lid orientation: resume interactive=%s lid=%s", interactive, self.lid)
        if interactive:
            if self.lid is not False:
                self.request("interactive resume")
        # Automatic wake alone may be unattended; it stays silent.

    def request(self, reason, force=False):
        if not self.alive or self.pending:
            return
        if not force and self.clock() - self.lastSpoken < 4.0:
            return
        self.pending = True
        self.waitReason = None
        self.generation += 1
        self.started = self.clock()
        log.info("Lid orientation: pending (%s), cycle=%s", reason, self.generation)
        self.schedule(0, self._deliver, self.generation)

    def readinessChanged(self):
        if self.alive and self.pending and self.waitReason is not None:
            # Unlock/focus/display changes may restore readiness before the
            # retry timer. Invalidate that timer and try on the next queue pass.
            self.generation += 1
            self.waitReason = None
            self.schedule(0, self._deliver, self.generation)

    def _deliver(self, generation):
        if not self.alive or not self.pending or generation != self.generation:
            return
        if self.suspended:
            self.cancel()
            return
        if not self.ready():
            # Cached lid/display states are not speech prerequisites. New close
            # and suspend events already cancel this request synchronously.
            if self.waitReason != "desktop":
                log.info("Lid orientation: deferring speech for secure desktop or NVDA sleep mode")
                self.waitReason = "desktop"
            self.schedule(500, self._deliver, generation)
            return
        try:
            style = self.announce()
        except Exception:
            log.exception("Lid orientation: announcement failed")
            style = None
        if style is None:
            if self.waitReason != "speech":
                log.info("Lid orientation: waiting for orientation/speech availability")
                self.waitReason = "speech"
            self.schedule(500, self._deliver, generation)
            return
        self.lastSpoken = self.clock()
        self.lastStyle = style
        self.announcedSinceClose = True
        self.pending = False
        log.info("Lid orientation: submitted %s to NVDA speech, cycle=%s, elapsed=%.3fs",
                 style, generation, self.lastSpoken - self.started)

    def suppressNative(self, style):
        return (
            self.suspended or self.pending
            or (style == self.lastStyle and self.clock() - self.lastSpoken < 4.0)
        )

    def cancel(self):
        self.pending = False
        self.generation += 1

    def stop(self):
        self.alive = False
        self.cancel()
        self._cancelScreenOff()


class _PowerWindow(windowUtils.CustomWindow):
    className = "ConceptSphereLidOrientationWindow"

    def __init__(self, state):
        self.state = state
        self.registrations = []
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.register = self.user32.RegisterPowerSettingNotification
        self.register.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        self.register.restype = ctypes.c_void_p  # HPOWERNOTIFY is pointer-sized.
        self.unregister = self.user32.UnregisterPowerSettingNotification
        self.unregister.argtypes = [ctypes.c_void_p]
        self.unregister.restype = ctypes.c_int
        super().__init__(windowName="Lid orientation notifications")
        try:
            for guid, label in POWER_SETTINGS.items():
                data = (ctypes.c_ubyte * 16).from_buffer_copy(guid)
                handle = self.register(self.handle, ctypes.byref(data), 0)
                if not handle:
                    log.warning("Lid orientation: registration failed for %s, Windows error=%s", label, ctypes.get_last_error())
                    continue
                self.registrations.append(handle)
                log.info("Lid orientation: registered %s", label)
            if not self.registrations:
                raise RuntimeError("No lid/display power notification could be registered")
        except Exception:
            self.close()
            raise

    def windowProc(self, hwnd, msg, wParam, lParam):
        if msg != WM_POWERBROADCAST:
            return None
        try:
            if wParam == PBT_POWERSETTINGCHANGE:
                setting = _readPowerSetting(lParam)
                if setting:
                    guid, value = setting
                    if guid == LID_GUID:
                        self.state.lidChanged(value == 1)
                    else:
                        self.state.displayChanged(value, POWER_SETTINGS[guid])
            elif wParam == PBT_APMSUSPEND:
                self.state.suspend()
            elif wParam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                self.state.resume(wParam == PBT_APMRESUMESUSPEND)
        except Exception:
            log.exception("Lid orientation: power notification failed")
        return 1

    def close(self):
        for handle in self.registrations:
            if not self.unregister(handle):
                log.error("Lid orientation: could not unregister power notification")
        self.registrations.clear()
        if self.handle:
            self.destroy()


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._secure = False
        self._window = None
        self._nativeGeneration = 0
        self._state = LidState(_schedule, self._announce, self._ready, announceScreenOff=self._announceScreenOff)
        self._originalReport = _displayTracking.reportScreenOrientationChange
        # Store one bound method object so identity-based restoration is reliable.
        self._reportHook = self._reportOrientation
        try:
            self._window = _PowerWindow(self._state)
            secureDesktop.post_secureDesktopStateChange.register(self._desktopChanged)
            _displayTracking.reportScreenOrientationChange = self._reportHook
        except Exception:
            self._state.stop()
            if self._window:
                self._window.close()
            raise
        log.info("Lid orientation 1.3.0: Screen off announcements and immediate orientation on wake")

    def _desktopChanged(self, isSecureDesktop):
        log.info("Lid orientation: secure desktop=%s", isSecureDesktop)
        self._secure = isSecureDesktop
        self._state.readinessChanged()

    def _ready(self):
        if self._secure:
            return False
        try:
            focus = api.getFocusObject()
            if focus is not None and getattr(focus, "sleepMode", False):
                return False
        except Exception:
            return False
        return True

    def _announce(self):
        current = _displayTracking.getPrimaryDisplayOrientation()
        if current.width <= 0 or current.height <= 0:
            return None
        label = _("Landscape") if current.width > current.height else _("Portrait")
        return current.style if self._speakMessage(label) else None

    def _announceScreenOff(self):
        # Screen power feedback must not depend on querying a powered-off
        # display's dimensions. Use the exact requested phrase.
        return self._speakMessage("Screen off")

    def _speakMessage(self, label):
        speak = speech.speak
        # This is explicit system feedback. The user's focus-only speech filter
        # can reject it while its cached application focus is stale after wake.
        # Use that plugin's saved speech entry point for this single utterance;
        # native NVDA speech modes, synthesis, and physical Ctrl still apply.
        windowsPlugin = sys.modules.get("globalPlugins.windows_ui_enhancements")
        if windowsPlugin is not None:
            exiting = getattr(windowsPlugin, "_nvda_exit_speech_guard_active", None)
            if callable(exiting) and exiting():
                return False
            nativeSpeak = getattr(windowsPlugin, "_orig_speak", None)
            if callable(nativeSpeak):
                speak = nativeSpeak
        speak([label], priority=speech.Spri.NOW)
        try:
            braille.handler.message(label)
        except Exception:
            log.debugWarning("Lid orientation: braille message failed", exc_info=True)
        return True

    @script(
        description="Test lid and screen wake speech by announcing the current screen orientation.",
        category="Lid orientation",
        gesture="kb:NVDA+control+shift+o",
    )
    def script_testOrientation(self, gesture):
        # Receipt of this script confirms this NVDA instance handles user input.
        # Test the speech adapter directly, independently of power notifications.
        log.info("Lid orientation: manual speech test requested")
        if self._announce() is None:
            log.warning("Lid orientation: manual test could not get the screen orientation")

    def _reportOrientation(self, heightWidth):
        if not self._state.alive:
            return self._originalReport(heightWidth)
        self._state.readinessChanged()
        self._nativeGeneration += 1
        # WM_DISPLAYCHANGE can arrive before the lid message. Give the lid
        # message time to establish ownership of this one orientation report.
        core.callLater(650, self._finishNativeReport, self._nativeGeneration, heightWidth)

    def _finishNativeReport(self, generation, heightWidth):
        if not self._state.alive or generation != self._nativeGeneration:
            return
        width = heightWidth & 0xFFFF
        height = (heightWidth >> 16) & 0xFFFF
        if width <= 0 or height <= 0:
            return
        style = (
            _displayTracking.Orientation.LANDSCAPE if width > height
            else _displayTracking.Orientation.PORTRAIT
        )
        if self._state.suppressNative(style):
            # Keep NVDA's comparison baseline current even when the lid report
            # owns the speech. Real later rotations keep their normal reporting.
            _displayTracking._orientationState = _displayTracking.OrientationState(width, height, style)
            return
        self._originalReport(heightWidth)

    def event_gainFocus(self, obj, nextHandler):
        self._state.readinessChanged()
        nextHandler()

    def terminate(self):
        self._state.stop()
        self._nativeGeneration += 1
        try:
            secureDesktop.post_secureDesktopStateChange.unregister(self._desktopChanged)
            if _displayTracking.reportScreenOrientationChange is self._reportHook:
                _displayTracking.reportScreenOrientationChange = self._originalReport
            if self._window:
                self._window.close()
                self._window = None
        finally:
            super().terminate()
