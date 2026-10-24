# -*- coding: UTF-8 -*-
"""Microsoft Edge app module additions for ConceptSphere Tools.

Keeps Edge-specific speech and focus-provider cleanup out of the global plugin.
This module extends NVDA's built-in Microsoft Edge app module, normalizes
foreground focus candidates, suppresses rapid exact duplicate download
announcements, and preserves Download-button activation speech.
"""

import time

import api
import controlTypes
import speech
import winUser
from logHandler import log
from speech.priorities import Spri

try:
    from nvdaBuiltin.appModules.msedge import AppModule as BaseAppModule
except ImportError:
    # Defensive fallback for NVDA builds where Edge reuses Chromium's module.
    import appModuleHandler

    BaseAppModule = appModuleHandler.AppModule


BUILD = "2026.08.15-edge-transaction-native-focus-v6"
DOWNLOAD_DUPLICATE_WINDOW_MS = 500
DOWNLOAD_BUTTON_CONTEXT_MS = 5000
DOWNLOAD_ACTIVATION_CANCEL_GUARD_MS = 900
DOWNLOAD_ACTIVATION_STATUS_WINDOW_MS = 2500

# Edge/Chromium focus normalization lives here rather than in the global Windows
# focus transaction plugin.  The global plugin owns only transaction timing; this
# module decides which Edge accessibility presentation is the useful destination.
EDGE_FOCUS_SESSION_GAP_MS = 500
EDGE_FOCUS_STRUCTURAL_SETTLE_MS = 130
EDGE_FOCUS_CANDIDATE_MAX_AGE_MS = 3000


def _root_hwnd(obj):
    if obj is None:
        return 0
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        hwnd = 0
    if not hwnd:
        return 0
    try:
        ga_root = getattr(winUser, "GA_ROOT", 2)
        root = int(winUser.getAncestor(hwnd, ga_root) or 0)
        if root:
            return root
    except Exception:
        pass
    return hwnd


def _window_title(hwnd):
    try:
        return _normalize_text(winUser.getWindowText(int(hwnd or 0)))
    except Exception:
        return ""


def _role_values(*names):
    role_enum = getattr(controlTypes, "Role", None)
    if role_enum is None:
        return set()
    result = set()
    for name in names:
        value = getattr(role_enum, name, None)
        if value is not None:
            result.add(value)
    return result


_EDGE_STRUCTURAL_ROLES = _role_values(
    "DOCUMENT", "LANDMARK", "FORM", "REGION", "SECTION", "GROUPING",
    "PANE", "WINDOW", "APPLICATION", "ARTICLE",
)
_EDGE_INTERACTIVE_ROLES = _role_values(
    "BUTTON", "LINK", "EDITABLETEXT", "EDIT", "CHECKBOX", "CHECK_BOX",
    "RADIOBUTTON", "RADIO_BUTTON", "COMBOBOX", "COMBO_BOX", "MENUITEM",
    "MENU_ITEM", "LISTITEM", "LIST_ITEM", "TREEVIEWITEM", "TREE_VIEW_ITEM",
    "TAB", "SLIDER", "SPINBUTTON", "TOGGLEBUTTON",
)

# v6 deliberately does not derive a "browse-caret object" from the navigator
# object. NVDA's navigator object is an independent review concept and may point
# at a Chromium/CodeMirror container rather than the virtual-buffer caret. During
# restoration transactions we trust NVDA's captured native speech instead.

_EDGE_ROLE_LABELS = {
    "BUTTON": "button",
    "LINK": "link",
    "EDITABLETEXT": "edit",
    "EDIT": "edit",
    "CHECKBOX": "check box",
    "CHECK_BOX": "check box",
    "RADIOBUTTON": "radio button",
    "RADIO_BUTTON": "radio button",
    "COMBOBOX": "combo box",
    "COMBO_BOX": "combo box",
    "MENUITEM": "menu item",
    "MENU_ITEM": "menu item",
    "LISTITEM": "list item",
    "LIST_ITEM": "list item",
    "TREEVIEWITEM": "tree view item",
    "TREE_VIEW_ITEM": "tree view item",
    "TAB": "tab",
    "SLIDER": "slider",
    "SPINBUTTON": "spin button",
    "TOGGLEBUTTON": "toggle button",
    "DOCUMENT": "document",
    "LANDMARK": "landmark",
    "FORM": "form",
    "REGION": "region",
    "SECTION": "section",
    "GROUPING": "grouping",
    "PANE": "pane",
    "WINDOW": "window",
    "ARTICLE": "article",
}

_EDGE_NATIVE_LEAF_ROLE_WORDS = {
    "button", "link", "edit", "editable text", "check box", "checkbox",
    "radio button", "combo box", "menu item", "list item", "tree view item",
    "tab", "slider", "spin button", "toggle button",
}
_EDGE_NATIVE_META_WORDS = {
    "clickable", "same page", "visited", "unvisited", "main landmark",
    "landmark", "region", "document", "window", "pane", "section", "grouping",
    "read only", "multi line", "single line", "selected", "not selected",
}


def _role_label(obj):
    try:
        role = getattr(obj, "role", None)
    except Exception:
        role = None
    role_enum = getattr(controlTypes, "Role", None)
    if role_enum is not None:
        for enum_name, label in _EDGE_ROLE_LABELS.items():
            if getattr(role_enum, enum_name, None) == role:
                return label
    return ""


def _is_structural_focus(obj):
    try:
        return getattr(obj, "role", None) in _EDGE_STRUCTURAL_ROLES
    except Exception:
        return False


def _is_interactive_focus(obj):
    try:
        return getattr(obj, "role", None) in _EDGE_INTERACTIVE_ROLES
    except Exception:
        return False


_EDGE_EDIT_ROLES = _role_values("EDITABLETEXT", "EDIT")


def _has_state(obj, state_name):
    try:
        state_enum = getattr(controlTypes, "State", None)
        state = getattr(state_enum, state_name, None) if state_enum is not None else None
        if state is None:
            return False
        return state in (getattr(obj, "states", set()) or set())
    except Exception:
        return False


def _is_readonly_nonfocusable_edit(obj):
    """True for browse-only editor containers such as ChatGPT's CodeMirror block.

    Chromium exposes the code block container as EDITABLETEXT because it carries
    ``role=textbox``, even though NVDA reports READONLY, non-focusable, and not
    focused.  It is a structural text container in browse mode, not the user's
    active edit control, so it must never outrank the native virtual-caret text.
    """
    if obj is None:
        return False
    try:
        if getattr(obj, "role", None) not in _EDGE_EDIT_ROLES:
            return False
    except Exception:
        return False

    readonly = _has_state(obj, "READONLY")
    try:
        focusable = bool(getattr(obj, "isFocusable", False))
    except Exception:
        focusable = _has_state(obj, "FOCUSABLE")
    try:
        focused = bool(getattr(obj, "hasFocus", False))
    except Exception:
        focused = _has_state(obj, "FOCUSED")
    return bool(readonly and not focusable and not focused)


def _same_root(obj, root_hwnd):
    try:
        return bool(obj is not None and int(_root_hwnd(obj) or 0) == int(root_hwnd or 0))
    except Exception:
        return False


def _browse_mode_active(root_hwnd=0, obj=None):
    """Return True when the focused Edge document is in NVDA browse mode.

    This intentionally never calls ``api.getNavigatorObject()``. The navigator
    object is an independent review concept, not the virtual-buffer caret.
    """
    candidates = []
    if obj is not None:
        candidates.append(obj)
    try:
        focus = api.getFocusObject()
    except Exception:
        focus = None
    if focus is not None and focus not in candidates:
        candidates.append(focus)

    root_hwnd = int(root_hwnd or 0)
    for candidate in candidates:
        if root_hwnd and not _same_root(candidate, root_hwnd):
            continue
        try:
            interceptor = getattr(candidate, "treeInterceptor", None)
        except Exception:
            interceptor = None
        if interceptor is None:
            continue
        try:
            if not bool(getattr(interceptor, "passThrough", False)):
                return True
        except Exception:
            continue
    return False


def _looks_like_url(text):
    folded = _normalize_text(text).casefold()
    return folded.startswith("http://") or folded.startswith("https://")


def _clean_focus_strings(sequence, title=""):
    title_folded = _normalize_text(title).casefold()
    result = []
    for value in _sequence_strings(sequence):
        folded = value.casefold()
        if title_folded and folded == title_folded:
            continue
        if _looks_like_url(value):
            continue
        result.append(value)
    return result


def _object_leaf_sequence(obj):
    if obj is None or not _is_interactive_focus(obj):
        return []
    try:
        name = _normalize_text(getattr(obj, "name", ""))
    except Exception:
        name = ""
    role = _role_label(obj)
    if name and role:
        return [name, role]
    if name:
        return [name]
    if role:
        return [role]
    return []


def _native_semantic_leaf(sequence, title=""):
    strings = _clean_focus_strings(sequence, title)
    if not strings:
        return []
    lowered = [value.casefold() for value in strings]
    role_index = -1
    role_word = ""
    for index, value in enumerate(lowered):
        if value in _EDGE_NATIVE_LEAF_ROLE_WORDS:
            role_index = index
            role_word = value
    if role_index < 0:
        return []

    # Buttons and links are the most common browse/focus leaves during restore.
    # Normalize them to one stable ``name, role`` form regardless of whether
    # Chromium emitted the role before or after the accessible name.
    if role_word in {"button", "link"}:
        label = ""
        for value in strings[role_index + 1:]:
            if value.casefold() not in _EDGE_NATIVE_META_WORDS:
                label = value
                break
        if not label:
            for value in reversed(strings[:role_index]):
                if value.casefold() not in _EDGE_NATIVE_META_WORDS:
                    label = value
                    break
        if label:
            return [label, role_word]

    # For edits and less common controls, preserve NVDA's native ordering while
    # still removing the repeated window title and document URL.
    return strings


def _native_browse_text_leaf(sequence, title=""):
    """Preserve native text-only virtual-caret speech in browse mode.

    The previous normalizer accepted only role-bearing leaves. That discarded
    code tokens such as ``Move-Item`` and then replaced them with the navigator
    object's read-only CodeMirror container name (``Edit code``). Text-only
    browse speech is already NVDA's best description of the user's reading
    position, so keep it when it is short, non-structural, and not a URL.
    """
    strings = _clean_focus_strings(sequence, title)
    if not strings:
        return []
    lowered = [value.casefold() for value in strings]
    if any(
        value in _EDGE_NATIVE_LEAF_ROLE_WORDS or value in _EDGE_NATIVE_META_WORDS
        for value in lowered
    ):
        return []
    if any(_looks_like_url(value) for value in strings):
        return []
    if sum(len(value) for value in strings) > 800:
        return []
    return strings


def _structural_fallback_sequence(obj):
    label = _role_label(obj)
    if label in {"window", ""}:
        label = "document" if _is_structural_focus(obj) else ""
    return [label] if label else []

_lastDownloadAnnouncement = None
_lastDownloadAnnouncementAt = 0.0


def _normalize_text(text):
    if text is None:
        return ""
    try:
        text = str(text)
    except Exception:
        return ""
    return " ".join(text.split()).strip()


def _sequence_strings(sequence):
    result = []
    for item in sequence or ():
        if not isinstance(item, str):
            continue
        text = _normalize_text(item)
        if text:
            result.append(text)
    return result


def _sequence_text(sequence):
    return " ".join(_sequence_strings(sequence)).strip()


def _is_edge_download_status(text):
    folded = _normalize_text(text).casefold()
    return bool(
        folded == "starting download"
        or folded.startswith("downloading,")
        or folded.startswith("downloads completed.")
    )


def _sequence_is_download_status(sequence):
    parts = _sequence_strings(sequence)
    for part in parts:
        if _is_edge_download_status(part):
            return True
    combined = " ".join(parts)
    folded = combined.casefold()
    return bool(
        folded.endswith("starting download")
        or folded.startswith("downloading,")
        or folded.startswith("downloads completed.")
    )


def _sequence_is_starting_download(sequence):
    return any(
        part.casefold() == "starting download"
        for part in _sequence_strings(sequence)
    )


def _sequence_has_button_role(sequence):
    return any(
        part.casefold() == "button"
        for part in _sequence_strings(sequence)
    )


def _sequence_is_download_button(sequence):
    if _sequence_is_download_status(sequence) or not _sequence_has_button_role(sequence):
        return False
    for part in _sequence_strings(sequence):
        folded = part.casefold()
        # Match singular "Download" labels, but not the browser's plural
        # "Downloads" toolbar/status wording.
        if folded == "download" or folded.startswith("download "):
            return True
    return False


def _normalized_gesture_keys(gesture):
    """Return a keyboard key set without querying accessibility objects."""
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


def _is_plain_activation_gesture(gesture):
    return _normalized_gesture_keys(gesture) in {
        frozenset({"space"}),
        frozenset({"enter"}),
        frozenset({"numpadenter"}),
    }


def _object_announcement_text(obj):
    """Return the small amount of text needed for a live-region duplicate key."""
    parts = []
    for attr in ("name", "value"):
        try:
            value = getattr(obj, attr, None)
        except Exception:
            value = None
        value = _normalize_text(value)
        if value and value not in parts:
            parts.append(value)
    return " ".join(parts).strip()


class AppModule(BaseAppModule):
    """Preserve NVDA's native Edge support and serialize download speech."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._downloadButtonSpeech = []
        self._downloadButtonSpeechAt = 0.0
        self._downloadButtonSpeechInterrupted = False
        self._downloadActivationGuardUntil = 0.0
        self._downloadActivationStatusUntil = 0.0
        self._replayingDownloadSpeech = False
        self._focusNormalizeSerial = 0
        self._focusNormalizeState = None
        log.info("msedge appModule loaded - build=%s", BUILD)

    def conceptSphereOwnsFocusNormalization(self):
        """Opt in only as a provider for explicit focus-restoration transactions."""
        return True

    def _focusNormalizationStateFor(self, obj=None, target_hwnd=0):
        now = time.monotonic()
        root = int(target_hwnd or _root_hwnd(obj) or 0)
        if not root:
            return None
        title = _window_title(root)
        browse_mode = bool(_browse_mode_active(root, obj=obj))
        state = self._focusNormalizeState
        stale = bool(
            state is None
            or int(state.get("hwnd", 0) or 0) != root
            or state.get("title", "") != title
            or bool(state.get("browse_mode", False)) != browse_mode
            or (now - float(state.get("last_seen", 0.0) or 0.0)) * 1000.0
                > EDGE_FOCUS_SESSION_GAP_MS
        )
        if stale:
            self._focusNormalizeSerial += 1
            state = {
                "token": self._focusNormalizeSerial,
                "hwnd": root,
                "title": title,
                "browse_mode": browse_mode,
                "started_at": now,
                "last_seen": now,
                "best_sequence": [],
                "best_score": -1,
                "best_obj": obj,
                "best_source": "",
                "structural_sequence": [],
                "structural_obj": obj,
                "structural_at": 0.0,
            }
            self._focusNormalizeState = state
            log.info(
                "msedge: started focus-normalization session: token=%s hwnd=%s title=%r browseMode=%s",
                state["token"], root, title, browse_mode,
            )
        else:
            state["last_seen"] = now
        return state

    def _recordFocusCandidate(self, state, obj, sequence, score, source):
        if state is None or not sequence:
            return
        if int(score) < int(state.get("best_score", -1) or -1):
            return
        state["best_sequence"] = list(sequence)
        state["best_score"] = int(score)
        state["best_obj"] = obj
        state["best_source"] = source
        state["last_seen"] = time.monotonic()
        log.info(
            "msedge: focus candidate updated: token=%s score=%s source=%s speech=%r",
            state.get("token"), score, source, list(sequence),
        )

    def _focusResolutionResult(self, state):
        if state is None:
            return None
        now = time.monotonic()
        best = list(state.get("best_sequence") or [])
        if best:
            return {
                "token": int(state.get("token", 0) or 0),
                "leaf_sequence": best,
                "context_sequence": [],
                "obj": state.get("best_obj"),
                "source": state.get("best_source", "Edge normalized focus"),
            }

        structural = list(state.get("structural_sequence") or [])
        structural_at = float(state.get("structural_at", 0.0) or 0.0)
        if structural and structural_at:
            age_ms = max(0, int((now - structural_at) * 1000.0))
            if age_ms >= EDGE_FOCUS_STRUCTURAL_SETTLE_MS:
                return {
                    "token": int(state.get("token", 0) or 0),
                    "leaf_sequence": structural,
                    "context_sequence": [],
                    "obj": state.get("structural_obj"),
                    "source": "Edge settled structural fallback",
                }
            return {
                "token": int(state.get("token", 0) or 0),
                "poll_ms": max(1, EDGE_FOCUS_STRUCTURAL_SETTLE_MS - age_ms),
            }
        return None

    def conceptSphereObserveFocusEvent(self, obj, source="gainFocus"):
        """Offer only real system-focus objects during a restoration transaction.

        Ordinary Edge browsing is never normalized here. The global plugin calls
        this hook only while startup/Alt+Tab/window-focus restoration is active.
        In browse mode, system focus is a lower-confidence fallback because NVDA's
        native virtual-buffer speech may describe a different leaf.
        """
        state = self._focusNormalizationStateFor(obj=obj)
        if state is None:
            return None

        browse_mode = bool(state.get("browse_mode", False))
        if _is_interactive_focus(obj) and not (
            browse_mode and _is_readonly_nonfocusable_edit(obj)
        ):
            self._recordFocusCandidate(
                state, obj, _object_leaf_sequence(obj),
                800 if browse_mode else 1100,
                "%s system-focus object" % source,
            )
        elif _is_structural_focus(obj):
            fallback = _structural_fallback_sequence(obj)
            if fallback:
                state["structural_sequence"] = fallback
                state["structural_obj"] = obj
                state["structural_at"] = time.monotonic()
                log.info(
                    "msedge: deferred structural focus candidate: token=%s holdMs=%s speech=%r",
                    state.get("token"), EDGE_FOCUS_STRUCTURAL_SETTLE_MS, fallback,
                )
        elif browse_mode and _is_readonly_nonfocusable_edit(obj):
            log.info(
                "msedge: ignored browse-mode read-only system-focus container: name=%r",
                _normalize_text(getattr(obj, "name", "")),
            )
        return self._focusResolutionResult(state)

    def conceptSphereObserveFocusSpeech(self, obj, sequence, source="speech"):
        """Rank only NVDA native speech captured during focus restoration.

        v4/v5 incorrectly queried ``api.getNavigatorObject()`` and treated that
        review object as the browse caret. v6 never does that. In browse mode,
        NVDA's captured native speech is authoritative; text-only speech is valid
        and role-bearing native leaves outrank unrelated system focus.
        """
        state = self._focusNormalizationStateFor(obj=obj)
        if state is None:
            return None

        title = state.get("title", "")
        browse_mode = bool(state.get("browse_mode", False))
        semantic = _native_semantic_leaf(sequence, title)
        semantic_recorded = False
        if semantic:
            reject_readonly_edit = bool(
                browse_mode
                and _is_readonly_nonfocusable_edit(obj)
                and any(part.casefold() in {"edit", "editable text"} for part in semantic)
            )
            if not reject_readonly_edit:
                self._recordFocusCandidate(
                    state, obj, semantic,
                    1250 if browse_mode else 1150,
                    "%s native semantic leaf" % source,
                )
                semantic_recorded = True
            else:
                log.info(
                    "msedge: ignored native browse speech for read-only edit container: speech=%r",
                    list(semantic),
                )

        if browse_mode and not semantic_recorded:
            browse_text = _native_browse_text_leaf(sequence, title)
            if browse_text:
                self._recordFocusCandidate(
                    state, obj, browse_text, 1230,
                    "%s native browse text leaf" % source,
                )

        if (
            not state.get("best_sequence")
            and _is_structural_focus(obj)
            and not state.get("structural_sequence")
        ):
            fallback = _structural_fallback_sequence(obj)
            if fallback:
                state["structural_sequence"] = fallback
                state["structural_obj"] = obj
                state["structural_at"] = time.monotonic()
        return self._focusResolutionResult(state)

    def conceptSphereGetFocusCandidate(self, target_hwnd=0, token=0):
        """Return the best settled candidate for the current Edge focus session."""
        state = self._focusNormalizeState
        if state is None:
            return None
        if target_hwnd and int(state.get("hwnd", 0) or 0) != int(target_hwnd):
            return None
        if token and int(state.get("token", 0) or 0) != int(token):
            return None
        age_ms = (time.monotonic() - float(state.get("last_seen", 0.0) or 0.0)) * 1000.0
        if age_ms > EDGE_FOCUS_CANDIDATE_MAX_AGE_MS:
            return None
        return self._focusResolutionResult(state)

    def _freshDownloadButtonContext(self):
        if not self._downloadButtonSpeech:
            return False
        age_ms = (time.monotonic() - self._downloadButtonSpeechAt) * 1000.0
        return 0.0 <= age_ms <= DOWNLOAD_BUTTON_CONTEXT_MS

    def conceptSphereObserveInputGesture(self, gesture):
        """Arm a one-shot Download activation guard without COM/UIA queries."""
        if not _is_plain_activation_gesture(gesture):
            return False
        if not self._freshDownloadButtonContext():
            return False

        now = time.monotonic()
        self._downloadActivationGuardUntil = (
            now + DOWNLOAD_ACTIVATION_CANCEL_GUARD_MS / 1000.0
        )
        self._downloadActivationStatusUntil = (
            now + DOWNLOAD_ACTIVATION_STATUS_WINDOW_MS / 1000.0
        )
        log.info(
            "msedge: armed Download activation speech guard: keys=%r "
            "cancelGuardMs=%s statusWindowMs=%s cachedButton=%r interrupted=%s",
            sorted(_normalized_gesture_keys(gesture)),
            DOWNLOAD_ACTIVATION_CANCEL_GUARD_MS,
            DOWNLOAD_ACTIVATION_STATUS_WINDOW_MS,
            self._downloadButtonSpeech,
            self._downloadButtonSpeechInterrupted,
        )
        return False

    def conceptSphereShouldSuppressCancelSpeech(self):
        """Protect only the short, explicitly armed Download activation window."""
        active = time.monotonic() < self._downloadActivationGuardUntil
        if active:
            log.info("msedge: preserving current speech during Download activation")
        return active

    def conceptSphereObserveSpeech(self, sequence):
        """Cache Download controls and queue download statuses at NEXT priority."""
        if self._replayingDownloadSpeech:
            return False

        now = time.monotonic()
        strings = _sequence_strings(sequence)
        if not strings:
            return False

        if _sequence_is_download_button(sequence):
            self._downloadButtonSpeech = list(strings)
            self._downloadButtonSpeechAt = now
            self._downloadButtonSpeechInterrupted = False
            log.info("msedge: cached Download button speech: %r", strings)
            return False

        if _sequence_is_download_status(sequence):
            status_is_start = _sequence_is_starting_download(sequence)
            activation_active = now < self._downloadActivationStatusUntil
            replay_sequence = list(sequence)

            # Chromium sometimes emits only "Starting download" after Space,
            # even though older/native sequences included the Download button's
            # name and role. If intervening speech already interrupted the button
            # presentation (for example Right Arrow character speech), restore the
            # cached button context once before the start-status phrase.
            if (
                status_is_start
                and activation_active
                and self._downloadButtonSpeechInterrupted
                and self._freshDownloadButtonContext()
                and not _sequence_has_button_role(sequence)
            ):
                replay_sequence = list(self._downloadButtonSpeech) + replay_sequence
                log.info(
                    "msedge: restored cached Download button context for activation: %r",
                    self._downloadButtonSpeech,
                )

            # NEXT never preempts the utterance currently being spoken. Equal
            # NEXT-priority download statuses append to the same priority queue,
            # so a fast Downloading -> Downloads completed transition is serialized.
            self._replayingDownloadSpeech = True
            try:
                speech.speak(replay_sequence, priority=Spri.NEXT)
            finally:
                self._replayingDownloadSpeech = False

            log.info(
                "msedge: queued download speech at NEXT priority: speech=%r",
                _sequence_strings(replay_sequence),
            )
            if status_is_start:
                self._downloadActivationGuardUntil = 0.0
                self._downloadActivationStatusUntil = 0.0
            return True

        # Any later meaningful speech means the cached button utterance was no
        # longer the active uninterrupted presentation. Keep the short-lived
        # context so Space/Enter can restore it if this speech was character or
        # browse-caret feedback inside the same Download control.
        if self._freshDownloadButtonContext():
            self._downloadButtonSpeechInterrupted = True
        return False

    def _shouldSuppressDownloadDuplicate(self, text):
        global _lastDownloadAnnouncement, _lastDownloadAnnouncementAt
        text = _normalize_text(text)
        if not _is_edge_download_status(text):
            return False

        now = time.monotonic()
        duplicate = bool(
            text == _lastDownloadAnnouncement
            and (now - _lastDownloadAnnouncementAt) * 1000.0
            <= DOWNLOAD_DUPLICATE_WINDOW_MS
        )

        # Refresh for every member of the burst. A different status, such as
        # Downloading -> Downloads completed, is a different key.
        _lastDownloadAnnouncement = text
        _lastDownloadAnnouncementAt = now

        if duplicate:
            log.info(
                "msedge: suppressed duplicate download announcement: text=%r windowMs=%s",
                text,
                DOWNLOAD_DUPLICATE_WINDOW_MS,
            )
        return duplicate

    def event_UIA_notification(
        self,
        obj,
        nextHandler,
        displayString=None,
        **kwargs,
    ):
        # Edge download flyouts use UIA notifications on current Chromium builds.
        # Filtering here keeps the fix app-local and avoids global status parsing.
        if self._shouldSuppressDownloadDuplicate(displayString):
            return

        baseHandler = getattr(super(), "event_UIA_notification", None)
        if baseHandler is not None:
            return baseHandler(
                obj,
                nextHandler,
                displayString=displayString,
                **kwargs,
            )
        return nextHandler()

    def event_liveRegion(self, obj, nextHandler):
        # Chromium has surfaced similar status text as live-region changes in
        # some versions. Share the same cache so notification/live-region twins
        # are deduplicated.
        text = _object_announcement_text(obj)
        if self._shouldSuppressDownloadDuplicate(text):
            return

        baseHandler = getattr(super(), "event_liveRegion", None)
        if baseHandler is not None:
            return baseHandler(obj, nextHandler)
        return nextHandler()
