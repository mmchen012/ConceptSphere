# SPDX-License-Identifier: GPL-2.0-or-later
"""ChatGPT composer: native keys, asynchronously confirmed UIA/IA2 caret speech."""

from dataclasses import dataclass, field
from time import perf_counter
from urllib.parse import urlsplit
import re
import weakref

import api
import braille
import controlTypes
import core
import eventHandler
import globalPluginHandler
import inputCore
import oleacc
from logHandler import log
from NVDAObjects import NVDAObject
from NVDAObjects.IAccessible import IAccessible
from NVDAObjects.UIA import UIA
import review
import scriptHandler
import speech
import textInfos
import winUser


VERSION = "0.2.20"
_runtime = None
_SAMPLE_DELAYS = (16, 24, 40)  # Absolute sample times: 16, 40, 80 ms.
_BROWSERS = frozenset(("msedge", "chrome", "brave", "vivaldi", "opera"))
_COMPOSER_NAMES = frozenset(("Work with ChatGPT", "Chat with ChatGPT", "Message ChatGPT"))
_PROJECT_COMPOSER_PREFIX = "New chat in "
_HOSTS = frozenset(("chatgpt.com", "chat.openai.com"))
_UPLOAD_POLL_MS = 100
_UPLOAD_ARM_SECONDS = 2.0
_UPLOAD_TIMEOUT_SECONDS = 120.0
_UPLOAD_MAX_ANCESTORS = 6
_UPLOAD_MAX_NODES = 96
_UPLOAD_MAX_DEPTH = 6
_UPLOAD_SCAN_SECONDS = 0.025
_SEND_NAMES = frozenset(("send", "send message", "send prompt"))
_SEND_IDS = frozenset(("composer-submit-button", "send-button"))
_STOP_IDS = frozenset(("composer-stop-button", "stop-button"))
_STOP_NAMES = frozenset(("stop", "stop generating", "stop streaming"))
_ATTACHMENT_NAMES = ("remove attachment", "remove file", "remove image", "remove pasted text")
_PROCESSING_NAMES = ("uploading", "processing pasted text", "processing screenshot", "processing image", "processing attachment", "processing file")
_UPLOAD_ERROR_NAMES = (
    "upload failed", "failed to upload", "unable to upload", "error uploading",
    "file too large", "too many files", "upload cancelled", "upload canceled",
    "processing failed",
)


def _hasControlPrefix(name, prefix):
    return name == prefix or name.startswith((prefix + " ", prefix + ":", prefix + ".", prefix + "("))


def _isPastedTextLabel(name):
    """Match the browser's attachment label, not clipboard text or editor contents."""
    label = name
    for prefix in ("remove attachment", "remove file", "remove", "processing", "uploading"):
        if _hasControlPrefix(label, prefix):
            label = label[len(prefix):].strip(" .,:")
            break
    return re.fullmatch(r"pasted text(?:\s*\(\d+\))?(?:\.txt)?", label.strip(" .,:")) is not None


@dataclass(frozen=True)
class _UploadSnapshot:
    status: str = "unknown"
    attachments: int | None = None
    processing: bool = False
    button: object = field(default=None, compare=False, repr=False)
    pastedTexts: int | None = None
    processingText: bool = False


@dataclass
class _UploadCycle:
    """A paste may start a busy cycle; an idle disabled button proves nothing."""

    started: float
    announcedUploading: bool = False
    done: bool = False
    baselineAttachments: int | None = None
    baselinePastedTexts: int | None = None
    textFile: bool = False
    observedProcessing: bool = False
    inputSerial: int = 0
    cancelSerial: int = 0
    documentIdentity: object = None

    def observe(self, status, now, evidence=False, attachmentAdded=False, textFile=False):
        if self.done:
            return None
        elapsed = now - self.started
        if status == "cancelled" or elapsed >= _UPLOAD_TIMEOUT_SECONDS:
            self.done = True
            return None
        if not self.announcedUploading and elapsed >= _UPLOAD_ARM_SECONDS:
            self.done = True
            return None
        self.textFile |= textFile
        if status == "available":
            if self.announcedUploading or attachmentAdded:
                self.done = True
                return "Upload complete"
        elif status == "unavailable" and not self.announcedUploading and evidence:
            self.announcedUploading = True
            return "Uploading text file" if self.textFile else "Uploading"
        return None


def _uploadDocumentIdentity(obj):
    """Use an existing document object; never create an interceptor or read text."""
    try:
        interceptor = getattr(obj, "_treeInterceptor", None)
        if isinstance(interceptor, weakref.ReferenceType):
            interceptor = interceptor()
        if interceptor is None:
            return None
        return id(interceptor), getattr(interceptor, "documentURL", None)
    except Exception:
        return None


def _currentUploadControl(obj):
    """Read native current state, not NVDA's potentially permissive error fallback."""
    if isinstance(obj, UIA):
        element = obj.UIAElement
        name = element.currentName
        offscreen = element.currentIsOffscreen
        enabled = element.currentIsEnabled
        if not isinstance(offscreen, (bool, int)) or not isinstance(enabled, (bool, int)):
            raise LookupError("UIA current state unavailable")
        visible = not bool(offscreen)
    elif isinstance(obj, IAccessible):
        native = obj.IAccessibleObject
        child = obj.IAccessibleChildID
        name = native.accName(child)
        state = native.accState(child)
        if not isinstance(state, int):
            raise LookupError("IAccessible current state unavailable")
        visible = not bool(state & (oleacc.STATE_SYSTEM_INVISIBLE | oleacc.STATE_SYSTEM_OFFSCREEN))
        enabled = not bool(state & oleacc.STATE_SYSTEM_UNAVAILABLE)
    else:
        raise LookupError("Unsupported accessibility provider")
    return " ".join((name or "").split()).casefold(), visible, bool(enabled)


def _uploadButtonKind(obj, name):
    try:
        if isinstance(obj, UIA):
            identifier = obj.UIAAutomationId
        else:
            attributes = obj.IA2Attributes
            identifier = attributes.get("id") or attributes.get("data-testid")
    except Exception:
        identifier = None
    if name in _STOP_NAMES or identifier in _STOP_IDS:
        return "stop"
    if name in _SEND_NAMES or identifier in _SEND_IDS:
        return "send"
    return None


def _freshUploadObject(obj):
    # NVDA relation properties can be cached for an event-pump iteration.
    # Clearing this object's property cache refreshes parent/child/sibling
    # discovery without globally invalidating unrelated accessibility objects.
    invalidate = getattr(obj, "invalidateCache", None)
    if invalidate is not None:
        invalidate()
    return obj


def _composerSendSnapshot(composer):
    """Inspect bounded sibling branches around the composer, never its text tree.

    No whole-page search and no saved Send object: Chromium may replace the
    button when processing begins/ends. A truncated or failed scan is unknown.
    """
    started = perf_counter()
    visits = 0
    attachments = 0
    pastedTexts = 0
    processing = False
    processingText = False
    statuses = []
    buttons = []
    branch = composer
    try:
        rootHandle = composer.windowHandle
        ancestors = []
        for _ in range(_UPLOAD_MAX_ANCESTORS):
            parent = _freshUploadObject(branch).parent
            if parent is None or parent is branch:
                break
            _freshUploadObject(parent)
            if parent.role in (controlTypes.Role.DOCUMENT, controlTypes.Role.WINDOW):
                break
            if parent.windowHandle != rootHandle:
                break
            ancestors.append(parent)
            if parent.role == controlTypes.Role.FORM:
                break
            branch = parent
        hasForm = bool(ancestors and ancestors[-1].role == controlTypes.Role.FORM)
        branch = composer
        for parent in ancestors:
            # Walking siblings avoids materializing an unbounded children list.
            pending = [(parent.firstChild, 0)]
            # Keep wrappers alive: id() alone can be reused after a transient
            # provider wrapper is garbage-collected during the same scan.
            seen = {}
            while pending:
                node, depth = pending.pop()
                if node is None:
                    continue
                visits += 1
                if visits > _UPLOAD_MAX_NODES or perf_counter() - started > _UPLOAD_SCAN_SECONDS:
                    return _UploadSnapshot()
                marker = id(node)
                if marker in seen:
                    return _UploadSnapshot()
                seen[marker] = node
                _freshUploadObject(node)
                following = node.next
                if following is not None:
                    pending.append((following, depth))
                if node is branch or node == branch:
                    continue
                if node.windowHandle != rootHandle:
                    continue
                role = node.role
                if role in (controlTypes.Role.EDITABLETEXT, controlTypes.Role.DOCUMENT, controlTypes.Role.WINDOW):
                    continue
                if role in (
                    controlTypes.Role.BUTTON, controlTypes.Role.ALERT,
                    controlTypes.Role.STATUSBAR, controlTypes.Role.PROGRESSBAR,
                    controlTypes.Role.STATICTEXT,
                ):
                    name, visible, enabled = _currentUploadControl(node)
                    if not visible:
                        continue
                    if any(phrase in name for phrase in _UPLOAD_ERROR_NAMES):
                        return _UploadSnapshot("cancelled", attachments, processing)
                    if any(_hasControlPrefix(name, phrase) for phrase in _PROCESSING_NAMES):
                        processing = True
                        processingText |= _isPastedTextLabel(name)
                    if role == controlTypes.Role.BUTTON:
                        kind = _uploadButtonKind(node, name)
                        if kind == "stop":
                            return _UploadSnapshot("cancelled", attachments, processing)
                        if kind == "send":
                            statuses.append("available" if enabled else "unavailable")
                            buttons.append(node)
                        if any(_hasControlPrefix(name, prefix) for prefix in _ATTACHMENT_NAMES):
                            attachments += 1
                            pastedTexts += int(_isPastedTextLabel(name))
                    # Controls themselves cannot contain the sibling Send button.
                    continue
                if depth < _UPLOAD_MAX_DEPTH:
                    child = node.firstChild
                    if child is not None:
                        pending.append((child, depth + 1))
                elif node.firstChild is not None:
                    return _UploadSnapshot()
            if statuses and not hasForm:
                # Two apparent Send controls are ambiguous, even if states agree.
                status = statuses[0] if len(statuses) == 1 else "unknown"
                return _UploadSnapshot(status, attachments, processing, buttons[0] if len(buttons) == 1 else None, pastedTexts, processingText)
            branch = parent
        status = statuses[0] if len(statuses) == 1 else "unknown"
        return _UploadSnapshot(status, attachments, processing, buttons[0] if len(buttons) == 1 else None, pastedTexts, processingText)
    except Exception:
        return _UploadSnapshot()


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
        self._composerUpload = None
        self._composerUploadTimer = None
        self._composerBaselineTimer = None
        self._composerUploadBaseline = None
        self._composerUploadBaselineAt = None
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
        self._cancelComposerUpload()
        super().event_loseFocus()

    def event_gainFocus(self):
        super().event_gainFocus()
        runtime = _runtime
        if runtime is None:
            return
        previous = runtime.pendingUploadOverlay() if runtime.pendingUploadOverlay else None
        if previous is not None and previous is not self:
            previous._cancelComposerUpload()
        runtime.pendingUploadOverlay = weakref.ref(self)
        self._cancelComposerUpload()
        self._composerUploadBaseline = None
        self._composerUploadBaselineAt = None
        # A baseline distinguishes an added attachment from an empty/no-op paste.
        # This runs after focus reporting, not in the keyboard input hook.
        self._composerBaselineTimer = core.callLater(0, self._sampleComposerUploadBaseline)

    def _sampleComposerUploadBaseline(self):
        self._composerBaselineTimer = None
        if self._uploadIsCurrent():
            self._composerUploadBaseline = _composerSendSnapshot(self)
            self._composerUploadBaselineAt = perf_counter()

    def _cancelComposerUpload(self):
        cycle = self._composerUpload
        if cycle is not None:
            cycle.done = True
        self._composerUpload = None
        for attribute in ("_composerUploadTimer", "_composerBaselineTimer"):
            timer = getattr(self, attribute, None)
            setattr(self, attribute, None)
            if timer is not None:
                timer.Stop()

    def _uploadIsCurrent(self, cycle=None):
        runtime = _runtime
        if runtime is None:
            return False
        if cycle is not None and self._composerUpload is not cycle:
            return False
        try:
            if (
                api.getFocusObject() is not self
                or eventHandler.isPendingEvents("gainFocus")
                or winUser.getForegroundWindow() != self._composerRoot
            ):
                return False
            if cycle is not None:
                if getattr(runtime, "uploadCancelSerial", 0) > cycle.cancelSerial:
                    return False
                if cycle.documentIdentity is not None and _uploadDocumentIdentity(self) != cycle.documentIdentity:
                    return False
            return True
        except Exception:
            return False

    def script_composerPaste(self, gesture):
        """Forward the native paste once and observe Send without reading clipboard data."""
        self._cancelComposerMove()
        runtime = _runtime
        serial = getattr(gesture, "_composerInputSerial", None)
        started = perf_counter()
        # Capture the current attachment count before native paste. The
        # focus-time count may predate removal of the previous attachment.
        baseline = _composerSendSnapshot(self)
        # NVDA's EditableText has no paste script. These are the native browser
        # paste gestures; do not call clipboard APIs or synthesize extra keys.
        gesture.send()
        if runtime is None or serial != runtime.inputSerial:
            return
        self._startComposerUpload(started, baseline)

    def _startComposerUpload(self, started, baseline):
        self._cancelComposerUpload()
        runtime = _runtime
        if runtime is None or not self._uploadIsCurrent():
            return
        previous = runtime.pendingUploadOverlay() if runtime.pendingUploadOverlay else None
        if previous is not None and previous is not self:
            previous._cancelComposerUpload()
        runtime.pendingUploadOverlay = weakref.ref(self)
        identity = _uploadDocumentIdentity(self)
        cycle = _UploadCycle(
            started=started,
            baselineAttachments=baseline.attachments,
            baselinePastedTexts=baseline.pastedTexts,
            inputSerial=runtime.inputSerial,
            cancelSerial=getattr(runtime, "uploadCancelSerial", 0),
            documentIdentity=identity,
        )
        runtime._attachmentWatch.clear(identity)
        self._composerUpload = cycle
        self._composerUploadTimer = core.callLater(_UPLOAD_POLL_MS, self._pollComposerUpload, cycle)

    def _pollComposerUpload(self, cycle):
        if self._composerUpload is not cycle:
            return
        self._composerUploadTimer = None
        if not self._uploadIsCurrent(cycle):
            self._cancelComposerUpload()
            return
        runtime = _runtime
        if not cycle.announcedUploading and runtime.uploadInputSerial > cycle.inputSerial:
            # Later ordinary typing must not turn an empty paste into an upload.
            self._cancelComposerUpload()
            return
        snapshot = _composerSendSnapshot(self)
        if not self._uploadIsCurrent(cycle):
            self._cancelComposerUpload()
            return
        self._composerUploadBaseline = snapshot
        self._composerUploadBaselineAt = perf_counter()
        attachmentAdded = (
            cycle.baselineAttachments is not None
            and snapshot.attachments is not None
            and snapshot.attachments > cycle.baselineAttachments
        )
        pastedTextAdded = (
            cycle.baselinePastedTexts is not None
            and snapshot.pastedTexts is not None
            and snapshot.pastedTexts > cycle.baselinePastedTexts
        )
        evidence = snapshot.processing or cycle.observedProcessing or attachmentAdded
        # A disabled Send button alone is normal for an empty composer.
        status = "unavailable" if snapshot.processing and snapshot.status != "cancelled" else snapshot.status
        message = cycle.observe(
            status, perf_counter(), evidence=evidence, attachmentAdded=attachmentAdded,
            textFile=snapshot.processingText or pastedTextAdded,
        )
        if message is not None:
            # Commit the transition before requesting speech, so a provider or
            # speech exception cannot duplicate an announcement on the next poll.
            try:
                speech.speakMessage(message)
            except Exception:
                log.debug("GPT_COMPOSER upload: speech request unavailable")
        if cycle.done:
            self._cancelComposerUpload()
        elif self._uploadIsCurrent(cycle):
            self._composerUploadTimer = core.callLater(_UPLOAD_POLL_MS, self._pollComposerUpload, cycle)
        else:
            self._cancelComposerUpload()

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


@dataclass
class _AttachmentWatch:
    pending: dict = field(default_factory=dict)

    def clear(self, context):
        for key in tuple(self.pending):
            if key[0] == context:
                del self.pending[key]

    def observe(self, context, name, now):
        for key, started in list(self.pending.items()):
            if now - started >= _UPLOAD_TIMEOUT_SECONDS:
                del self.pending[key]
        if any(phrase in name for phrase in _UPLOAD_ERROR_NAMES):
            self.clear(context)
            return None
        for prefix in (*_PROCESSING_NAMES, "processing"):
            if _hasControlPrefix(name, prefix):
                label = name[len(prefix):].strip(" .,:")
                if not label and prefix.startswith("processing "):
                    label = prefix[len("processing "):]
                textFile = _isPastedTextLabel(name)
                if not label or (prefix == "processing" and "." not in label and not textFile):
                    return None
                if textFile:
                    label = "pasted text"
                key = (context, label)
                if key not in self.pending:
                    self.pending[key] = now
                    return "Uploading text file" if textFile else "Uploading"
                return None
        for suffix in (" upload complete", " uploaded", " ready"):
            if name.endswith(suffix):
                key = (context, name[:-len(suffix)].rstrip(" ,:."))
                if key in self.pending:
                    del self.pending[key]
                    return "Upload complete"
        return None

    def buttonShown(self, context, name, now):
        if not any(_hasControlPrefix(name, prefix) for prefix in _ATTACHMENT_NAMES):
            return None
        matches = [key for key, started in self.pending.items()
                   if key[0] == context and 0 <= now - started < _UPLOAD_TIMEOUT_SECONDS]
        if len(matches) != 1:
            return None
        key = matches[0]
        if name not in _ATTACHMENT_NAMES and not (key[1] == "pasted text" and _isPastedTextLabel(name)) and not any(
            name == prefix + " " + key[1] for prefix in _ATTACHMENT_NAMES
        ):
            return None
        del self.pending[key]
        return "Upload complete"


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        global _runtime
        self.inputSerial = 0
        self.pendingOverlay = None
        self.pendingUploadOverlay = None
        self.uploadCancelSerial = 0
        self.uploadInputSerial = 0
        self.attachmentPasteSerial = 0
        self.attachmentObservedPaste = 0
        self._attachmentWatch = _AttachmentWatch()
        _runtime = self
        inputCore.decide_executeGesture.register(self._observeInput)
        log.info("GPT_COMPOSER %s: asynchronous UIA/IA2 caret implementation loaded", VERSION)

    def _observeInput(self, gesture):
        # This can run on winInputHook. No accessibility, timers, speech or waits.
        self.inputSerial += 1
        gesture._composerInputSerial = self.inputSerial
        gesture._composerInputStarted = perf_counter()
        key = getattr(gesture, "mainKeyName", "").lower()
        modifiers = getattr(gesture, "modifierNames", ())
        if (key == "v" and set(modifiers) == {"control"}) or (key == "insert" and set(modifiers) == {"shift"}):
            self.attachmentPasteSerial = self.inputSerial
        if key == "escape":
            self.uploadCancelSerial = self.inputSerial
        if key not in ("enter", "numpadenter") or "shift" in modifiers:
            self.uploadInputSerial = self.inputSerial
        return True

    def _pollAttachmentSend(self, composer, identity, pending, cancelSerial, sawDisabled=False):
        # Work with the editor even when the caret/paste overlay did not attach.
        if _runtime is not self or cancelSerial != self.uploadCancelSerial:
            return
        if (not any(self._attachmentWatch.pending.get(key) == stamp for key, stamp in pending)
                or perf_counter() - pending[0][1] >= _UPLOAD_TIMEOUT_SECONDS):
            return
        try:
            focus = api.getFocusObject()
            if (_uploadDocumentIdentity(focus) != identity
                    or winUser.getForegroundWindow() != winUser.getAncestor(composer.windowHandle, winUser.GA_ROOT)):
                return
            snapshot = _composerSendSnapshot(composer)
            if snapshot.status == "cancelled":
                return
            singleText = len(pending) == 1 and pending[0][0][1] == "pasted text"
            if (snapshot.status == "available" and not snapshot.processing
                    and (sawDisabled or snapshot.attachments == 1 and len(pending) == 1
                         or singleText and bool(snapshot.pastedTexts))):
                for key, stamp in pending:
                    if self._attachmentWatch.pending.get(key) == stamp:
                        del self._attachmentWatch.pending[key]
                speech.speakMessage("Upload complete" if singleText or snapshot.attachments == 1 and len(pending) == 1
                                    else "Ready to send")
                return
            core.callLater(_UPLOAD_POLL_MS, self._pollAttachmentSend, composer, identity,
                           pending, cancelSerial, sawDisabled or snapshot.status == "unavailable")
        except Exception:
            log.debug("GPT_COMPOSER attachment Send state unavailable")

    def _observeAttachment(self, obj, shown=False):
        try:
            if obj.appModule.appName.lower() not in _BROWSERS:
                return
            isButton = shown and obj.role == controlTypes.Role.BUTTON
            if not isButton and obj.role not in (
                controlTypes.Role.ALERT, controlTypes.Role.STATUSBAR,
                controlTypes.Role.PROGRESSBAR, controlTypes.Role.STATICTEXT,
            ):
                return
            if winUser.getForegroundWindow() != winUser.getAncestor(obj.windowHandle, winUser.GA_ROOT):
                return
            identity = _uploadDocumentIdentity(obj)
            if not identity or not identity[1]:
                return
            url = urlsplit(identity[1])
            if url.scheme != "https" or url.hostname not in _HOSTS:
                return
            name, visible, enabled = _currentUploadControl(obj)
            if visible:
                overlay = self.pendingUploadOverlay() if self.pendingUploadOverlay else None
                cycle = overlay._composerUpload if overlay is not None else None
                if cycle is not None and not cycle.done and cycle.documentIdentity == identity:
                    if not isButton and any(_hasControlPrefix(name, prefix) for prefix in _PROCESSING_NAMES):
                        cycle.observedProcessing = True
                        cycle.textFile |= _isPastedTextLabel(name)
                    return  # The overlay owns speech for this paste.
                if not isButton and self.attachmentObservedPaste != self.attachmentPasteSerial:
                    self.attachmentObservedPaste = self.attachmentPasteSerial
                    self._attachmentWatch.clear(identity)
                if isButton:
                    focus = api.getFocusObject()
                    if not (enabled and focus and _uploadDocumentIdentity(focus) == identity
                            and focus.role == controlTypes.Role.EDITABLETEXT):
                        return
                    send = _composerSendSnapshot(focus)
                    if send.status != "available" or send.processing:
                        return
                    message = self._attachmentWatch.buttonShown(identity, name, perf_counter())
                else:
                    message = self._attachmentWatch.observe(identity, name, perf_counter())
                if message in ("Uploading", "Uploading text file"):
                    composer = api.getFocusObject()
                    if (composer and composer.role == controlTypes.Role.EDITABLETEXT
                            and _uploadDocumentIdentity(composer) == identity
                            and cycle is None):
                        pending = tuple((key, stamp) for key, stamp in self._attachmentWatch.pending.items()
                                        if key[0] == identity)
                        if pending:
                            core.callLater(_UPLOAD_POLL_MS, self._pollAttachmentSend, composer, identity,
                                           pending, self.uploadCancelSerial)
                if message:
                    speech.speakMessage(message)
        except Exception:
            log.debug("GPT_COMPOSER attachment status unavailable")

    def event_stateChange(self, obj, nextHandler):
        nextHandler()
        try:
            if obj.role != controlTypes.Role.BUTTON or obj.appModule.appName.lower() not in _BROWSERS:
                return
            name, visible, enabled = _currentUploadControl(obj)
            if not visible or not enabled or _uploadButtonKind(obj, name) != "send":
                return
            focus = api.getFocusObject()
            identity = _uploadDocumentIdentity(obj)
            if (not identity or not identity[1] or focus.role != controlTypes.Role.EDITABLETEXT
                    or _uploadDocumentIdentity(focus) != identity
                    or winUser.getForegroundWindow() != winUser.getAncestor(obj.windowHandle, winUser.GA_ROOT)
                    or self.attachmentObservedPaste != self.attachmentPasteSerial):
                return
            url = urlsplit(identity[1])
            if url.scheme != "https" or url.hostname not in _HOSTS:
                return
            now = perf_counter()
            matches = [key for key, started in self._attachmentWatch.pending.items()
                       if key[0] == identity and 0 <= now - started < _UPLOAD_TIMEOUT_SECONDS]
            if len(matches) == 1:
                del self._attachmentWatch.pending[matches[0]]
                overlay = self.pendingUploadOverlay() if self.pendingUploadOverlay else None
                if overlay is focus:
                    overlay._cancelComposerUpload()
                speech.speakMessage("Upload complete")
        except Exception:
            log.debug("GPT_COMPOSER Send state event unavailable")

    def event_liveRegionChange(self, obj, nextHandler):
        nextHandler()
        self._observeAttachment(obj)

    def event_nameChange(self, obj, nextHandler):
        nextHandler()
        self._observeAttachment(obj)

    def event_show(self, obj, nextHandler):
        nextHandler()
        self._observeAttachment(obj, shown=True)

    def chooseNVDAObjectOverlayClasses(self, obj, clsList):
        if _isComposer(obj):
            clsList.insert(0, ChatGPTComposerRepairOverlay)

    def terminate(self):
        global _runtime
        inputCore.decide_executeGesture.unregister(self._observeInput)
        if _runtime is self:
            _runtime = None
        pending = self.pendingOverlay() if self.pendingOverlay else None
        if pending is not None:
            pending._cancelComposerMove()
        self.pendingOverlay = None
        upload = self.pendingUploadOverlay() if self.pendingUploadOverlay else None
        if upload is not None:
            upload._cancelComposerUpload()
        self.pendingUploadOverlay = None
        super().terminate()

