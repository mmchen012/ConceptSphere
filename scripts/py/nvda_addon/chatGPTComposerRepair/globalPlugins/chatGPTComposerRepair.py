# SPDX-License-Identifier: GPL-2.0-or-later
"""ChatGPT composer: native keys, asynchronously confirmed UIA/IA2 caret speech."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from queue import Empty, SimpleQueue
from threading import Thread
from time import perf_counter
from urllib.parse import urlsplit
import weakref

import api
import appModuleHandler
import comtypes
import comtypes.client
from comInterfaces import UIAutomationClient
import braille
import controlTypes
import core
import eventHandler
import globalPluginHandler
import inputCore
import keyboardHandler
import queueHandler
from logHandler import log
from NVDAObjects import NVDAObject
from NVDAObjects.IAccessible import IAccessible
from NVDAObjects.UIA import UIA
import review
import scriptHandler
import speech
import textInfos
import winUser


VERSION = "0.2.30"
_runtime = None
_SAMPLE_DELAYS = (16, 24, 40)  # Absolute sample times: 16, 40, 80 ms.
_BROWSERS = frozenset(("msedge", "chrome", "brave", "vivaldi", "opera"))
_COMPOSER_NAMES = frozenset(("Work with ChatGPT", "Chat with ChatGPT", "Message ChatGPT"))
_PROJECT_COMPOSER_PREFIX = "New chat in "
_HOSTS = frozenset(("chatgpt.com", "chat.openai.com"))
_UPLOAD_COMPOSER_NAMES = frozenset(name.casefold() for name in _COMPOSER_NAMES)
_UPLOAD_POLL = 0.080
_UPLOAD_PICKER_POLL = 0.045
_UPLOAD_BASELINE_POLL = 0.85
_UPLOAD_DISCOVERY_SECONDS = 16.0
_UPLOAD_TIMEOUT_SECONDS = 120.0
_PICKER_TIMEOUT_SECONDS = 300.0
_UPLOAD_FOCUS_GRACE = 1.5
_UPLOAD_APPS = _BROWSERS | {"chatgpt", "msedgewebview2"}
_PICKER_ACTIONS = frozenset(("add photos & files", "add photos and files", "add files", "add files and more",
                             "add attachments", "attach file", "attach files", "upload file", "upload files",
                             "upload from computer"))
_SEND_NAMES = ("send", "send message", "send prompt")
_SEND_IDS = ("composer-submit-button", "send-button")
_STOP_IDS = ("composer-stop-button", "stop-button")
_REMOVE_LABELS = ("remove attachment", "remove file", "remove image", "remove pasted text")
_UPLOAD_ERRORS = ("upload failed", "failed to upload", "unable to upload", "could not upload",
                  "error uploading", "file too large", "unsupported file type", "too many files",
                  "upload cancelled", "upload canceled", "processing failed")


@dataclass(frozen=True)
class _UploadReading:
    send: str = "unknown"
    attachments: int | None = None
    processing: bool = False
    failed: bool = False


@dataclass
class _UploadCycle:
    """One state machine for every way of adding an attachment to a draft."""

    started: float
    before: _UploadReading
    source: str
    sawUnavailable: bool = False
    sawProcessing: bool = False
    announcedStart: bool = False
    knownNewAttachment: bool = False
    done: bool = False

    def observe(self, current, now):
        if self.done:
            return None
        elapsed = now - self.started
        if current.failed or elapsed >= _UPLOAD_TIMEOUT_SECONDS:
            self.done = True
            return None
        if current.send == "unavailable":
            self.sawUnavailable = True
        if current.processing and not self.before.processing:
            self.sawProcessing = True

        initial = self.before.attachments
        if initial is None and current.attachments is not None:
            # An unreadable or missing tree is not an empty draft. Learn a
            # baseline from the first clean reading rather than assume zero.
            if not self.sawProcessing or current.attachments == 0:
                initial = current.attachments
                self.before = _UploadReading(self.before.send, initial, self.before.processing)
        elif (initial is not None and current.attachments is not None and current.attachments < initial
              and not (self.knownNewAttachment or self.sawProcessing)):
            # A recent removal can precede the next paste or picker selection.
            initial = current.attachments
            self.before = _UploadReading(self.before.send, initial, self.before.processing)
        newAttachment = current.attachments is not None and (
            (initial is not None and current.attachments > initial)
            or (initial is None and self.sawProcessing and current.attachments > 0)
        )
        self.knownNewAttachment |= newAttachment
        if current.send == "available" and newAttachment and not current.processing:
            # The probe's disabled-to-enabled transition is the normal case.
            # A new chip plus enabled Send also covers fast uploads where the
            # disabled sample was missed. A plain paste cannot add that chip.
            self.done = True
            return "Upload complete"
        if (not self.announcedStart and (self.sawUnavailable or current.processing)
                and (newAttachment or current.processing and self.sawProcessing)):
            self.announcedStart = True
            return "Uploading"
        if (initial is not None and self.knownNewAttachment and current.attachments is not None
                and current.attachments <= initial and not current.processing):
            self.done = True  # The newly added attachment was removed.
        elif not (self.knownNewAttachment or self.sawProcessing) and elapsed >= _UPLOAD_DISCOVERY_SECONDS:
            self.done = True
        return None


def _label(value):
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def _hasLabel(name, prefix):
    return name == prefix or name.startswith((prefix + " ", prefix + ":", prefix + ".", prefix + "("))


def _attachmentAction(name):
    # In this local composer region ChatGPT also labels the action "Remove
    # <filename>" (seen for MiniTray logs), without the word "attachment".
    # This must work for ZIP, LOG, and files without extensions equally.
    return any(_hasLabel(name, prefix) for prefix in _REMOVE_LABELS) or (
        name.startswith("remove ") and name not in ("remove link", "remove tag", "remove mention")
    )


def _uploadDocumentIdentity(obj):
    """Retain the existing caret overlay's document identification."""
    try:
        interceptor = getattr(obj, "_treeInterceptor", None)
        if isinstance(interceptor, weakref.ReferenceType):
            interceptor = interceptor()
        if interceptor is None:
            return None
        return id(interceptor), getattr(interceptor, "documentURL", None)
    except Exception:
        return None


def _uploadSurface(obj):
    """Admit only a ChatGPT tab or the ChatGPT desktop app's renderer."""
    app = obj.appModule.appName.casefold()
    if app not in _UPLOAD_APPS:
        return False
    identity = _uploadDocumentIdentity(obj)
    url = identity[1] if identity else None
    node = obj
    for _ in range(14):
        if url or node is None:
            break
        if node.role == controlTypes.Role.DOCUMENT:
            url = node.value  # The document URL, never the editable field's value.
            break
        node = node.parent
    if url:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname in _HOSTS:
            return True
        if parsed.scheme in ("https", "http"):
            return False
    if app == "chatgpt":
        return True
    if app == "msedgewebview2":
        hwnd = winUser.getAncestor(obj.windowHandle, winUser.GA_ROOT)
        pid, _ = winUser.getWindowThreadProcessID(hwnd)
        return appModuleHandler.getAppNameFromProcessID(pid).casefold() == "chatgpt"
    return False


@dataclass
class _UploadScope:
    editor: object
    document: object
    roots: tuple
    sendRoot: int | None = None
    attachmentRoot: int | None = None


class _UploadUIA:
    """Read fresh UIA controls as in ComposerSendProbe, on a private COM thread."""

    # UI Automation property/control IDs used by ComposerSendProbe r3.
    TYPE, NAME, ENABLED, ID, CLASS, OFFSCREEN, ARIA_ROLE = 30003, 30005, 30010, 30011, 30012, 30022, 30101
    BUTTON, EDIT, PROGRESS, STATUS, DOCUMENT, WINDOW = 50000, 50004, 50012, 50017, 50030, 50032
    DESCENDANTS = 4

    def __init__(self, client=None, owner=None):
        self.ui = client if client is not None else comtypes.client.CreateObject(
            "{FF48DBA4-60EF-4201-AA87-54103EEF594E}", interface=UIAutomationClient.IUIAutomation,
        )
        self.walker = self.ui.RawViewWalker
        if owner is None:
            owner = ctypes.WinDLL("user32").GetWindow
            owner.argtypes = (wintypes.HWND, wintypes.UINT)
            owner.restype = wintypes.HWND
        self.owner = owner
        named = [self._condition(self.ID, s) for s in (*_SEND_IDS, *_STOP_IDS)]
        named.extend(self._condition(self.NAME, s) for s in _SEND_NAMES)
        self.sendCondition = self.ui.CreateAndCondition(self._condition(self.TYPE, self.BUTTON), self._either(named))
        self.editorCondition = self._condition(self.ID, "prompt-textarea")
        self.signalCondition = self._either([
            self._condition(self.TYPE, self.BUTTON),
            self._condition(self.TYPE, self.PROGRESS),
            self._condition(self.TYPE, self.STATUS),
            self._condition(self.ARIA_ROLE, "alert"),
            self._condition(self.ARIA_ROLE, "status"),
        ])

    def _condition(self, prop, value):
        if isinstance(value, str):
            return self.ui.CreatePropertyConditionEx(prop, value, 1)  # Ignore case.
        return self.ui.CreatePropertyCondition(prop, value)

    def _either(self, conditions):
        result = conditions[0]
        for condition in conditions[1:]:
            result = self.ui.CreateOrCondition(result, condition)
        return result

    @staticmethod
    def _prop(element, prop):
        return element.GetCurrentPropertyValueEx(prop, True)  # Never use provider defaults.

    def _path(self, element, boundary=None):
        for index in range(18):
            if not element or (boundary and self.same(element, boundary)):
                return
            kind = self._prop(element, self.TYPE)
            if kind == self.WINDOW:
                return
            yield element, kind
            if kind == self.DOCUMENT and not (index == 0 and self._editor(element, kind)):
                return
            element = self.walker.GetParentElement(element)

    def same(self, a, b):
        return bool(a and b and self.ui.CompareElements(a, b))

    def _editor(self, element, kind):
        if _label(self._prop(element, self.ID)) == "prompt-textarea":
            return True
        if kind not in (self.EDIT, self.DOCUMENT) or "prosemirror" not in _label(self._prop(element, self.CLASS)).split():
            return False
        name = _label(self._prop(element, self.NAME))
        return name == "type" or name in _UPLOAD_COMPOSER_NAMES or name.startswith("new chat in ")

    def bind(self, hwnd, editorFocused):
        """Get the original document and local ancestors without moving focus."""
        window = self.ui.ElementFromHandle(hwnd)
        focus = self.ui.GetFocusedElement()
        path = tuple(self._path(focus, window))
        if not path or path[-1][1] != self.DOCUMENT:
            return None
        doc = path[-1][0]
        for index, (element, kind) in enumerate(path[:-1]):
            if self._editor(element, kind):
                return _UploadScope(element, doc, tuple(node for node, _ in path[index + 1:]))
        if editorFocused and path[0][1] == self.EDIT:
            # NVDA separately verified the editable composer on this focus event.
            return _UploadScope(focus, doc, tuple(node for node, _ in path[1:]))
        matches = doc.FindAll(self.DESCENDANTS, self.editorCondition)
        if matches.Length != 1:
            return None
        editor = matches.GetElement(0)
        if self._prop(editor, self.OFFSCREEN) == True:
            return None
        ancestors = tuple(node for node, _ in self._path(editor, window))
        if len(ancestors) < 2 or not self.same(ancestors[-1], doc):
            return None
        return _UploadScope(editor, doc, ancestors[1:])

    def containsFocus(self, scope, requireEditor=False):
        match = scope.editor if requireEditor else scope.document
        return any(self.same(node, match) for node, _ in self._path(self.ui.GetFocusedElement()))

    def isOwnedPicker(self, hwnd, root):
        # Win32 native file dialogs, including a picker hosted by the renderer.
        # Never treat Alt+Tab or an unrelated Explorer dialog as a picker.
        if not hwnd or hwnd == root or winUser.getClassName(hwnd) != "#32770":
            return False
        for _ in range(8):
            hwnd = self.owner(hwnd, 4)  # GW_OWNER
            if hwnd == root:
                return True
            if not hwnd:
                return False
        return False

    def _send(self, scope):
        # Same fresh, native property read as the probe. A vanished, busy,
        # ambiguous or unsupported control never gets mistaken for enabled.
        indices = (range(len(scope.roots)) if scope.sendRoot is None else (scope.sendRoot,))
        for index in indices:
            matches = scope.roots[index].FindAll(self.DESCENDANTS, self.sendCondition)
            found = []
            stopping = False
            if matches.Length > 12:
                return "unknown", index
            for i in range(matches.Length):
                button = matches.GetElement(i)
                if self._prop(button, self.OFFSCREEN) == True:
                    continue
                name = _label(self._prop(button, self.NAME))
                ident = _label(self._prop(button, self.ID))
                if ident in _STOP_IDS or any(_hasLabel(name, p) for p in ("stop", "cancel")):
                    stopping = True
                    continue
                found.append(button)
            if len(found) > 1:
                return "unknown", index
            if found:
                scope.sendRoot = index
                enabled = self._prop(found[0], self.ENABLED)
                if type(enabled) == bool or type(enabled) == int and enabled in (0, 1, -1):
                    return ("available" if enabled else "unavailable"), index
                return "unknown", index
            if stopping:
                return "stop", index
        return "unknown", scope.sendRoot

    def _attachmentReading(self, scope):
        if not scope.roots:
            return None, False, False
        # Include the local wrapper above Send for attachment rows, but never
        # enumerate the conversation or collect text from the editable field.
        local = len(scope.roots) - 2  # Last root is the document.
        if local < 0:
            return None, False, False
        # Keep baseline and later counts in exactly the same scope, including
        # when a previously missing Send button becomes discoverable.
        roots = range(local, -1, -1) if scope.attachmentRoot is None else (scope.attachmentRoot,)
        for index in roots:
            elements = scope.roots[index].FindAll(self.DESCENDANTS, self.signalCondition)
            if elements.Length > 72:
                continue
            attachments = textActions = textRemove = 0
            busy = failed = False
            for i in range(elements.Length):
                element = elements.GetElement(i)
                if self._prop(element, self.OFFSCREEN) == True:
                    continue
                name = _label(self._prop(element, self.NAME))
                if not name:
                    continue
                if any(phrase in name for phrase in _UPLOAD_ERRORS):
                    failed = True
                if _hasLabel(name, "uploading") or _hasLabel(name, "processing"):
                    busy = True
                if self._prop(element, self.TYPE) == self.BUTTON:
                    if _attachmentAction(name):
                        attachments += 1
                        textRemove += (_hasLabel(name, "remove pasted text") or name.endswith(" text attachment"))
                    elif name == "show in text field":
                        textActions += 1
            # A converted-text chip may expose one or both actions. Count it once.
            scope.attachmentRoot = index
            return attachments + max(0, textActions - textRemove), busy, failed
        return None, False, False

    def read(self, scope):
        send, _ = self._send(scope)
        attachments, processing, failed = self._attachmentReading(scope)
        return _UploadReading(send, attachments, processing, failed or send == "stop")


class _UploadSession:
    """Own one foreground draft, its pre-action observations, and one cycle."""

    def __init__(self, ui):
        self.ui = ui
        self.clear()

    def clear(self):
        self.root = 0
        self.scope = None
        self.baselines = ()
        self.cycle = None
        self.pickerAt = None
        self.nextReading = 0.0

    def focus(self, root, isEditor):
        scope = self.ui.bind(root, isEditor)
        if scope is None:
            return
        if self.root == root and self.scope is not None and self.ui.same(scope.editor, self.scope.editor):
            if self.cycle is None and self.pickerAt is None:
                self.nextReading = 0.0
            return
        self.clear()
        self.root = root
        self.scope = scope

    def _baseline(self, reading, now):
        if reading.attachments is not None and not reading.failed:
            self.baselines = (*self.baselines[-2:], (now, reading))

    def start(self, source, at):
        if self.scope is None:
            return
        if self.cycle is None or not (self.cycle.knownNewAttachment or self.cycle.sawProcessing):
            before = next((sample for when, sample in reversed(self.baselines) if when <= at), _UploadReading())
            self.cycle = _UploadCycle(at, before, source)
        self.nextReading = 0.0

    def noteForeground(self, foreground, now):
        if not self.root or not foreground:
            return
        if foreground == self.root:
            if self.pickerAt is not None:
                pickerOpened = self.pickerAt
                self.pickerAt = None
                if self.cycle is None:
                    before = next((r for at, r in reversed(self.baselines) if at <= pickerOpened), _UploadReading())
                    self.cycle = _UploadCycle(now, before, "picker")
                else:
                    # An already active batch can take another attachment.
                    self.cycle.started = now
                    self.cycle.source = "picker"
                self.nextReading = 0.0
            return
        if self.ui.isOwnedPicker(foreground, self.root):
            if self.pickerAt is None:
                self.pickerAt = now
            elif now - self.pickerAt >= _PICKER_TIMEOUT_SECONDS:
                self.clear()
            return
        self.clear()

    def step(self, now, foreground, finishedAt=None):
        self.noteForeground(foreground, now)
        if not self.scope or foreground != self.root or now < self.nextReading:
            return None
        cycle = self.cycle
        self.nextReading = now + (_UPLOAD_POLL if cycle else _UPLOAD_BASELINE_POLL)
        if cycle and now - cycle.started >= _UPLOAD_TIMEOUT_SECONDS:
            self.cycle = None
            return None
        try:
            if not self.ui.containsFocus(self.scope):
                # The picker can close before the document's focus is published.
                if cycle and not (cycle.source == "picker" and now - cycle.started < _UPLOAD_FOCUS_GRACE):
                    self.cycle = None
                return None
            reading = self.ui.read(self.scope)
        except (OSError, LookupError, comtypes.COMError):
            return None  # A transient/stale UIA object is an unknown reading.
        if cycle is None:
            self._baseline(reading, finishedAt() if finishedAt else now)
            return None
        message = cycle.observe(reading, now)
        if cycle.done:
            self.cycle = None
            self._baseline(reading, finishedAt() if finishedAt else now)
        return message


class _UploadWorker:
    """Never run remote accessibility calls on NVDA's keyboard or speech thread."""

    def __init__(self, deliver):
        self.deliver = deliver
        self.pending = SimpleQueue()
        self.closed = False
        self.thread = Thread(target=self._run, name="ChatGPT upload UIA", daemon=True)
        self.thread.start()

    def post(self, kind, hwnd, at, isEditor=False):
        if not self.closed:
            self.pending.put((kind, hwnd, at, isEditor))

    def stop(self):
        self.closed = True
        self.pending.put(("stop", 0, 0.0, False))

    def _run(self):
        initialized = False
        session = None
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
            session = _UploadSession(_UploadUIA())
            while not self.closed:
                try:
                    # No polling at all when the user is outside ChatGPT.
                    command = self.pending.get(timeout=_UPLOAD_PICKER_POLL) if session.root else self.pending.get()
                except Empty:
                    command = None
                if self.closed:
                    break
                current = winUser.getForegroundWindow()
                now = perf_counter()
                try:
                    if command:
                        kind, root, started, isEditor = command
                        if kind == "focus" and root == current:
                            # Observe picker return before replacing/refreshing the baseline.
                            session.noteForeground(current, now)
                            session.focus(root, isEditor)
                        elif kind == "paste" and root == current:
                            if not session.scope:
                                session.focus(root, True)
                            if session.root == root and session.ui.containsFocus(session.scope, requireEditor=True):
                                session.start("paste", started)
                        elif kind == "foreground" and root == current:
                            session.noteForeground(root, started)
                        elif kind == "cancel" and session.root == root:
                            session.cycle = None
                    message = session.step(now, current, perf_counter)
                    if message and not self.closed and session.root == winUser.getForegroundWindow():
                        queueHandler.queueFunction(queueHandler.eventQueue, self.deliver, session.root, message)
                except (OSError, LookupError, comtypes.COMError):
                    continue
                except Exception:
                    log.debug("GPT_COMPOSER upload worker discarded a sample", exc_info=True)
                    session.clear()
        except Exception:
            log.error("GPT_COMPOSER could not start upload UI Automation", exc_info=True)
        finally:
            self.closed = True
            session = None  # Release all COM interfaces on their owning thread.
            if initialized:
                comtypes.CoUninitialize()


def _isComposer(obj):
    """Called at object construction, never from keyboard input handling."""
    try:
        if obj.role != controlTypes.Role.EDITABLETEXT:
            return False
        if obj.appModule.appName.lower() not in _BROWSERS:
            return False
        if obj.windowClassName != "Chrome_RenderWidgetHostHWND":
            return False
        if isinstance(obj, UIA):
            classes = obj.UIAElement.cachedClassName
            editorId = obj.UIAAutomationId
        elif isinstance(obj, IAccessible):
            attributes = obj.IA2Attributes
            classes = attributes.get("class", "")
            editorId = attributes.get("id", "")
        else:
            return False
        if "ProseMirror" not in classes.split():
            return False
        requiresVerifiedHost = False
        if editorId != "prompt-textarea":
            name = obj.name
            # Project composers expose a changing accessible name and can omit
            # the DOM id in UIA. Match the label shape, not one project name.
            requiresVerifiedHost = name == "Type"
            if not requiresVerifiedHost and name not in _COMPOSER_NAMES and not (
                isinstance(name, str)
                and name.startswith(_PROJECT_COMPOSER_PREFIX)
                and name[len(_PROJECT_COMPOSER_PREFIX):].strip()
            ):
                return False
        identity = _uploadDocumentIdentity(obj)
        url = identity[1] if identity else None
        if requiresVerifiedHost and not url:
            # During overlay selection NVDA may not yet have attached the
            # interceptor to this object. The IA2 document exposes its URL
            # as its value, without reading the editable field.
            parent = obj
            for _ in range(12):
                parent = parent.parent
                if parent is None:
                    break
                if parent.role == controlTypes.Role.DOCUMENT:
                    url = parent.value
                    break
        if url:
            parsed = urlsplit(url)
            if parsed.hostname not in _HOSTS or (requiresVerifiedHost and parsed.scheme != "https"):
                return False
        elif requiresVerifiedHost:
            return False
        return True
    except Exception:
        return False


@dataclass
class _Move:
    serial: int
    before: object
    unit: str
    gesture: object
    started: float
    revision: int
    newline: bool = False
    boundaryMessage: str | None = None
    boundaryHandled: bool = False
    arrowBoundaryChecked: bool = False
    sample: int = 0


class ChatGPTComposerRepairOverlay(NVDAObject):
    """Preserves the browser caret and NVDA's selection/editing behavior."""

    def initOverlayClass(self):
        self._composerMove = None
        self._composerTimer = None
        self._composerRevision = 0
        self._composerRoot = winUser.getAncestor(self.windowHandle, winUser.GA_ROOT)
        # NVDA invokes each newly added class's initializer separately.
        log.debug(
            "GPT_COMPOSER %s: %s composer overlay attached",
            VERSION, "UIA" if isinstance(self, UIA) else "IA2",
        )

    def _cancelComposerMove(self):
        timer = self._composerTimer
        self._composerTimer = None
        self._composerMove = None
        if timer is not None:
            timer.Stop()

    def event_loseFocus(self):
        self._cancelComposerMove()
        super().event_loseFocus()

    def script_composerPaste(self, gesture):
        """Preserve the native paste and leave observation to the upload worker."""
        self._cancelComposerMove()
        gesture.send()

    def event_typedCharacter(self, ch):
        # Covers composition input as well as physical typing.
        move = self._composerMove
        if not (
            move and (
                (move.newline and ch in "\r\n")
                or (
                    move.boundaryMessage
                    and move.gesture.mainKeyName.lower() == "backspace"
                    and ch == "\b"
                )
            )
        ):
            self._cancelComposerMove()
        super().event_typedCharacter(ch)

    def event_textChange(self):
        self._composerRevision += 1
        super().event_textChange()

    def event_textInsert(self):
        self._composerRevision += 1
        super().event_textInsert()

    def event_textRemove(self):
        self._composerRevision += 1
        super().event_textRemove()

    def _caretMovementScriptHelper(self, gesture, unit):
        self._startComposerMove(gesture, unit)

    def script_composerNewLine(self, gesture):
        """Insert a native newline and report its confirmed line."""
        self._startComposerMove(gesture, textInfos.UNIT_LINE, newline=True)

    def script_caret_backspaceCharacter(self, gesture):
        """Report a line-start Backspace while keeping the native edit."""
        runtime = _runtime
        if (
            runtime is not None
            and getattr(gesture, "_composerInputSerial", None) == runtime.inputSerial
            and not getattr(gesture, "modifierNames", ())
        ):
            try:
                before = self._composerSelectionInfo()
                if before.isCollapsed and self._isComposerLineStart(before):
                    self._startComposerMove(
                        gesture, textInfos.UNIT_CHARACTER,
                        before=before, boundaryMessage="blank",
                    )
                    return
            except Exception:
                pass
        self._cancelComposerMove()
        super().script_caret_backspaceCharacter(gesture)

    __gestures = {
        "kb:shift+enter": "composerNewLine",
        "kb:home": "caret_moveByCharacter",
        "kb:end": "caret_moveByCharacter",
        "kb:pageUp": "caret_moveByLine",
        "kb:pageDown": "caret_moveByLine",
    }

    def _composerSelectionInfo(self):
        try:
            return self.makeTextInfo(textInfos.POSITION_SELECTION)
        except Exception:
            # An unavailable selection is safe to replace only when the whole
            # field is demonstrably empty. Do not infer a caret in real text.
            empty = self.makeTextInfo(textInfos.POSITION_ALL)
            if empty.isCollapsed:
                return empty
            raise LookupError("Composer selection is unavailable")

    def _composerCaretInfo(self):
        try:
            return self.makeTextInfo(textInfos.POSITION_CARET)
        except Exception:
            # Empty Chromium editors can omit a caret while still exposing a
            # collapsed selection. This reads ranges, never the prompt value.
            selection = self._composerSelectionInfo()
            if selection.isCollapsed:
                return selection
            raise LookupError("Composer caret is unavailable")

    def _isComposerLineStart(self, position):
        try:
            previous = position.copy()
            if previous.move(textInfos.UNIT_CHARACTER, -1, endPoint="start") == 0:
                return True
            if previous.text.endswith(("\n", "\r")):
                return True
        except Exception:
            pass
        try:
            # Compound IA2 ranges may omit a paragraph separator from adjacent
            # character text. Compare logical paragraph bounds without reading
            # the paragraph. Soft wrapping does not create a paragraph start.
            paragraph = position.copy()
            paragraph.expand(textInfos.UNIT_PARAGRAPH)
            return position.compareEndPoints(paragraph, "startToStart") == 0
        except Exception:
            return False

    def _startComposerMove(self, gesture, unit, newline=False, before=None, boundaryMessage=None):
        runtime = _runtime
        self._cancelComposerMove()
        serial = getattr(gesture, "_composerInputSerial", None)
        # Queued keys still reach the browser, but only the newest gets speech.
        if runtime is None or serial != runtime.inputSerial:
            gesture.send()
            return
        try:
            if before is None:
                before = self._composerCaretInfo()
        except Exception:
            gesture.send()
            return
        previous = runtime.pendingOverlay() if runtime.pendingOverlay else None
        if previous is not None and previous is not self:
            previous._cancelComposerMove()
        runtime.pendingOverlay = weakref.ref(self)
        move = _Move(
            serial, before, unit, gesture,
            getattr(gesture, "_composerInputStarted", perf_counter()), self._composerRevision,
            newline, boundaryMessage=boundaryMessage,
        )
        self._composerMove = move
        if (
            not newline
            and unit == textInfos.UNIT_CHARACTER
            and gesture.mainKeyName.lower() in ("leftarrow", "rightarrow")
            and not getattr(gesture, "modifierNames", ())
        ):
            # Cache pre-key boundary evidence once. A known boundary message
            # describes this key's starting line, not a delayed caret result.
            move.boundaryMessage = self._characterBoundaryMessage(move, before)
            move.arrowBoundaryChecked = True
        # The add-on never resends a key or calls updateCaret/updateSelection.
        gesture.send()
        if move.boundaryMessage and self._moveIsCurrent(move):
            try:
                self._requestComposerBoundary(move)
            except Exception:
                log.debug("GPT_COMPOSER boundary: speech request unavailable")
        if self._composerMove is move:
            self._composerTimer = core.callLater(_SAMPLE_DELAYS[0], self._sampleComposerMove, move)

    def _requestComposerBoundary(self, move):
        # Claim the request before calling speech: even a backend exception
        # must not result in a second request from the caret-sync callback.
        move.boundaryHandled = True
        speech.clearTypedWordBuffer()
        if scriptHandler.willSayAllResume(move.gesture) or not self._moveIsCurrent(move):
            return
        requested = perf_counter()
        speech.speakMessage(move.boundaryMessage)
        log.debug(
            "GPT_COMPOSER boundary: key=%s requestDelayMs=%.1f speechCallMs=%.1f",
            move.gesture.mainKeyName,
            (requested - move.started) * 1000,
            (perf_counter() - requested) * 1000,
        )

    def _moveIsCurrent(self, move):
        runtime = _runtime
        return (
            runtime is not None
            and self._composerMove is move
            and move.serial == runtime.inputSerial
            and api.getFocusObject() is self
            and not eventHandler.isPendingEvents("gainFocus")
            and winUser.getForegroundWindow() == self._composerRoot
        )

    def _sampleComposerMove(self, move):
        if self._composerMove is not move:
            return
        self._composerTimer = None
        if not self._moveIsCurrent(move):
            if self._composerMove is move:
                self._cancelComposerMove()
            return
        try:
            current = self._composerCaretInfo()
            changed = current.compareEndPoints(move.before, "startToStart") != 0
        except Exception:
            self._finishComposerMove(move, "provider unavailable")
            return
        # Caret/text events alone do not prove a navigation key moved the caret.
        # UIA ranges can follow an insertion; newline also accepts a text revision.
        inserted = False
        if move.newline and self._composerRevision != move.revision:
            try:
                previous = current.copy()
                previous.move(textInfos.UNIT_CHARACTER, -1, endPoint="start")
                inserted = previous.text.endswith(("\n", "\r"))
            except Exception:
                pass
        if changed or inserted:
            self._reportComposerMove(move, current)
            return
        # No movement is expected when an arrow is pressed beyond the document.
        # Test a copied range, never the real browser caret. POSITION_LAST means
        # the last character for some providers, so it is not an end sentinel.
        if not move.newline:
            try:
                key = move.gesture.mainKeyName.lower()
                direction = -1 if key == "leftarrow" else 1 if key == "rightarrow" else 0
                endpoint = "start" if direction < 0 else "end"
                if direction and current.copy().move(
                    textInfos.UNIT_CHARACTER, direction, endPoint=endpoint,
                ) == 0:
                    message = move.boundaryMessage or self._characterBoundaryMessage(move, current)
                    if message:
                        self._reportComposerMove(move, current, arrowMessage=message)
                    else:
                        self._finishComposerMove(move, "boundary")
                    return
            except Exception:
                pass
        move.sample += 1
        if move.sample < len(_SAMPLE_DELAYS):
            self._composerTimer = core.callLater(
                _SAMPLE_DELAYS[move.sample], self._sampleComposerMove, move,
            )
            return
        # Wait through the bounded samples before reporting an unchanged
        # Home/End position or Up/Down/Page line, so a delayed move can finish.
        message = move.boundaryMessage or self._characterBoundaryMessage(move, current)
        if message:
            self._reportComposerMove(move, current, arrowMessage=message)
        elif (
            not move.newline
            and move.unit == textInfos.UNIT_LINE
            and move.gesture.mainKeyName.lower() in ("uparrow", "downarrow", "pageup", "pagedown")
            and not getattr(move.gesture, "modifierNames", ())
        ):
            self._reportComposerMove(move, current, result="current line")
        elif (
            not move.newline
            and move.unit == textInfos.UNIT_CHARACTER
            and move.gesture.mainKeyName.lower() in ("home", "end")
            and not getattr(move.gesture, "modifierNames", ())
        ):
            self._reportComposerMove(move, current, result="current position")
        else:
            self._finishComposerMove(move, "unchanged")

    def _characterBoundaryMessage(self, move, current):
        """Report directional boundaries and confirmed Home/End positions."""
        key = move.gesture.mainKeyName.lower()
        if move.unit != textInfos.UNIT_CHARACTER:
            return None
        if key == "leftarrow":
            if not move.arrowBoundaryChecked and self._isComposerLineStart(move.before):
                return "blank"
        elif key in ("rightarrow", "home", "end"):
            # Home/End describe only the destination, never the starting line.
            positions = ((current,) if key != "rightarrow" or move.arrowBoundaryChecked or current is move.before
                         else (move.before, current))
            for position in positions:
                try:
                    character = position.copy()
                    moved = character.move(textInfos.UNIT_CHARACTER, 1, endPoint="end")
                    if not moved or (key != "home" and not character.text.strip("\r\n")):
                        return "blank" if key == "home" else "carriage return"
                except Exception:
                    continue
        return None

    def _reportComposerMove(self, move, current, arrowMessage=None, result="confirmed"):
        try:
            arrowMessage = move.boundaryMessage or arrowMessage or self._characterBoundaryMessage(move, current)
            text = ""
            if not move.boundaryHandled and not arrowMessage:
                # Boundary speech already has its confirmed message. Do not
                # require character expansion, which can fail on an empty line.
                report = current.copy()
                if move.unit in (textInfos.UNIT_CHARACTER, textInfos.UNIT_WORD):
                    # Expanding an end range can snap back to the previous unit.
                    report.move(move.unit, 1, endPoint="end")
                else:
                    report.expand(move.unit)
                    if current.compareEndPoints(report, "startToEnd") == 0:
                        previous = current.copy()
                        previous.move(textInfos.UNIT_CHARACTER, -1, endPoint="start")
                        if previous.text.endswith(("\n", "\r")):
                            report = current.copy()
                text = report.text
            if not self._moveIsCurrent(move):
                self._finishComposerMove(move, "superseded")
                return
            if not move.boundaryHandled:
                speech.clearTypedWordBuffer()
                resumeSayAll = scriptHandler.willSayAllResume(move.gesture)
                if not self._moveIsCurrent(move):
                    self._finishComposerMove(move, "superseded")
                    return
                if not resumeSayAll:
                    if arrowMessage:
                        speech.speakMessage(arrowMessage)
                    elif not text or not text.strip("\r\n"):
                        speech.speakMessage("blank")
                    elif move.unit == textInfos.UNIT_CHARACTER:
                        speech.speakSpelling(text)
                    elif not text.strip() and "\n" not in text and "\r" not in text:
                        speech.speakSpelling(" ")
                    else:
                        speech.speakText(text.rstrip("\r\n\t "), reason=controlTypes.OutputReason.CARET)
            if not self._moveIsCurrent(move):
                self._finishComposerMove(move, "superseded")
                return
            # Speech is already requested. Provider work for review/braille
            # must not delay a confirmed line, character, or blank message.
            try:
                review.handleCaretMove(current)
            except Exception:
                log.debug("GPT_COMPOSER caret: review update unavailable")
            if not self._moveIsCurrent(move):
                self._finishComposerMove(move, "superseded")
                return
            try:
                braille.handler.handleCaretMove(self)
            except Exception:
                log.debug("GPT_COMPOSER caret: braille update unavailable")
            if move.boundaryHandled:
                result = "backspace boundary" if move.gesture.mainKeyName.lower() == "backspace" else "boundary"
            self._finishComposerMove(move, result)
        except Exception:
            self._finishComposerMove(move, "report unavailable")

    def _finishComposerMove(self, move, result):
        if self._composerMove is move:
            self._composerMove = None
        # Metadata only. The add-on never logs prompt text.
        log.debug(
            "GPT_COMPOSER caret: result=%s unit=%s samples=%d elapsedMs=%.1f",
            result, move.unit, min(move.sample + 1, len(_SAMPLE_DELAYS)),
            (perf_counter() - move.started) * 1000,
        )


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        global _runtime
        self.inputSerial = 0
        self.pendingOverlay = None
        self._uploadEditorRoot = 0
        self._lastUploadRoot = 0
        self._physicalVDown = False
        self._rawPasteForwarded = False
        self._rawHook = getattr(inputCore, "decide_handleRawKey", None)
        self._uploads = _UploadWorker(self._speakUpload)
        _runtime = self
        inputCore.decide_executeGesture.register(self._observeInput)
        if self._rawHook is not None:
            self._rawHook.register(self._observeRawPaste)
        core.callLater(0, self._initialUploadFocus)
        log.info("GPT_COMPOSER %s: unified attachment announcements and asynchronous caret speech loaded", VERSION)

    def _initialUploadFocus(self):
        if _runtime is self:
            self._noteUploadFocus(api.getFocusObject())

    def _noteUploadFocus(self, obj):
        self._uploadEditorRoot = 0
        try:
            if obj.appModule.appName.casefold() not in _UPLOAD_APPS:
                return
            role = obj.role
            isEditor = role == controlTypes.Role.EDITABLETEXT
            if isEditor and not isinstance(obj, ChatGPTComposerRepairOverlay):
                name = _label(obj.name)
                if isinstance(obj, UIA):
                    ident = _label(obj.UIAAutomationId)
                    classes = _label(obj.UIAElement.cachedClassName).split()
                elif isinstance(obj, IAccessible):
                    attributes = obj.IA2Attributes
                    ident = _label(attributes.get("id"))
                    classes = _label(attributes.get("class")).split()
                else:
                    ident, classes = "", ()
                isEditor = ident == "prompt-textarea" or (
                    "prosemirror" in classes and (name == "type" or name in _UPLOAD_COMPOSER_NAMES
                                                  or name.startswith("new chat in "))
                )
            isAttach = (role in (controlTypes.Role.BUTTON, controlTypes.Role.MENUITEM)
                        and _label(obj.name) in _PICKER_ACTIONS)
            if not (isEditor or isAttach) or not _uploadSurface(obj):
                return
            root = winUser.getAncestor(obj.windowHandle, winUser.GA_ROOT)
            if root and winUser.getForegroundWindow() == root:
                self._uploadEditorRoot = root if isEditor else 0
                self._lastUploadRoot = root
                self._uploads.post("focus", root, perf_counter(), isEditor)
        except Exception:
            log.debug("GPT_COMPOSER upload focus not available", exc_info=True)

    def _postPaste(self, started):
        root = self._uploadEditorRoot
        if root and winUser.getForegroundWindow() == root:
            self._uploads.post("paste", root, started)
            return True
        return False

    def _observeRawPaste(self, vkCode, pressed, injected=False, **kwargs):
        # Handles native Control+V even when no NVDA paste script runs. Passive
        # only: no clipboard inspection, no accessibility calls and no key veto.
        if vkCode != 0x56 or injected:
            return True
        if not pressed:
            self._physicalVDown = self._rawPasteForwarded = False
            return True
        if self._physicalVDown:
            return True
        self._physicalVDown = True
        if not self._uploadEditorRoot:
            return True
        try:
            def down(vk):
                return bool(winUser.getAsyncKeyState(vk) & 0x8000)

            if (down(0x11) and not any(down(vk) for vk in (0x10, 0x12, 0x5B, 0x5C))
                    and not any(keyboardHandler.isNVDAModifierKey(vk, extended)
                                for vk, extended in tuple(keyboardHandler.currentModifiers))):
                self._rawPasteForwarded = self._postPaste(perf_counter())
        except Exception:
            log.debug("GPT_COMPOSER raw paste observation unavailable", exc_info=True)
        return True

    def _observeInput(self, gesture):
        # Keep the 0.2.19 caret ordering and do not block the input hook.
        self.inputSerial += 1
        gesture._composerInputSerial = self.inputSerial
        gesture._composerInputStarted = perf_counter()
        key = getattr(gesture, "mainKeyName", "").lower()
        modifiers = set(getattr(gesture, "modifierNames", ()))
        ctrlV = key == "v" and modifiers == {"control"}
        isPaste = ctrlV or (key == "v" and modifiers == {"control", "shift"}) or (
            key == "insert" and modifiers == {"shift"}
        )
        try:
            if isPaste and not (ctrlV and self._physicalVDown and self._rawPasteForwarded):
                self._postPaste(gesture._composerInputStarted)
            elif key == "escape" and self._lastUploadRoot:
                root = winUser.getForegroundWindow()
                if root == self._lastUploadRoot:
                    self._uploads.post("cancel", root, gesture._composerInputStarted)
        except Exception:
            log.debug("GPT_COMPOSER paste gesture observation unavailable", exc_info=True)
        return True

    def event_gainFocus(self, obj, nextHandler):
        nextHandler()
        self._noteUploadFocus(obj)

    def event_foreground(self, obj, nextHandler):
        nextHandler()
        if self._lastUploadRoot:
            self._uploads.post("foreground", winUser.getForegroundWindow(), perf_counter())

    def _speakUpload(self, root, message):
        if _runtime is self and winUser.getForegroundWindow() == root:
            speech.speakMessage(message)

    def chooseNVDAObjectOverlayClasses(self, obj, clsList):
        if _isComposer(obj):
            clsList.insert(0, ChatGPTComposerRepairOverlay)

    def terminate(self):
        global _runtime
        inputCore.decide_executeGesture.unregister(self._observeInput)
        if self._rawHook is not None:
            self._rawHook.unregister(self._observeRawPaste)
        if _runtime is self:
            _runtime = None
        self._uploads.stop()
        pending = self.pendingOverlay() if self.pendingOverlay else None
        if pending is not None:
            pending._cancelComposerMove()
        self.pendingOverlay = None
        super().terminate()
