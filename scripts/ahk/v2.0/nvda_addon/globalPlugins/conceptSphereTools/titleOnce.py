"""Alt+Tab Title Once: the isolated ConceptSphere duplicate-title feature.

The four parsing helpers below are extracted unchanged from the supplied
windows_ui_enhancements.py. The adapter observes NVDA's native announcements;
it does not reconstruct focus, move windows, or speak replacement content.
"""
from __future__ import annotations

import time

import api
import core
import globalPluginHandler
import inputCore
import speech
import winUser
from logHandler import log

POLL_MS = 12
RELEASE_GUARD_SECONDS = 1.5
MAX_HELD_SECONDS = 60.0
SWITCHER_CLASSES = frozenset({'xamlexplorerhostislandwindow', 'multitaskingviewframe', 'taskswitcherwnd'})

def _alt_tab_text_norm(text):
    return " ".join((text or "").casefold().split())


def _alt_tab_strip_selected_title_prefix(sequence, state):
    """Remove a repeated selected-window title from native post-release speech.

    The task switcher has already spoken ``state["title_text"]`` once. Native
    focus providers may then replay that exact title in several shapes:

    * ``<title>, window`` -- drop both title and the attached window role.
    * ``<title>`` -- drop the duplicate title-only utterance.
    * ``<title>, document`` -- drop only the title and preserve ``document``.

    Only an exact *leading* title token is removed. All remaining native strings
    and speech commands retain their original order; no descendant hierarchy is
    reconstructed or otherwise normalized.
    """
    title = _alt_tab_text_norm(state.get("title_text", ""))
    if not title:
        return list(sequence), False, False

    items = list(sequence)
    first_index = None
    for index, item in enumerate(items):
        if isinstance(item, str) and item.strip():
            first_index = index
            first_norm = _alt_tab_text_norm(item)
            break
    if first_index is None or first_norm != title:
        return items, False, False

    # Remove only the exact leading selected title. Preserve any speech commands
    # that preceded it, since they may establish language/prosody for the
    # remaining native announcement.
    del items[first_index]

    removed_window = False
    # If the next meaningful string is the role ``window``, it is part of the
    # duplicate title replay rather than focus content, so remove that too.
    for index in range(first_index, len(items)):
        item = items[index]
        if not isinstance(item, str) or not item.strip():
            continue
        if _alt_tab_text_norm(item) == "window":
            del items[index]
            removed_window = True
        break

    state["native_title_prefix_strip_count"] = int(
        state.get("native_title_prefix_strip_count", 0) or 0
    ) + 1
    return items, True, removed_window


def _normalized_gesture_keys(gesture):
    try:
        identifiers = getattr(gesture, "identifiers", ()) or ()
        if identifiers:
            key_part = str(identifiers[0]).casefold().rsplit(":", 1)[-1]
            key_part = key_part.replace("ctrl", "control").replace(" ", "")
            return frozenset(part for part in key_part.split("+") if part)
    except Exception:
        pass
    try:
        keys = {
            str(item).casefold().replace("ctrl", "control")
            for item in (getattr(gesture, "modifierNames", ()) or ())
        }
        main_key = (getattr(gesture, "mainKeyName", "") or "").casefold()
        if main_key:
            keys.add(main_key)
        return frozenset(keys)
    except Exception:
        return frozenset()


def _is_alt_tab_gesture(gesture):
    keys = _normalized_gesture_keys(gesture)
    return keys in {
        frozenset({"alt", "tab"}),
        frozenset({"alt", "shift", "tab"}),
    }


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    """Own only the bounded Alt+Tab duplicate-title transaction."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._enabled = True
        self._state = None
        self._generation = 0
        self._registrations = []
        self._cancel_hooks = []
        try:
            for extension, callback in (
                (inputCore.decide_executeGesture, self._record_gesture),
                (speech.pre_speech, self._observe_speech),
                (speech.filter_speechSequence, self._filter_speech),
            ):
                extension.register(callback)
                self._registrations.append((extension, callback))
            self._install_cancel_guard()
        except Exception:
            self.terminate()
            raise

    @staticmethod
    def _key_down(code):
        return bool(winUser.getAsyncKeyState(code) & 0x8000)

    @staticmethod
    def _foreground():
        hwnd = int(winUser.getForegroundWindow() or 0)
        if not hwnd:
            return 0, '', ''
        return hwnd, winUser.getClassName(hwnd).casefold(), winUser.getWindowText(hwnd).strip()

    def _clear(self):
        self._generation += 1
        self._state = None

    def _record_gesture(self, gesture, **kwargs):
        """Observe, then let NVDA/Windows handle every gesture normally."""
        if not self._enabled:
            return True
        try:
            keys = _normalized_gesture_keys(gesture)
            if _is_alt_tab_gesture(gesture):
                self._clear()
                hwnd, _class_name, _title = self._foreground()
                self._state = {'generation': self._generation, 'source_hwnd': hwnd,
                               'started_at': time.monotonic(), 'released_at': None,
                               'target_hwnd': 0, 'title_text': ''}
                core.callLater(POLL_MS, self._poll, self._generation)
            elif (not keys or not keys.issubset({'alt', 'leftalt', 'rightalt', 'shift', 'leftshift', 'rightshift'})
                  or self._state and self._state['released_at'] is not None and keys.intersection({'alt', 'leftalt', 'rightalt'})):
                self._clear()
        except Exception:
            self._clear()
            log.debugWarning('Alt+Tab Title Once input observer yielded to native handling', exc_info=True)
        return True

    def _current_state(self):
        state = self._state
        if not self._enabled or state is None:
            return None
        now = time.monotonic()
        if state['released_at'] is None:
            if self._key_down(0x12):
                if now - state['started_at'] > MAX_HELD_SECONDS:
                    self._clear()
                    return None
                return state
            state['released_at'] = now
        if now - state['released_at'] >= RELEASE_GUARD_SECONDS:
            self._clear()
            return None
        hwnd, class_name, title = self._foreground()
        if class_name in SWITCHER_CLASSES:
            if state['target_hwnd']:
                self._clear()
                return None
            return state
        if not hwnd:
            self._clear()
            return None
        if not state['title_text']:
            return state
        if _alt_tab_text_norm(title) != _alt_tab_text_norm(state['title_text']):
            self._clear()
            return None
        if state['target_hwnd'] and state['target_hwnd'] != hwnd:
            self._clear()
            return None
        state['target_hwnd'] = hwnd
        return state

    def _poll(self, generation):
        if not self._enabled or generation != self._generation:
            return
        try:
            state = self._current_state()
            if state is None:
                return
            delay = POLL_MS if state['released_at'] is None else int(
                max(1, (RELEASE_GUARD_SECONDS - (time.monotonic() - state['released_at'])) * 1000))
            core.callLater(delay, self._poll, generation)
        except Exception:
            self._clear()
            log.debugWarning('Alt+Tab Title Once timer yielded to native handling', exc_info=True)

    def _observe_speech(self, speechSequence, **kwargs):
        """Remember the selected title, or the first native title on a fast switch."""
        try:
            state = self._current_state()
            if state is None or state['released_at'] is not None and state['title_text']:
                return
            candidate = next((item.strip() for item in speechSequence if isinstance(item, str) and item.strip()), '')
            if not candidate or candidate.startswith('\x01'):
                return
            hwnd, class_name, title = self._foreground()
            if class_name in SWITCHER_CLASSES:
                focus = api.getFocusObject()
                hint = str(getattr(focus, 'name', '') or '')
                trusted = bool(hint and _alt_tab_text_norm(hint) == _alt_tab_text_norm(candidate))
            else:
                trusted = bool(hwnd and hwnd != state['source_hwnd']
                               and _alt_tab_text_norm(title) == _alt_tab_text_norm(candidate))
            if trusted:
                state['title_text'] = candidate
                if state['released_at'] is not None:
                    state['target_hwnd'] = hwnd
        except Exception:
            self._clear()
            log.debugWarning('Alt+Tab Title Once speech observer yielded to native handling', exc_info=True)

    def _filter_speech(self, speechSequence, **kwargs):
        """Drop only the extracted exact title prefix after the matching release."""
        try:
            state = self._current_state()
            if state is None or state['released_at'] is None or not state['target_hwnd']:
                return speechSequence
            remaining, stripped, _window = _alt_tab_strip_selected_title_prefix(speechSequence, state)
            if stripped:
                # Command-only output must not play a callback or tone for a
                # title which was just removed. Mixed native focus keeps all
                # original commands, languages, roles and ordering.
                return remaining if any(isinstance(item, str) and item.strip() for item in remaining) else []
        except Exception:
            self._clear()
            log.debugWarning('Alt+Tab Title Once filter yielded to native speech', exc_info=True)
        return speechSequence

    def _protect_title(self):
        state = self._current_state()
        if not state or not state['title_text']:
            return False
        # Ctrl and mouse buttons remain immediate, explicit interruption.
        if any(self._key_down(code) for code in (0x11, 0x01, 0x02, 0x04, 0x05, 0x06)):
            self._clear()
            return False
        hwnd, class_name, title = self._foreground()
        return bool(class_name in SWITCHER_CLASSES or hwnd and _alt_tab_text_norm(title) == _alt_tab_text_norm(state['title_text']))

    def _install_cancel_guard(self):
        """Keep the already-submitted title from being cut off by release churn."""
        modules = (speech, getattr(speech, 'speech', None))
        wrappers = {}
        for module in modules:
            if module is None or not hasattr(module, 'cancelSpeech'):
                continue
            previous = module.cancelSpeech
            wrapper = wrappers.get(id(previous))
            if wrapper is None:
                def wrapper(*args, _previous=previous, **kwargs):
                    if self._enabled:
                        try:
                            if self._protect_title():
                                return None
                        except Exception:
                            self._clear()
                    return _previous(*args, **kwargs)
                wrappers[id(previous)] = wrapper
            self._cancel_hooks.append((module, previous, wrapper))
            module.cancelSpeech = wrapper

    def terminate(self):
        self._enabled = False
        self._clear()
        for extension, callback in reversed(self._registrations):
            try:
                extension.unregister(callback)
            except Exception:
                log.debugWarning('Alt+Tab Title Once could not detach an observer', exc_info=True)
        self._registrations.clear()
        for module, previous, wrapper in reversed(self._cancel_hooks):
            if module.cancelSpeech is wrapper:
                module.cancelSpeech = previous
        self._cancel_hooks.clear()
        super().terminate()


