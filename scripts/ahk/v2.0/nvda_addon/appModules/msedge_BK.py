# -*- coding: UTF-8 -*-
"""Microsoft Edge app module additions for ConceptSphere Tools.

Keeps Edge-specific speech and focus-provider cleanup out of the global plugin.
This module extends NVDA's built-in Microsoft Edge app module, normalizes
foreground focus candidates, suppresses rapid exact duplicate download
announcements, and preserves Download-button activation speech.
"""

import time

import api
import core
import controlTypes
import speech
import textInfos
import winUser
from logHandler import log
from speech.priorities import Spri
from speech import sayAll

try:
    from nvdaBuiltin.appModules.msedge import AppModule as BaseAppModule
except ImportError:
    # Defensive fallback for NVDA builds where Edge reuses Chromium's module.
    import appModuleHandler

    BaseAppModule = appModuleHandler.AppModule


BUILD = "2026.08.14-chatgpt-codemirror-virtual-lines-v8"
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
CHATGPT_CODE_FIELD_RETRY_MS = (0, 20, 60, 120)
CHATGPT_CODE_ENTRY_DIRECTION_MAX_AGE_MS = 800
CHATGPT_CODE_NAV_STATE_MAX_AGE_MS = 30000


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


_EDGE_EDIT_ROLES = _role_values("EDITABLETEXT", "EDIT")


def _state_value(name):
    state_enum = getattr(controlTypes, "State", None)
    return getattr(state_enum, name, None) if state_enum is not None else None


def _object_states(obj):
    try:
        return set(getattr(obj, "states", ()) or ())
    except Exception:
        return set()


def _is_readonly_nonfocusable_edit(obj):
    """Return True for browse-only text fields masquerading as editable controls.

    ChatGPT's rendered CodeMirror code blocks currently expose an IA2 textbox
    named ``Edit code`` even though the object is read-only and cannot receive
    focus.  Treating that object as an interactive focus leaf causes its
    accessible label to outrank the code text while browsing.
    """
    try:
        if getattr(obj, "role", None) not in _EDGE_EDIT_ROLES:
            return False
    except Exception:
        return False

    states = _object_states(obj)
    readonly = _state_value("READONLY")
    focusable = _state_value("FOCUSABLE")
    focused = _state_value("FOCUSED")
    return bool(
        readonly is not None
        and readonly in states
        and (focusable is None or focusable not in states)
        and (focused is None or focused not in states)
    )


def _is_chatgpt_code_field(obj):
    """Identify ChatGPT's read-only CodeMirror code-content object narrowly."""
    if not _is_readonly_nonfocusable_edit(obj):
        return False
    try:
        name = _normalize_text(getattr(obj, "name", "")).casefold()
    except Exception:
        name = ""
    if name != "edit code":
        return False

    # NVDA normally exposes IA2Attributes as a dict, but Chromium/NVDA builds
    # can also surface a semicolon-delimited string through wrappers used by a
    # virtual-buffer navigator object.  Accept both representations.
    try:
        attrs = getattr(obj, "IA2Attributes", {}) or {}
    except Exception:
        attrs = {}
    if isinstance(attrs, dict):
        css_class = str(attrs.get("class", "") or "")
        if "cm-content" in css_class.split():
            return True
    else:
        attr_text = str(attrs or "").casefold().replace(" ", "")
        if "class:cm-content" in attr_text or "class=cm-content" in attr_text:
            return True

    # Last narrow fallback: the developer info for this exact ChatGPT object
    # reports Chrome_RenderWidgetHostHWND, read-only/non-focusable EDITABLETEXT,
    # name ``Edit code`` and a non-empty value.  If the IA2 attribute wrapper is
    # temporarily unavailable while the browse caret is settling, allow that
    # same signature rather than losing the code text.
    try:
        window_class = str(getattr(obj, "windowClassName", "") or "")
        value = getattr(obj, "value", "")
    except Exception:
        return False
    return bool(window_class == "Chrome_RenderWidgetHostHWND" and value is not None)


def _chatgpt_code_field_content(obj):
    """Return the code text Chromium exposes for a ChatGPT code field."""
    if not _is_chatgpt_code_field(obj):
        return ""
    try:
        value = getattr(obj, "value", "")
    except Exception:
        value = ""
    if value is None:
        return ""
    try:
        return str(value).strip("\r\n")
    except Exception:
        return ""


def _is_interactive_focus(obj):
    try:
        if getattr(obj, "role", None) not in _EDGE_INTERACTIVE_ROLES:
            return False
    except Exception:
        return False
    # A read-only, non-focusable textbox is browse content, not a focus target.
    # In particular, do not let ChatGPT CodeMirror's ``Edit code`` label become
    # an authoritative focus candidate.
    if _is_readonly_nonfocusable_edit(obj):
        return False
    return True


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
        self._replayingCodeFieldSpeech = False
        self._codeFieldSpeechSerial = 0
        self._codeNavState = None
        self._lastVerticalBrowseDirection = 0
        self._lastVerticalBrowseDirectionAt = 0.0
        self._focusNormalizeSerial = 0
        self._focusNormalizeState = None
        log.info("msedge appModule loaded - build=%s", BUILD)

    def conceptSphereOwnsFocusNormalization(self):
        """Tell the global focus transaction layer that Edge resolves its own leaf."""
        return True

    def _focusNormalizationStateFor(self, obj=None, target_hwnd=0):
        now = time.monotonic()
        root = int(target_hwnd or _root_hwnd(obj) or 0)
        if not root:
            return None
        title = _window_title(root)
        state = self._focusNormalizeState
        stale = bool(
            state is None
            or int(state.get("hwnd", 0) or 0) != root
            or state.get("title", "") != title
            or (now - float(state.get("last_seen", 0.0) or 0.0)) * 1000.0
                > EDGE_FOCUS_SESSION_GAP_MS
        )
        if stale:
            self._focusNormalizeSerial += 1
            state = {
                "token": self._focusNormalizeSerial,
                "hwnd": root,
                "title": title,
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
                "msedge: started focus-normalization session: token=%s hwnd=%s title=%r",
                state["token"], root, title,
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
        """Rank Edge's actual focused object without exposing Chromium policy globally."""
        state = self._focusNormalizationStateFor(obj=obj)
        if state is None:
            return None
        if _is_interactive_focus(obj):
            self._recordFocusCandidate(
                state, obj, _object_leaf_sequence(obj), 1000,
                "%s interactive object" % source,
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
        return self._focusResolutionResult(state)

    def conceptSphereObserveFocusSpeech(self, obj, sequence, source="speech"):
        """Use native Edge speech to recover browse-caret leaves while DOM focus is broad."""
        state = self._focusNormalizationStateFor(obj=obj)
        if state is None:
            return None
        title = state.get("title", "")
        semantic = _native_semantic_leaf(sequence, title)
        if semantic:
            score = 1100 if semantic[-1].casefold() in {"button", "link"} else 950
            self._recordFocusCandidate(
                state, obj, semantic, score, "%s native semantic leaf" % source
            )
        elif _is_structural_focus(obj) and not state.get("structural_sequence"):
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
        """Observe Edge input for Download handling and CodeMirror state cleanup."""
        keys = _normalized_gesture_keys(gesture)
        if keys == frozenset({"uparrow"}):
            self._rememberVerticalBrowseDirection(-1)
        elif keys == frozenset({"downarrow"}):
            self._rememberVerticalBrowseDirection(1)
        elif self._codeNavState is not None and keys:
            # Any unrelated real command ends the synthetic per-line session.
            # The browse caret itself remains on the CodeMirror object, so the
            # next ordinary NVDA command starts from a deterministic position.
            self._clearCodeNavState("different input gesture")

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

    def _codeFieldCandidateObjects(self):
        """Yield browse/review objects that may have caught up after speech creation."""
        seen = set()

        try:
            navigator = api.getNavigatorObject()
        except Exception:
            navigator = None
        if navigator is not None:
            seen.add(id(navigator))
            yield "navigator", navigator

        # Review position often follows the virtual-buffer caret even if the
        # navigator object update is one event behind.  Query it defensively.
        try:
            review_info = api.getReviewPosition()
            review_obj = getattr(review_info, "obj", None)
        except Exception:
            review_obj = None
        if review_obj is not None and id(review_obj) not in seen:
            seen.add(id(review_obj))
            yield "review", review_obj

    def _replayCodeFieldLabel(self, sequence):
        self._replayingCodeFieldSpeech = True
        try:
            speech.speak(list(sequence))
        finally:
            self._replayingCodeFieldSpeech = False

    def _codeFieldLines(self, obj):
        """Return CodeMirror logical lines exactly as Chromium exposes them."""
        code_text = _chatgpt_code_field_content(obj)
        if not code_text:
            return []
        code_text = code_text.replace("\r\n", "\n").replace("\r", "\n")
        # split("\n") deliberately preserves interior blank lines.  The
        # helper which obtains the object value trims only outer CR/LF pairs,
        # so an ordinary final line does not gain a synthetic blank line.
        return code_text.split("\n")

    def _codeFieldObjectKey(self, obj):
        """Build a stable-enough identity for one rendered CodeMirror block."""
        try:
            hwnd = int(getattr(obj, "windowHandle", 0) or 0)
        except Exception:
            hwnd = 0
        try:
            child_id = int(getattr(obj, "IAccessibleChildID", 0) or 0)
        except Exception:
            child_id = 0
        try:
            location = getattr(obj, "location", None)
            location_key = tuple(location) if location is not None else ()
        except Exception:
            location_key = ()
        content = _chatgpt_code_field_content(obj)
        return (hwnd, child_id, location_key, len(content), hash(content))

    def _rememberVerticalBrowseDirection(self, direction):
        self._lastVerticalBrowseDirection = 1 if direction > 0 else -1
        self._lastVerticalBrowseDirectionAt = time.monotonic()

    def _freshVerticalBrowseDirection(self):
        age_ms = (time.monotonic() - self._lastVerticalBrowseDirectionAt) * 1000.0
        if 0.0 <= age_ms <= CHATGPT_CODE_ENTRY_DIRECTION_MAX_AGE_MS:
            return self._lastVerticalBrowseDirection
        return 0

    def _clearCodeNavState(self, reason=""):
        if self._codeNavState is not None and reason:
            log.info("msedge: ended ChatGPT CodeMirror virtual-line navigation: %s", reason)
        self._codeNavState = None

    def _startCodeNavState(self, obj, lines, direction):
        if not lines:
            return None
        index = len(lines) - 1 if direction < 0 else 0
        self._codeNavState = {
            "key": self._codeFieldObjectKey(obj),
            "root": _root_hwnd(obj),
            "lines": list(lines),
            "index": index,
            "started_at": time.monotonic(),
            "last_at": time.monotonic(),
        }
        log.info(
            "msedge: started ChatGPT CodeMirror virtual-line navigation: "
            "lines=%s index=%s direction=%s",
            len(lines), index, direction,
        )
        return index

    def _speakCodeNavLine(self, index=None):
        state = self._codeNavState
        if not state:
            return False
        lines = state.get("lines") or []
        if not lines:
            return False
        if index is None:
            index = int(state.get("index", 0) or 0)
        if index < 0 or index >= len(lines):
            return False
        state["index"] = index
        state["last_at"] = time.monotonic()
        text = lines[index]
        if text == "":
            text = "blank"
        self._replayingCodeFieldSpeech = True
        try:
            speech.speak([text])
        finally:
            self._replayingCodeFieldSpeech = False
        log.info(
            "msedge: spoke ChatGPT CodeMirror virtual line: line=%s/%s text=%r",
            index + 1, len(lines), text,
        )
        return True

    def _codeNavStateIsUsable(self):
        state = self._codeNavState
        if not state:
            return False
        age_ms = (time.monotonic() - float(state.get("last_at", 0.0) or 0.0)) * 1000.0
        if age_ms > CHATGPT_CODE_NAV_STATE_MAX_AGE_MS:
            self._clearCodeNavState("state timed out")
            return False
        try:
            focus_root = _root_hwnd(api.getFocusObject())
        except Exception:
            focus_root = 0
        stored_root = int(state.get("root", 0) or 0)
        if stored_root and focus_root and focus_root != stored_root:
            self._clearCodeNavState("foreground/focus root changed")
            return False
        return True

    def _delegateVerticalGestureToNVDA(self, gesture):
        """Run NVDA's normal tree-interceptor arrow script without recursion."""
        try:
            focus = api.getFocusObject()
            tree = getattr(focus, "treeInterceptor", None) if focus is not None else None
            if tree is not None and getattr(tree, "isReady", False) and not getattr(tree, "passThrough", False):
                script = tree.getScript(gesture)
                if callable(script):
                    script(gesture)
                    return
        except Exception:
            log.debugWarning(
                "msedge: failed to delegate vertical gesture to active tree interceptor",
                exc_info=True,
            )
        try:
            gesture.send()
        except Exception:
            log.debugWarning("msedge: unable to pass vertical gesture through", exc_info=True)

    def _handleCodeNavVerticalGesture(self, gesture, direction):
        self._rememberVerticalBrowseDirection(direction)
        if not self._codeNavStateIsUsable():
            self._delegateVerticalGestureToNVDA(gesture)
            return

        state = self._codeNavState
        lines = state.get("lines") or []
        index = int(state.get("index", 0) or 0)
        new_index = index + (1 if direction > 0 else -1)
        if 0 <= new_index < len(lines):
            self._speakCodeNavLine(new_index)
            return

        # The user moved beyond the first/last logical code line.  Keep the
        # underlying NVDA browse caret on the CodeMirror object until this key,
        # then hand the key back to NVDA so it moves to the adjacent document
        # line exactly once.
        self._clearCodeNavState(
            "moved past %s boundary" % ("last" if direction > 0 else "first")
        )
        self._delegateVerticalGestureToNVDA(gesture)

    def script_conceptSphereCodeLineUp(self, gesture):
        """Move to the previous logical line inside ChatGPT CodeMirror code."""
        self._handleCodeNavVerticalGesture(gesture, -1)

    script_conceptSphereCodeLineUp.resumeSayAllMode = sayAll.CURSOR.CARET

    def script_conceptSphereCodeLineDown(self, gesture):
        """Move to the next logical line inside ChatGPT CodeMirror code."""
        self._handleCodeNavVerticalGesture(gesture, 1)

    script_conceptSphereCodeLineDown.resumeSayAllMode = sayAll.CURSOR.CARET

    __gestures = {
        "kb:upArrow": "conceptSphereCodeLineUp",
        "kb:downArrow": "conceptSphereCodeLineDown",
    }

    def _resolveChatGPTCodeFieldSpeech(self, serial, sequence, attempt=0):
        """Replace CodeMirror's label with one logical code line and arm line navigation."""
        if serial != self._codeFieldSpeechSerial:
            return

        matched_code_field = False
        matched_source = ""
        matched_candidate = None
        for source, candidate in self._codeFieldCandidateObjects():
            if not _is_chatgpt_code_field(candidate):
                continue
            matched_code_field = True
            matched_source = source
            matched_candidate = candidate
            break

        if matched_code_field:
            lines = self._codeFieldLines(matched_candidate)
            if lines:
                direction = self._freshVerticalBrowseDirection()
                if not direction:
                    # Down/forward is the least surprising fallback when the
                    # label was produced by non-arrow browse movement.
                    direction = 1
                index = self._startCodeNavState(matched_candidate, lines, direction)
                if index is not None and self._speakCodeNavLine(index):
                    log.info(
                        "msedge: replaced ChatGPT CodeMirror label with virtual "
                        "logical line from %s; serial=%s attempt=%s line=%s/%s",
                        matched_source, serial, attempt, index + 1, len(lines),
                    )
                    return

        next_attempt = int(attempt) + 1
        if next_attempt < len(CHATGPT_CODE_FIELD_RETRY_MS):
            core.callLater(
                CHATGPT_CODE_FIELD_RETRY_MS[next_attempt],
                self._resolveChatGPTCodeFieldSpeech,
                serial,
                list(sequence),
                next_attempt,
            )
            return

        log.info(
            "msedge: ChatGPT CodeMirror virtual-line resolver could not identify "
            "the code object; serial=%s matchedCodeField=%s, replaying native label",
            serial, matched_code_field,
        )
        self._clearCodeNavState("code object was not resolved")
        self._replayCodeFieldLabel(sequence)

    def conceptSpherePreprocessSpeech(self, sequence):
        """Consume only ChatGPT's exact CodeMirror label before global classifiers."""
        if self._replayingCodeFieldSpeech:
            return False
        strings = _sequence_strings(sequence)
        if len(strings) != 1 or strings[0].casefold() != "edit code":
            return False

        self._codeFieldSpeechSerial += 1
        serial = self._codeFieldSpeechSerial
        log.info(
            "msedge: pre-speech consumed exact Edit code browse label; serial=%s",
            serial,
        )
        core.callLater(
            CHATGPT_CODE_FIELD_RETRY_MS[0],
            self._resolveChatGPTCodeFieldSpeech,
            serial,
            list(sequence),
            0,
        )
        return True

    def conceptSphereObserveSpeech(self, sequence):
        """Serialize Edge Download speech after global focus classifiers."""
        if self._replayingDownloadSpeech or self._replayingCodeFieldSpeech:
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
