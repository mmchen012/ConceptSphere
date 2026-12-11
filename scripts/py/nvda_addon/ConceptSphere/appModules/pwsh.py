# pwsh.py - NVDA appModule for PowerShell console behavior
#
# Keeps PowerShell-specific prompt recovery out of the global focus plugin.
# The global plugin exposes only application-agnostic extension hooks.

import ctypes
from ctypes import wintypes
import re
import time

import api
import appModuleHandler
import controlTypes
import core
import speech
import textInfos
import winUser
from logHandler import log

try:
    from speech.extensions import filter_speechSequence as _speechSequenceFilter
except ImportError:
    _speechSequenceFilter = None


PROMPT_RE = re.compile(
    r"^\s*(?:(?:\([^\r\n)]*\))\s+)*PS\s+.+>\s*$",
    re.IGNORECASE,
)
PROMPT_COMMAND_RE = re.compile(
    r"^\s*(?P<prompt>(?:(?:\([^\r\n)]*\))\s+)*PS\s+[^>\r\n]+>)\s*(?P<command>.*)$",
    re.IGNORECASE,
)
CLEAR_COMMANDS = frozenset(("clear", "cls", "clear-host"))
FOCUS_PROMPT_RETRY_MS = 50
FOCUS_PROMPT_MAX_ATTEMPTS = 20
CLEAR_PROMPT_RETRY_MS = 80
CLEAR_PROMPT_MAX_ATTEMPTS = 15
EXECUTABLE_TITLE_CONTEXT_MAX_AGE_SEC = 2.5
STARTUP_FOCUS_SPEECH_WINDOW_SEC = 4.0
TITLE_MAINTENANCE_INTERVAL_MS = 750
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


def _plain_strings(sequence):
    return [item for item in (sequence or []) if isinstance(item, str)]


def _normalize(text):
    return " ".join((text or "").split()).strip().casefold()


def _friendly_powershell_executable_title(text):
    """Return a short title only when *text* is a PowerShell executable caption.

    Examples:
      C:\\Program Files\\WindowsApps\\...\\pwsh.exe
        -> PowerShell
      Administrator: C:\\...\\pwsh.exe
        -> Administrator: PowerShell

    Ordinary/custom console titles are deliberately left untouched.
    """
    value = (text or "").strip()
    if not value:
        return ""

    admin_prefix = ""
    administrator = "administrator:"
    if value.casefold().startswith(administrator):
        admin_prefix = "Administrator: "
        value = value[len(administrator):].strip()

    # Console captions can occasionally quote the executable path.
    candidate = value.strip().strip('"').strip()
    if not candidate:
        return ""

    normalized = candidate.replace("/", "\\")
    basename = normalized.rsplit("\\", 1)[-1].casefold()

    # Be intentionally narrow: consume only a bare executable name or an
    # actual path ending in the PowerShell executable.  A custom title merely
    # containing "pwsh.exe" is not classified as an executable caption.
    path_like = (
        "\\" in normalized
        or (len(normalized) >= 2 and normalized[1] == ":")
        or normalized.startswith("\\\\")
    )

    if basename == "pwsh.exe" and (path_like or normalized.casefold() == "pwsh.exe"):
        return admin_prefix + "PowerShell"
    if basename == "powershell.exe" and (
        path_like or normalized.casefold() == "powershell.exe"
    ):
        return admin_prefix + "Windows PowerShell"
    return ""




def _powershell_product_version(obj):
    """Return a concise PowerShell product version such as ``7.6.4``.

    ``obj`` is normally an NVDA terminal/window object, but the background title
    maintenance loop deliberately passes the AppModule itself because the
    terminal may not be focused. Support both forms so background maintenance
    never degrades ``PowerShell 7.6.4`` back to plain ``PowerShell``.
    """
    if isinstance(obj, appModuleHandler.AppModule):
        module = obj
    else:
        module = getattr(obj, "appModule", None) if obj is not None else None
    raw = str(getattr(module, "productVersion", "") or "").strip()
    if not raw:
        return ""
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?", raw)
    if not match:
        return ""
    parts = [part for part in match.groups(default="0")]
    # PowerShell 7's file product version is normally 7.6.4.0; the user-facing
    # banner is 7.6.4. Keep major/minor/patch and discard only the fourth field.
    return ".".join(parts[:3])


def _process_is_elevated(pid):
    """Return True when *pid* has an elevated Windows access token."""
    pid = int(pid or 0)
    if not pid:
        return False
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    process_handle = None
    token_handle = wintypes.HANDLE()
    try:
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        process_handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            pid,
        )
        if not process_handle:
            return False

        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(token_handle)):
            return False

        elevation = _TOKEN_ELEVATION()
        returned = wintypes.DWORD()
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        if not advapi32.GetTokenInformation(
            token_handle,
            TOKEN_ELEVATION_CLASS,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(returned),
        ):
            return False
        return bool(elevation.TokenIsElevated)
    except Exception:
        return False
    finally:
        if token_handle:
            try:
                kernel32.CloseHandle(token_handle)
            except Exception:
                pass
        if process_handle:
            try:
                kernel32.CloseHandle(process_handle)
            except Exception:
                pass


def _canonical_powershell_title(obj, raw_title):
    """Return a stable canonical title for PowerShell-owned generic captions.

    We intentionally rewrite only captions PowerShell/conhost itself is known to
    use: the executable path, plain ``PowerShell``, or a PowerShell+version title.
    User/application-defined titles such as ``ATLAS IDE Terminal`` are left alone.
    """
    raw = str(raw_title or "").strip()
    if not raw:
        return ""

    base = _friendly_powershell_executable_title(raw)
    raw_fold = raw.casefold()

    # PowerShell commonly resets the console caption back to plain "PowerShell"
    # after startup.  Accept that narrow native caption (and our own canonical
    # form) so the title remains useful while the window is in the background
    # and therefore while Windows builds the Alt+Tab task-switcher list.
    generic_match = re.fullmatch(
        r"(?:administrator\s*:?\s*)?powershell(?:\s+\d+(?:\.\d+){1,3})?",
        raw,
        flags=re.IGNORECASE,
    )
    if not base and generic_match:
        base = "PowerShell"
    if not base:
        return ""

    # Strip legacy punctuation/prefix; the canonical caption below owns the
    # elevation wording.
    base_fold = base.casefold()
    if base_fold.startswith("administrator:"):
        base = base.split(":", 1)[1].strip()
    if base.casefold().startswith("administrator "):
        base = base[len("administrator "):].strip()

    version = _powershell_product_version(obj)
    if version:
        base = f"PowerShell {version}"
    else:
        base = "PowerShell"

    try:
        pid = int(getattr(obj, "processID", 0) or 0)
    except Exception:
        pid = 0
    raw_says_admin = bool(
        re.match(r"^administrator\s*:?\s+", raw, flags=re.IGNORECASE)
    )
    elevated = raw_says_admin or _process_is_elevated(pid)
    return ("Administrator " if elevated else "") + base

def _win32_window_text(hwnd):
    """Read a top-level Win32 caption without depending on NVDA object caching."""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return ""
    try:
        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        buffer = ctypes.create_unicode_buffer(max(length + 32, 256))
        user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return buffer.value or ""
    except Exception:
        return ""


def _sanitize_powershell_hwnd(hwnd, metadata_obj, source):
    """Keep a PowerShell-owned generic Win32 caption canonical."""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False

    raw_title = _win32_window_text(hwnd)
    friendly_title = _canonical_powershell_title(metadata_obj, raw_title)
    if not friendly_title:
        return False

    # Already canonical.  Avoid SetWindowTextW because that would create a
    # needless name-change event.
    if raw_title.strip() == friendly_title:
        return False

    try:
        user32 = ctypes.windll.user32
        if not bool(user32.SetWindowTextW(hwnd, friendly_title)):
            log.debugWarning(
                "PowerShell appModule could not canonicalize window caption: "
                "source=%s hwnd=%s raw=%r friendly=%r",
                source,
                hwnd,
                raw_title,
                friendly_title,
            )
            return False
    except Exception:
        log.debugWarning(
            "PowerShell appModule failed canonicalizing window caption: "
            "source=%s hwnd=%s raw=%r friendly=%r",
            source,
            hwnd,
            raw_title,
            friendly_title,
            exc_info=True,
        )
        return False

    try:
        app = getattr(metadata_obj, "appModule", None)
        if app is None and isinstance(metadata_obj, appModuleHandler.AppModule):
            app = metadata_obj
        if app is not None:
            app._suppressedExecutableTitle = (
                hwnd,
                friendly_title,
                time.monotonic(),
            )
    except Exception:
        pass

    log.info(
        "PowerShell appModule canonicalized window caption: "
        "source=%s hwnd=%s raw=%r friendly=%r",
        source,
        hwnd,
        raw_title,
        friendly_title,
    )
    return True


def _sanitize_powershell_window_caption(obj, source):
    """Canonicalize the root PowerShell console caption for an NVDA object."""
    return _sanitize_powershell_hwnd(_root_hwnd(obj), obj, source)

def _is_terminal(obj):
    if obj is None:
        return False
    try:
        terminal_role = getattr(controlTypes.Role, "TERMINAL", None)
        if terminal_role is not None and obj.role == terminal_role:
            return True
    except Exception:
        pass
    try:
        mro_names = " ".join(cls.__name__.casefold() for cls in type(obj).__mro__)
        return "terminal" in mro_names or "winconsole" in mro_names
    except Exception:
        return False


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
        GA_ROOT = 2
        root = int(winUser.getAncestor(hwnd, GA_ROOT) or 0)
        if root:
            return root
    except Exception:
        pass
    return hwnd


def _line_text(obj, position=textInfos.POSITION_CARET):
    if obj is None:
        return ""
    try:
        info = obj.makeTextInfo(position)
        info.expand(textInfos.UNIT_LINE)
        return (getattr(info, "text", "") or "").rstrip("\r\n")
    except Exception:
        return ""


def _story_text(obj):
    if obj is None:
        return ""
    try:
        info = obj.makeTextInfo(textInfos.POSITION_ALL)
        return (getattr(info, "text", "") or "").replace("\r\n", "\n")
    except Exception:
        return ""


def _prompt_from_line(line):
    text = (line or "").rstrip()
    return text.strip() if PROMPT_RE.match(text) else ""


def _executable_window_indices(sequence):
    """Identify only a PowerShell executable path with NVDA's window role."""
    strings = [(index, value) for index, value in enumerate(sequence) if isinstance(value, str)]
    for (index, value), (role_index, role) in zip(strings, strings[1:]):
        if _normalize(role).rstrip(".") != "window":
            continue
        path = re.sub(r"^administrator:\s*", "", value.strip(), flags=re.IGNORECASE).strip('"')
        if not re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", path):
            continue
        if _friendly_powershell_executable_title(value):
            yield index
            yield role_index


def _split_prompt_command_line(line):
    """Return ``(prompt, command)`` for a PowerShell prompt line.

    PowerShell launched from an activated Python/Conda environment commonly
    prepends an environment marker, for example::

        (.venv) PS D:\\Git\\atlas_ide> cls
        (base) PS C:\\> Clear-Host

    The previous parser required the line to begin with ``PS ``, so those
    normal prompt forms were invisible to both clear-command detection and
    prompt recovery. Keep the accepted prefix deliberately narrow: zero or
    more parenthesized environment markers immediately before the ordinary
    PowerShell ``PS ...>`` prompt.
    """
    text = (line or "").strip()
    match = PROMPT_COMMAND_RE.match(text)
    if not match:
        return "", ""
    prompt = (match.group("prompt") or "").strip()
    command = (match.group("command") or "").strip()
    if command.endswith(";"):
        command = command[:-1].rstrip()
    return prompt, command


def _prompt_prefix_from_command_line(line):
    """Return the PowerShell prompt prefix from a prompt+command line."""
    prompt, _command = _split_prompt_command_line(line)
    return prompt


def _command_from_line(line):
    _prompt, command = _split_prompt_command_line(line)
    return command


def _is_clear_prompt_redraw_fragment(text, expected_prompt):
    """True for an incomplete repaint of the known prompt after Clear-Host.

    WinConsole/UIA can expose a partially repainted prompt while ``cls`` is
    clearing the screen (for example ``S C:\\>`` immediately before
    ``PS C:\\>``).  Keep this deliberately tied to the exact prompt that was
    visible when Enter was pressed; unrelated PowerShell output is never
    classified as redraw chatter.
    """
    candidate = (text or "").strip()
    expected = (expected_prompt or "").strip()
    if not candidate or not expected:
        return False
    # A complete valid prompt is authoritative native speech and must pass.
    if _prompt_from_line(candidate):
        return False
    candidate_fold = candidate.casefold()
    expected_fold = expected.casefold()
    if ">" not in candidate_fold:
        return False
    # The observed race normally drops one or more leading prompt characters.
    # Prefix/substring checks also cover providers that repaint from the left.
    return (
        expected_fold.endswith(candidate_fold)
        or expected_fold.startswith(candidate_fold)
        or candidate_fold in expected_fold
    )


def _is_plain_enter(gesture):
    try:
        identifiers = [str(item).casefold() for item in (gesture.identifiers or [])]
    except Exception:
        identifiers = []
    for identifier in identifiers:
        if identifier.endswith(":enter") or identifier.endswith(":numpadenter"):
            # Modified Enter ends in +enter, not :enter.
            return True
    try:
        name = (getattr(gesture, "mainKeyName", "") or "").casefold()
        modifiers = getattr(gesture, "modifierNames", None) or []
        return name in {"enter", "numpadenter"} and not modifiers
    except Exception:
        return False


def _global_focus_bridge():
    # The deterministic-focus global plugin was renamed from
    # conceptSphereQuiet to windows_ui_enhancements. Prefer the current module
    # name, but keep the legacy import as a compatibility fallback for older
    # installations. Without this bridge the prompt recovery still finds
    # ``PS C:\\>``, but cannot submit it as the authoritative focused leaf.
    try:
        import globalPlugins.windows_ui_enhancements as quiet
        bridge = getattr(quiet, "submitAppModuleFocusCandidate", None)
        if callable(bridge):
            return bridge
    except Exception:
        pass
    try:
        import globalPlugins.conceptSphereQuiet as quiet
        bridge = getattr(quiet, "submitAppModuleFocusCandidate", None)
        return bridge if callable(bridge) else None
    except Exception:
        return None


class AppModule(appModuleHandler.AppModule):
    """PowerShell-specific prompt behavior.

    Normal window/title/context sequencing remains owned by the global focus plugin.
    This appModule resolves provider-specific PowerShell prompt details and keeps
    PowerShell-owned generic window captions canonical so Windows/NVDA Alt+Tab can
    distinguish elevated and non-elevated terminals.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._focusPromptGeneration = 0
        self._clearGeneration = 0
        self._clearState = None
        self._lastSubmittedPrompt = (0, "", 0.0)
        self._suppressedExecutableTitle = (0, "", 0.0)
        self._titleMaintenanceGeneration = 0
        self._titleMaintenanceHwnd = 0
        self._startupSpeech = None
        if _speechSequenceFilter is not None:
            _speechSequenceFilter.register(self._filter_startup_speech)
        log.info("PowerShell prompt appModule loaded for %s", getattr(self, "appName", "pwsh"))

    def terminate(self):
        if _speechSequenceFilter is not None:
            _speechSequenceFilter.unregister(self._filter_startup_speech)
        self._startupSpeech = None
        self._focusPromptGeneration += 1
        self._clearGeneration += 1
        self._clearState = None
        self._suppressedExecutableTitle = (0, "", 0.0)
        self._titleMaintenanceGeneration += 1
        self._titleMaintenanceHwnd = 0
        super().terminate()

    def _ensure_title_maintenance(self, obj, source):
        hwnd = _root_hwnd(obj)
        if not hwnd:
            return

        _sanitize_powershell_hwnd(hwnd, obj, source)

        # Each pwsh process owns one console window in this appModule. Keep its
        # generic title canonical even while it is in the background so Windows
        # Alt+Tab receives a distinct accessible item name.
        if int(self._titleMaintenanceHwnd or 0) == int(hwnd):
            return
        self._titleMaintenanceGeneration += 1
        generation = self._titleMaintenanceGeneration
        self._titleMaintenanceHwnd = int(hwnd)
        core.callLater(
            TITLE_MAINTENANCE_INTERVAL_MS,
            self._maintain_window_title,
            generation,
            int(hwnd),
        )

    def _maintain_window_title(self, generation, hwnd):
        if int(generation) != int(self._titleMaintenanceGeneration):
            return
        if int(hwnd or 0) != int(self._titleMaintenanceHwnd or 0):
            return

        try:
            user32 = ctypes.windll.user32
            if not bool(user32.IsWindow(int(hwnd))):
                self._titleMaintenanceHwnd = 0
                return
        except Exception:
            return

        # AppModule itself carries processID/productVersion, so no focused NVDA
        # object is required. _powershell_product_version explicitly accepts an
        # AppModule here, preserving the full version while the terminal is in
        # the background and Windows is constructing its Alt+Tab item.
        _sanitize_powershell_hwnd(hwnd, self, "background maintenance")
        core.callLater(
            TITLE_MAINTENANCE_INTERVAL_MS,
            self._maintain_window_title,
            generation,
            hwnd,
        )

    def event_foreground(self, obj, nextHandler):
        # Must run before nextHandler(): the global foreground transaction
        # snapshots the Win32 caption while nextHandler is executing.
        hwnd = _root_hwnd(obj)
        # Foreground, not gainFocus, owns this bounded startup filter. A
        # duplicate focus event in the same window must not clear its memory.
        now = time.monotonic()
        state = self._startupSpeech
        if hwnd and (state is None or state["hwnd"] != hwnd or now >= state["until"]):
            self._startupSpeech = {
                "hwnd": hwnd,
                "until": now + STARTUP_FOCUS_SPEECH_WINDOW_SEC,
                "prompt": "",
            }
        self._ensure_title_maintenance(obj, "foreground")
        nextHandler()
        self._schedule_focus_prompt(obj, "foreground")

    def event_gainFocus(self, obj, nextHandler):
        self._ensure_title_maintenance(obj, "gainFocus")
        nextHandler()
        if _is_terminal(obj):
            self._schedule_focus_prompt(obj, "gainFocus")

    def event_nameChange(self, obj, nextHandler):
        # PowerShell/conhost can reset the caption to plain "PowerShell" after
        # startup or later provider activity. Repair only those known generic
        # captions; custom titles are ignored by _canonical_powershell_title.
        self._ensure_title_maintenance(obj, "nameChange")
        nextHandler()

    def _schedule_focus_prompt(self, obj, source):
        self._focusPromptGeneration += 1
        generation = self._focusPromptGeneration
        target = _root_hwnd(obj)
        pid = int(getattr(obj, "processID", 0) or 0) if obj is not None else 0
        core.callLater(
            FOCUS_PROMPT_RETRY_MS,
            self._recover_focus_prompt,
            generation,
            target,
            pid,
            source,
            0,
        )

    def _current_terminal(self, target_hwnd=0, target_pid=0):
        try:
            obj = api.getFocusObject()
        except Exception:
            return None
        if not _is_terminal(obj):
            return None
        if target_hwnd and _root_hwnd(obj) not in (0, int(target_hwnd)):
            return None
        try:
            pid = int(getattr(obj, "processID", 0) or 0)
        except Exception:
            pid = 0
        if target_pid and pid not in (0, int(target_pid)):
            return None
        return obj

    def _focus_context_for_target(self, target_hwnd):
        """Return only the terminal context for the authoritative prompt.

        The global window-focus transaction already speaks the canonical
        ``Administrator PowerShell 7.6.4`` title as its title segment. Repeating
        that same title in the appModule context caused the duplicate title
        announcement immediately before ``terminal, PS C:\\>``.
        """
        return ["terminal"]

    def _find_focus_prompt(self, obj):
        # First prefer the actual caret line.
        prompt = _prompt_from_line(_line_text(obj, textInfos.POSITION_CARET))
        if prompt:
            return prompt

        # Console providers can temporarily expose the banner/title as the caret
        # line while the prompt is already present in the screen buffer. For a
        # foreground/focus handoff, the newest prompt in the story is therefore
        # the best deterministic fallback.
        story = _story_text(obj)
        for line in reversed(story.split("\n")):
            prompt = _prompt_from_line(line)
            if prompt:
                return prompt
        return ""

    def _recover_focus_prompt(self, generation, target_hwnd, target_pid, source, attempt):
        if generation != self._focusPromptGeneration:
            return
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if target_hwnd and foreground != int(target_hwnd):
            return

        obj = self._current_terminal(target_hwnd, target_pid)
        if obj is not None:
            prompt = self._find_focus_prompt(obj)
            if prompt:
                now = time.monotonic()
                old_hwnd, old_prompt, old_at = self._lastSubmittedPrompt
                duplicate = (
                    int(old_hwnd) == int(target_hwnd)
                    and _normalize(old_prompt) == _normalize(prompt)
                    and now - float(old_at) < 0.5
                )
                if not duplicate:
                    bridge = _global_focus_bridge()
                    focus_context = self._focus_context_for_target(target_hwnd)
                    if bridge is not None and bridge(
                        obj,
                        [prompt],
                        context_sequence=focus_context,
                        source="PowerShell %s prompt" % source,
                    ):
                        self._lastSubmittedPrompt = (target_hwnd, prompt, now)
                        # The title has already been spoken by the global title
                        # segment; never carry it into a later prompt handoff.
                        self._suppressedExecutableTitle = (0, "", 0.0)
                        log.info(
                            "PowerShell appModule submitted authoritative prompt: "
                            "source=%s hwnd=%s attempt=%s prompt=%r",
                            source,
                            target_hwnd,
                            attempt,
                            prompt,
                        )
                        return

        if attempt < FOCUS_PROMPT_MAX_ATTEMPTS:
            core.callLater(
                FOCUS_PROMPT_RETRY_MS,
                self._recover_focus_prompt,
                generation,
                target_hwnd,
                target_pid,
                source,
                attempt + 1,
            )

    # ------------------------------------------------------------------
    # Generic extension hooks called by conceptSphereQuiet. Their names are
    # intentionally application-neutral; the global plugin contains no knowledge
    # of PowerShell commands or prompt syntax.

    def _filter_startup_speech(self, speechSequence, **kwargs):
        """Remove only the two PowerShell startup repeats, including replays."""
        state = self._startupSpeech
        if state is None:
            return speechSequence
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            return speechSequence
        if foreground != state["hwnd"] or time.monotonic() >= state["until"]:
            self._startupSpeech = None
            return speechSequence
        # This NVDA output filter also receives packets the global focus
        # coordinator replays directly, bypassing conceptSphereObserveSpeech.
        items = list(speechSequence)
        drop = set(_executable_window_indices(items))
        for index, item in enumerate(items):
            if index in drop or not isinstance(item, str) or "\n" in item or "\r" in item:
                continue
            prompt = _normalize(_prompt_from_line(item))
            if prompt:
                if prompt == state["prompt"]:
                    drop.add(index)
                else:
                    state["prompt"] = prompt
        if not drop:
            return items
        remaining = [item for index, item in enumerate(items) if index not in drop]
        if not any(isinstance(item, str) and item.strip() for item in remaining):
            return []
        return remaining

    def conceptSphereObserveInputGesture(self, gesture):
        # A prompt requested by a later key (Enter, review, history, etc.) is
        # not the delayed startup redraw and must be spoken normally.
        self._startupSpeech = None
        # Any new user input owns the session and cancels an older clear fallback.
        if self._clearState is not None:
            self._clearState = None
            self._clearGeneration += 1

        if not _is_plain_enter(gesture):
            return False
        obj = self._current_terminal()
        if obj is None:
            return False
        line = _line_text(obj, textInfos.POSITION_CARET)
        command = _command_from_line(line)
        if command.casefold() not in CLEAR_COMMANDS:
            return False

        self._clearGeneration += 1
        generation = self._clearGeneration
        target_hwnd = _root_hwnd(obj)
        try:
            target_pid = int(getattr(obj, "processID", 0) or 0)
        except Exception:
            target_pid = 0
        self._clearState = {
            "generation": generation,
            "hwnd": target_hwnd,
            "pid": target_pid,
            "command": command,
            "sourceLine": line.rstrip(),
            "expectedPrompt": _prompt_prefix_from_command_line(line),
        }
        core.callLater(
            CLEAR_PROMPT_RETRY_MS,
            self._report_prompt_after_clear,
            generation,
            0,
        )
        log.info(
            "PowerShell appModule armed clear prompt recovery: generation=%s "
            "command=%r hwnd=%s pid=%s",
            generation,
            command,
            target_hwnd,
            target_pid,
        )
        return False

    def conceptSphereObserveSpeech(self, sequence):
        strings = _plain_strings(sequence)

        # Fallback for older NVDA versions without an output filter. Never
        # consume an executable path printed as ordinary terminal output.
        if _speechSequenceFilter is None and len(strings) == 2 and any(
            True for _ in _executable_window_indices(strings)
        ):
            return True

        state = self._clearState
        if state is None:
            return False

        # Prefer a complete native prompt if the console manages to expose one.
        # Clear the recovery state before returning so the scheduled fallback
        # cannot speak the same prompt a second time.
        for item in strings:
            prompt = _prompt_from_line(item)
            if prompt:
                log.info(
                    "PowerShell appModule observed native post-clear prompt: "
                    "generation=%s prompt=%r",
                    state.get("generation", 0),
                    prompt,
                )
                self._clearState = None
                self._clearGeneration += 1
                return False

        # ``cls``/Clear-Host repaints the screen. WinConsole/UIA can publish an
        # intermediate prompt fragment (for example ``S C:\\>``) before the
        # final caret line stabilizes. The global speech hook treats True as
        # consumed, so swallow only fragments proven to belong to the exact
        # prompt visible when Enter was pressed. The existing retry then speaks
        # the stable prompt once.
        expected_prompt = state.get("expectedPrompt", "")
        for item in strings:
            if _is_clear_prompt_redraw_fragment(item, expected_prompt):
                log.info(
                    "PowerShell appModule suppressed transient post-clear prompt "
                    "redraw: generation=%s fragment=%r expected=%r",
                    state.get("generation", 0),
                    item,
                    expected_prompt,
                )
                return True

        return False

    def _report_prompt_after_clear(self, generation, attempt):
        state = self._clearState
        if state is None or int(state.get("generation", 0)) != int(generation):
            return
        target_hwnd = int(state.get("hwnd", 0) or 0)
        target_pid = int(state.get("pid", 0) or 0)
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if target_hwnd and foreground != target_hwnd:
            self._clearState = None
            return

        obj = self._current_terminal(target_hwnd, target_pid)
        prompt = ""
        if obj is not None:
            # For a clear redraw, do NOT scan backward through the whole story;
            # that could rediscover an old prompt before the clear has completed.
            prompt = _prompt_from_line(_line_text(obj, textInfos.POSITION_CARET))
            if not prompt:
                story = _story_text(obj)
                if story:
                    last_nonempty = ""
                    for line in reversed(story.split("\n")):
                        if line.strip():
                            last_nonempty = line
                            break
                    prompt = _prompt_from_line(last_nonempty)

        if prompt:
            self._clearState = None
            # The global speech hook delegates back to this appModule, but the
            # state is already cleared, so this cannot cancel itself or duplicate.
            speech.speak([prompt])
            log.info(
                "PowerShell appModule spoke post-clear prompt fallback: "
                "generation=%s attempt=%s prompt=%r",
                generation,
                attempt,
                prompt,
            )
            return

        if attempt < CLEAR_PROMPT_MAX_ATTEMPTS:
            core.callLater(
                CLEAR_PROMPT_RETRY_MS,
                self._report_prompt_after_clear,
                generation,
                attempt + 1,
            )
            return

        log.warning(
            "PowerShell appModule prompt recovery timed out after clear: "
            "generation=%s hwnd=%s pid=%s",
            generation,
            target_hwnd,
            target_pid,
        )
        self._clearState = None
