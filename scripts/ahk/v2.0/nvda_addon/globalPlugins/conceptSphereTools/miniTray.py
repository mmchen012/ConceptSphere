"""MiniTray-only speech adapter extracted from the ConceptSphere protocol.

The original monolithic plugin's packet formats, quiet-window limits, private
bridge identity, and temporary browser-mode guard are retained. MiniTray restore
announces the real window title only, with a bounded native-speech quiet period.
No general Alt+F4, desktop, startup,
application, window-title replacement, or background-event policy is installed.
"""

from collections import OrderedDict, deque
import ctypes
from ctypes import wintypes
import time

import api
import appModuleHandler
import config
import controlTypes
import core
import eventHandler
import inputCore
import speech
import textInfos
import winUser
from logHandler import log

from .protocol import parse_packet
from .titleOnce import _normalized_gesture_keys

BRIDGE_TITLE = "minitray focus bridge"
MINITRAY_PROCESSES = frozenset({"minitray", "autohotkey", "autohotkey32", "autohotkey64", "autohotkeyu64"})
MODE_KEYS = ("autoSayAllOnPageLoad", "autoPassThroughOnFocusChange", "autoPassThroughOnCaretMove")
RESTORE_FOCUS_MESSAGE = 0x8154
HIDE_ICON_MESSAGE = 0x8155


def _root(hwnd):
    hwnd = int(hwnd or 0)
    return int(winUser.getAncestor(hwnd, 2) or hwnd) if hwnd else 0


def _object_root(obj):
    return _root(getattr(obj, "windowHandle", 0)) if obj is not None else 0


def _pid(hwnd):
    if not hwnd:
        return 0
    value = wintypes.DWORD()
    function = ctypes.windll.user32.GetWindowThreadProcessId
    function.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    function.restype = wintypes.DWORD
    function(int(hwnd), ctypes.byref(value))
    return int(value.value)


def _is_window(hwnd):
    return bool(hwnd and winUser.isWindow(int(hwnd)))


def _foreground():
    return _root(winUser.getForegroundWindow())


def _title(hwnd):
    return str(winUser.getWindowText(hwnd) or "").strip() if hwnd else ""


def _minitray_window(hwnd):
    """Require both the AHK window class and its owning executable."""
    if not _is_window(hwnd):
        return False
    class_name = str(winUser.getClassName(hwnd) or "").casefold()
    if not class_name.startswith("autohotkey"):
        return False
    module = appModuleHandler.getAppModuleFromProcessID(_pid(hwnd))
    name = str(getattr(module, "appName", "") or "").casefold()
    return name.removesuffix(".exe") in MINITRAY_PROCESSES


def _bridge(hwnd):
    return bool(hwnd and _title(hwnd).casefold() == BRIDGE_TITLE and _minitray_window(hwnd))


def _post_message(hwnd, message, value=0):
    """Post callbacks only to MiniTray, using pointer-sized Windows types."""
    if not _minitray_window(hwnd):
        return False
    function = ctypes.windll.user32.PostMessageW
    function.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    function.restype = wintypes.BOOL
    return bool(function(int(hwnd), message, int(value), 0))


class MiniTraySupport:
    """Bounded MiniTray transactions; unrelated speech passes through intact."""

    def __init__(self):
        self.enabled = True
        self._registrations = []
        self._cancel_hooks = []
        self._timers = []
        self._quiet_until = 0.0
        self._menu_hwnd = 0
        self._menu_until = 0.0
        self._restore = None
        self._own_speech = 0
        self._queue = deque()
        self._active = None
        self._say_generation = 0
        self._cache = OrderedDict()
        self._modes = {}
        self._mode_values = {}
        self._initial_modifiers = set()
        try:
            for extension, callback in (
                (speech.filter_speechSequence, self._filter),
                (inputCore.decide_executeGesture, self._gesture),
            ):
                extension.register(callback)
                self._registrations.append((extension, callback))
            self._install_cancel_guard()
        except Exception:
            self.terminate()
            raise

    def _later(self, milliseconds, callback, *args):
        holder = []

        def run():
            if holder and holder[0] in self._timers:
                self._timers.remove(holder[0])
            if self.enabled:
                callback(*args)

        timer = core.callLater(max(0, int(milliseconds)), run)
        holder.append(timer)
        self._timers.append(timer)

    def _later_action(self, milliseconds, callback, *args):
        generation = self._say_generation

        def run():
            if generation == self._say_generation:
                callback(*args)

        self._later(milliseconds, run)

    @staticmethod
    def _key_down(code):
        return bool(winUser.getAsyncKeyState(code) & 0x8000)

    def _new_interrupt(self):
        self._initial_modifiers = {code for code in self._initial_modifiers if self._key_down(code)}
        return any(self._key_down(code) and code not in self._initial_modifiers for code in (0x11, 0x12, 1, 2, 4, 5, 6))

    def _install_cancel_guard(self):
        wrappers = {}
        for module in (speech, getattr(speech, "speech", None)):
            if module is None or not hasattr(module, "cancelSpeech"):
                continue
            previous = module.cancelSpeech
            wrapper = wrappers.get(id(previous))
            if wrapper is None:
                def wrapper(*args, _previous=previous, **kwargs):
                    if self.enabled:
                        try:
                            restore = self._restore
                            protected = self._active is not None or bool(
                                restore and restore["title_spoken"]
                                and self._target_active(restore["hwnd"], restore["pid"])
                            )
                            if protected:
                                if not self._new_interrupt():
                                    return None
                                self._clear_transient()
                                self._release_all_modes()
                        except Exception:
                            self._clear_transient()
                    return _previous(*args, **kwargs)
                wrappers[id(previous)] = wrapper
            self._cancel_hooks.append((module, previous, wrapper))
            module.cancelSpeech = wrapper

    def _cancel_native(self):
        # The saved function predates our own guard. Only MiniTray-owned speech
        # initiates cancellation; normal input still uses NVDA's native path.
        if self._cancel_hooks:
            self._cancel_hooks[0][1]()

    def _clear_transient(self):
        # AHK may already be waiting for one of these acknowledgments. User
        # interruption must not strand it on a focus bridge until its timeout.
        if self._active is not None:
            self._complete(self._active)
        for item in self._queue:
            self._complete(item)
        self._say_generation += 1
        self._queue.clear()
        self._active = None
        self._quiet_until = 0.0
        self._menu_hwnd = 0
        self._menu_until = 0.0
        self._restore = None
        self._initial_modifiers.clear()

    def _gesture(self, gesture, **kwargs):
        if not self.enabled:
            return True
        keys = _normalized_gesture_keys(gesture)
        # An initial shortcut's trailing Shift is not a second command. Alt
        # and Ctrl pressed again remain explicit speech interruption requests.
        if keys and keys.issubset({"shift", "leftshift", "rightshift"}):
            return True
        self._clear_transient()
        self._release_all_modes()
        return True

    def suppress_bridge_event(self, obj):
        if not self.enabled:
            return False
        try:
            return _bridge(_object_root(obj))
        except Exception:
            return False

    def _bridge_speech(self):
        # Unlike a global one-second 'edit/blank' blacklist, these identity
        # checks allow the next real application's edit/blank speech immediately.
        return _bridge(_foreground()) or _bridge(_object_root(api.getFocusObject()))

    def _filter(self, speechSequence, **kwargs):
        if not self.enabled or self._own_speech:
            return speechSequence
        sequence = list(speechSequence)
        private = False
        ordinary = []
        for item in sequence:
            packet = parse_packet(item)
            if packet is None:
                ordinary.append(item)
                continue
            private = True
            try:
                if packet.valid:
                    self._dispatch(packet)
                else:
                    log.debugWarning("Concept Sphere Tools consumed an invalid MiniTray packet")
            except Exception:
                # A failed handler must never turn private transport into speech.
                log.exception("Concept Sphere Tools could not handle MiniTray %s", packet.command)
                self._clear_transient()
                self._release_all_modes()
        if private:
            return ordinary if any(isinstance(item, str) and item.strip() for item in ordinary) else []
        try:
            if self._bridge_speech():
                return []
            if self._restore is not None:
                return self._native_restore_speech(sequence)
            now = time.monotonic()
            if now < self._quiet_until:
                return []
            if now < self._menu_until and self._menu_hwnd == _foreground() and _minitray_window(self._menu_hwnd):
                return []
        except Exception:
            self._clear_transient()
            self._release_all_modes()
            log.debugWarning("Concept Sphere Tools yielded ordinary speech to NVDA", exc_info=True)
        return speechSequence

    def _dispatch(self, packet):
        command, numbers, text = packet.command, packet.numbers, packet.text
        if command in {"QUIET", "QUIETSAFE"}:
            milliseconds = numbers[0]
            if milliseconds:
                self._quiet_until = max(self._quiet_until, time.monotonic() + milliseconds / 1000)
            elif self._active is None and not self._queue:
                self._quiet_until = 0.0
            if command == "QUIETSAFE" and self._active is None and not self._queue:
                self._cancel_native()
        elif command == "NAV":
            self._clear_transient()
            self._cancel_native()
        elif command == "MODEGUARD":
            self._mode_guard(*numbers)
        elif command == "SAVEFOCUS":
            self._save_focus(*numbers)
        elif command == "RESTORESAVEDFOCUS":
            self._later_action(80, self._restore_focus, *numbers)
        elif command == "REPORTLINE":
            self._later_action(100, self._report_line, *numbers)
        elif command == "NATIVERESTORE":
            self._arm_restore(*numbers, text)
        elif command == "RESTOREFINAL":
            _tail, hwnd, pid = numbers
            title = _title(hwnd)
            prefix = text.strip()
            if title and prefix.casefold().endswith(title.casefold()):
                prefix = prefix[:-len(title)].rstrip(" .,:;-")
            self._arm_restore(hwnd, pid, prefix)
        elif command == "MENU":
            self._clear_transient()
            hwnd = _foreground()
            if not _minitray_window(hwnd):
                return
            self._menu_hwnd = hwnd
            self._menu_until = time.monotonic() + max(1000, numbers[0]) / 1000
            if not text.strip():
                text = str(getattr(api.getFocusObject(), "name", "") or "").strip()
            self._enqueue(text, tail=numbers[0], cancel=True)
        elif command == "CLOSEMENU":
            self._menu_until = 0.0
            self._enqueue(text)
        elif command == "CLOSETRAY":
            self._menu_until = 0.0
            hwnd, remove = numbers
            self._enqueue(text, post=(hwnd, HIDE_ICON_MESSAGE, 0) if remove else None)
        elif command == "HIDEFINAL":
            self._enqueue(text, tail=numbers[0], delay=120)
        elif command == "HIDEFOCUS":
            tail, hwnd, pid = numbers
            self._enqueue(text, tail=tail, target=(hwnd, pid))
        elif command == "FINALFOCUS":
            hwnd, token = numbers
            self._enqueue(text, post=(hwnd, RESTORE_FOCUS_MESSAGE, token))
        elif command == "FINAL":
            self._enqueue(text)

    def _target_active(self, hwnd, pid):
        return bool(hwnd and pid and _is_window(hwnd) and _foreground() == _root(hwnd) and _pid(hwnd) == pid)

    def _arm_restore(self, hwnd, pid, prefix):
        self._clear_transient()
        if not hwnd or not pid or not _is_window(hwnd) or _pid(hwnd) != pid:
            return
        self._restore = {
            "hwnd": _root(hwnd), "pid": pid, "prefix": prefix.strip(),
            "title_text": _title(hwnd), "title_spoken": False,
            "target_seen": False,
            "deadline": time.monotonic() + 1.5,
        }
        state = self._restore
        self._initial_modifiers = {code for code in (0x11, 0x12) if self._key_down(code)}
        self._later(25, self._poll_modifiers, self._say_generation)
        self._later(180, self._restore_title_fallback, state)
        self._later(1500, self._expire_restore, state)

    def _expire_restore(self, state):
        if self._restore is state:
            self._restore = None

    def _restore_title_fallback(self, state):
        if self._restore is not state or state["title_spoken"]:
            return
        if time.monotonic() >= state["deadline"]:
            self._expire_restore(state)
            return
        if not _is_window(state["hwnd"]) or _pid(state["hwnd"]) != state["pid"]:
            self._expire_restore(state)
            return
        if not self._target_active(state["hwnd"], state["pid"]):
            self._later(40, self._restore_title_fallback, state)
            return
        state["target_seen"] = True
        sequence = self._restore_title_sequence(state)
        if sequence:
            self._speak(sequence)

    @staticmethod
    def _restore_title_sequence(state):
        # Read the live Win32 caption. A focused browser control or a privacy
        # status notification is never used as a substitute for the title.
        state["title_text"] = _title(state["hwnd"])
        state["title_spoken"] = True
        return [value for value in (state["prefix"], state["title_text"]) if value]

    def _native_restore_speech(self, sequence):
        state = self._restore
        if time.monotonic() >= state["deadline"]:
            self._restore = None
            return sequence
        if not self._target_active(state["hwnd"], state["pid"]):
            if state["target_seen"]:
                self._restore = None
            return sequence
        state["target_seen"] = True
        if not any(isinstance(item, str) and item.strip() for item in sequence):
            return sequence
        # The previous adapter forwarded native descendants/status messages
        # after the title. Keep only our caption during this restore window,
        # including a status packet that arrives before the native title.
        # The 1.5 s deadline, focus departure, or a new key ends this policy.
        if not state["title_spoken"]:
            return self._restore_title_sequence(state)
        return []

    def _enqueue(self, text, tail=350, delay=0, target=None, post=None, cancel=False):
        item = {"text": text, "tail": min(1500, max(0, tail)), "target": target, "post": post, "cancel": cancel}
        if len(self._queue) >= 32:
            self._complete(self._queue.popleft())
        self._queue.append(item)
        if self._active is None and len(self._queue) == 1:
            self._later(delay, self._pump, self._say_generation)

    def _speak(self, sequence):
        self._own_speech += 1
        try:
            speech.speak(sequence)
        finally:
            self._own_speech -= 1

    def _native_focus_sequence(self, hwnd, pid):
        if not self._target_active(hwnd, pid):
            return []
        obj = api.getFocusObject()
        if _object_root(obj) != _root(hwnd):
            return []
        reason = controlTypes.OutputReason.FOCUS
        return list(speech.getObjectSpeech(obj, reason=reason))

    def _pump(self, generation):
        if generation != self._say_generation or self._active is not None or not self._queue:
            return
        item = self._queue.popleft()
        sequence = [item["text"]] if item["text"] else []
        if item["target"]:
            try:
                sequence.extend(self._native_focus_sequence(*item["target"]))
            except Exception:
                log.debugWarning("MiniTray exposed-window focus was unavailable", exc_info=True)
        if item["cancel"]:
            self._cancel_native()
        text = " ".join(value for value in sequence if isinstance(value, str))
        # As in the supplied dual-SAPI-aware implementation, queue progress has
        # a timer fallback and does not depend on synth CallbackCommand support.
        duration = min(9000, max(700, len(text) * 32 + len(text.split()) * 100)) if text else 1
        self._active = item
        self._initial_modifiers = {code for code in (0x11, 0x12) if self._key_down(code)}
        self._quiet_until = max(self._quiet_until, time.monotonic() + (duration + item["tail"]) / 1000)
        try:
            if sequence:
                self._speak(sequence)
        except Exception:
            self._active = None
            self._quiet_until = 0.0
            log.exception("MiniTray result could not be spoken")
            self._complete(item)
            if self._queue:
                self._later(100, self._pump, generation)
            return
        self._later(duration, self._finish_result, generation, item)
        self._later(25, self._poll_modifiers, generation)

    def _poll_modifiers(self, generation):
        if generation != self._say_generation or self._active is None and self._restore is None:
            return
        self._initial_modifiers = {code for code in self._initial_modifiers if self._key_down(code)}
        self._later(25, self._poll_modifiers, generation)

    def _finish_result(self, generation, item):
        if generation != self._say_generation or self._active is not item:
            return
        self._active = None
        self._complete(item)
        if self._queue:
            self._later(100, self._pump, generation)

    @staticmethod
    def _complete(item):
        post = item.get("post")
        if post:
            item["post"] = None
            try:
                _post_message(*post)
            except Exception:
                log.exception("MiniTray completion callback failed")

    def _mode_guard(self, token, timeout):
        if not token:
            return
        if not timeout:
            self._release_mode(token)
            return
        self._release_mode(token)
        section = config.conf["virtualBuffers"]
        acquired = []
        stamp = object()
        self._modes[token] = (stamp, acquired)
        try:
            for key in MODE_KEYS:
                identity = (id(section), key)
                entry = self._mode_values.get(identity)
                if entry is None:
                    entry = [section, key, section[key], 0]
                    self._mode_values[identity] = entry
                entry[3] += 1
                acquired.append(identity)
                section[key] = False
            try:
                from speech import sayAll
                if sayAll.SayAllHandler.isRunning():
                    sayAll.SayAllHandler.stop()
            except (ImportError, AttributeError):
                pass
        except Exception:
            self._release_mode(token)
            raise
        self._later(timeout, self._release_mode, token, stamp)

    def _release_mode(self, token, stamp=None):
        value = self._modes.get(token)
        if value is None or stamp is not None and value[0] is not stamp:
            return
        self._modes.pop(token)
        for identity in reversed(value[1]):
            entry = self._mode_values[identity]
            entry[3] -= 1
            if entry[3] <= 0:
                self._mode_values.pop(identity)
                section, key, original, _count = entry
                # Respect a manual change made while the bounded guard ran.
                if section[key] is False:
                    section[key] = original

    def _release_all_modes(self):
        for token in tuple(self._modes):
            try:
                self._release_mode(token)
            except Exception:
                log.exception("MiniTray browser-mode cleanup failed")

    def _save_focus(self, hwnd, pid):
        obj = api.getFocusObject()
        if not self._target_active(hwnd, pid) or _object_root(obj) != _root(hwnd):
            return
        key = (hwnd, pid)
        self._cache[key] = obj
        self._cache.move_to_end(key)
        while len(self._cache) > 64:
            self._cache.popitem(last=False)

    def _restore_focus(self, hwnd, pid):
        if not self._target_active(hwnd, pid):
            return
        obj = api.getFocusObject()
        if _object_root(obj) != _root(hwnd):
            obj = self._cache.get((hwnd, pid))
        if obj is not None and _object_root(obj) == _root(hwnd) and _is_window(getattr(obj, "windowHandle", 0)):
            self._quiet_until = 0.0
            eventHandler.executeEvent("gainFocus", obj)

    def _report_line(self, hwnd, pid):
        if not self._target_active(hwnd, pid):
            return
        obj = api.getFocusObject()
        if _object_root(obj) != _root(hwnd):
            return
        try:
            info = obj.makeTextInfo(textInfos.POSITION_CARET)
            info.expand(textInfos.UNIT_LINE)
            self._quiet_until = 0.0
            self._own_speech += 1
            try:
                speech.speakTextInfo(info, reason=controlTypes.OutputReason.CARET)
            finally:
                self._own_speech -= 1
        except (NotImplementedError, RuntimeError):
            return

    def terminate(self):
        self.enabled = False
        self._clear_transient()
        self._release_all_modes()
        for timer in self._timers:
            try:
                timer.Stop()
            except (AttributeError, RuntimeError):
                pass
        self._timers.clear()
        for extension, callback in reversed(self._registrations):
            try:
                extension.unregister(callback)
            except Exception:
                log.debugWarning("Concept Sphere Tools could not detach MiniTray observer", exc_info=True)
        self._registrations.clear()
        for module, previous, wrapper in reversed(self._cancel_hooks):
            if module.cancelSpeech is wrapper:
                module.cancelSpeech = previous
        self._cancel_hooks.clear()
        self._cache.clear()
