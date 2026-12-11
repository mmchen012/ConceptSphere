"""Announce newly delivered Windows notifications without driving its UI."""
from collections import deque
from contextlib import closing
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
import time
import unicodedata
from xml.etree import ElementTree

import api
import core
import globalPluginHandler
import globalVars
from logHandler import log
import queueHandler
from scriptHandler import script
import speech

try:
    import sqlite3
except ImportError:
    sqlite3 = None  # Some frozen NVDA builds omit the Python SQLite module.

_POLL_SECONDS = 0.20
_DUPLICATE_SECONDS = 1.5
_MIRROR_CHIME_LEAD_MS = 180
_MIRROR_HOTKEY_TTL_SECONDS = 900.0
_MIRROR_COMPLETED = re.compile(
    r"\bsynchroni[sz]ation\s+(?:(?:is(?:\s+now)?|has\s+been|was)\s+)?"
    r"(?:complete|completed|finished)\b",
    re.IGNORECASE,
)
_MAX_PAYLOAD = 65536
_FILETIME_EPOCH = 116444736000000000
_SHELL = {"explorer", "shellexperiencehost", "shellhost", "systemsettings", "startmenuexperiencehost"}
_SECURE = {"lockapp", "logonui", "consent", "credentialuibroker"}
_CENTER = re.compile(r"\b(?:notification|action|calendar) cent(?:er|re)\b|通知中心", re.IGNORECASE)
_MIRROR = re.compile(r"\bmirror[\s-]*folder(?:[\s-]*sync)?\b", re.IGNORECASE)
_SYNC = re.compile(
    r"\bsynchroni[sz]ation\s+(?:(?:has\s+been|is\s+now|was)\s+)?(started|finished)\b",
    re.IGNORECASE,
)
_TOUCH = re.compile(
    r"\b(?:touch[\s-]*(?:screen|panel|function)|touch)\s*(?:function|input)?\s*"
    r"(?:(?:is\s+)?(?:now\s+)?(?:turned\s+)?|[:–-]\s*)(on|off|enabled|disabled)\b",
    re.IGNORECASE,
)
_TOAST_AUTOMATION = {"toast", "toastcontent", "toastview", "toastwindow", "toastpresenter", "toastnotification"}
_QUERY = """
    SELECT n.ArrivalTime, n.rowid,
           CASE WHEN length(n.Payload) <= 65536 THEN n.Payload END,
           h.PrimaryId
      FROM Notification AS n
      LEFT JOIN NotificationHandler AS h ON n.HandlerId = h.RecordId
     WHERE n.Type COLLATE NOCASE IN ('toast', 'toastCondensed')
       AND (n.ArrivalTime > ?1 OR (n.ArrivalTime = ?1 AND n.rowid > ?2))
     ORDER BY n.ArrivalTime, n.rowid
     LIMIT 32
"""


def _filetime_now():
    return _FILETIME_EPOCH + time.time_ns() // 100


def _text(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _key(value):
    return " ".join("".join(c if c.isalnum() else " " for c in value.casefold()).split())


def _value(obj, attribute, default=""):
    try:
        return getattr(obj, attribute, default)
    except Exception:
        return default


def _app_name(obj):
    return _text(_value(_value(obj, "appModule"), "appName")).casefold().removesuffix(".exe")


@dataclass(frozen=True)
class _Notice:
    text: str
    channel: str
    receipt: tuple | str | None = None
    special: str = ""


def _special(text, source):
    if _MIRROR.search(f"{source} {text}") and _MIRROR_COMPLETED.search(text):
        return "mirrorfolder:finished"
    mirror = _SYNC.search(text)
    if mirror and _MIRROR.search(f"{source} {text}"):
        return "mirrorfolder:" + mirror[1].casefold()
    touch = _TOUCH.search(text)
    if touch and ("vaio" in source.casefold() or _TOUCH.fullmatch(text.strip(" .:!?"))):
        return "touchscreen:" + ("on" if touch[1].casefold() in {"on", "enabled"} else "off")
    return ""


def _native_toast(app, automation_id, type_names="", activity_id=""):
    # Do not generalize UIA web live regions, tooltips, or dialog alerts.
    identity = _key(type_names).split()
    if any(x in {"toast", "toastwin10", "toastwin11", "notificationtoast"} for x in identity):
        return app in _SHELL
    aid = _key(automation_id).replace(" ", "")
    activity = _key(activity_id).replace(" ", "")
    if app and app not in _SHELL:
        return False
    return aid in _TOAST_AUTOMATION or (app in _SHELL and activity.startswith(("toast", "notificationtoast")))


def _uia_notice(text, channel, *, app="", name="", automation_id="", type_names="", activity_id=""):
    text = _text(text)
    if not text:
        return None
    app, name, automation_id, type_names, activity_id = map(
        _text, (app, name, automation_id, type_names, activity_id)
    )
    special = _special(text, " ".join((app, name, automation_id, activity_id)))
    if not special and not _native_toast(app, automation_id, type_names, activity_id):
        return None
    return _Notice(text, channel, activity_id or None, special)


def _xml_name(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _toast_text(payload):
    if isinstance(payload, bytes):
        if not payload or len(payload) > _MAX_PAYLOAD:
            return ""
        try:
            if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
                payload = payload.decode("utf-16")
            elif payload.startswith(b"<\0"):
                payload = payload.decode("utf-16-le")
            elif payload.startswith(b"\0<"):
                payload = payload.decode("utf-16-be")
            else:
                payload = payload.decode("utf-8-sig")
        except UnicodeError:
            return ""
    if not isinstance(payload, str) or not payload or len(payload) > _MAX_PAYLOAD:
        return ""
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", payload, re.IGNORECASE):
        return ""
    try:
        root = ElementTree.fromstring(payload)
    except (ValueError, ElementTree.ParseError):
        return ""
    if _xml_name(root.tag) != "toast":
        return ""
    chunks = []
    for child in root:
        if _xml_name(child.tag) != "visual":
            continue
        for element in child.iter():
            if _xml_name(element.tag) != "text":
                continue
            value = _text("".join(element.itertext()))
            if value and value not in chunks:
                chunks.append(value)
    result = " ".join(v if v.endswith((".", "?", "!", "。", "？", "！")) else v + "." for v in chunks)
    return result[:2500].rstrip()


class _WindowsSQLite:
    """The Windows in-box SQLite API, using only SELECT and OPEN_READONLY."""
    def __init__(self):
        lib = ctypes.CDLL(str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "winsqlite3.dll"))
        ptr, integer, wide, utf8 = ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_char_p
        params = {
            "open_v2": (integer, [utf8, ctypes.POINTER(ptr), integer, utf8]),
            "close": (integer, [ptr]),
            "busy_timeout": (integer, [ptr, integer]),
            "prepare_v2": (integer, [ptr, utf8, integer, ctypes.POINTER(ptr), ptr]),
            "bind_int64": (integer, [ptr, integer, wide]),
            "step": (integer, [ptr]),
            "column_int64": (wide, [ptr, integer]),
            "column_bytes": (integer, [ptr, integer]),
            "column_blob": (ptr, [ptr, integer]),
            "finalize": (integer, [ptr]),
        }
        for name, (restype, argtypes) in params.items():
            fn = getattr(lib, "sqlite3_" + name)
            fn.restype, fn.argtypes = restype, argtypes
            setattr(self, name, fn)

    def query(self, path, cursor):
        db, stmt = ctypes.c_void_p(), ctypes.c_void_p()
        try:
            if self.open_v2(str(path).encode("utf-8"), ctypes.byref(db), 1, None):
                raise OSError("Windows notification history could not be opened read-only")
            self.busy_timeout(db, 65)
            if self.prepare_v2(db, _QUERY.encode("utf-8"), -1, ctypes.byref(stmt), None):
                raise OSError("Windows notification history was unavailable")
            for i, value in enumerate(cursor, 1):
                if self.bind_int64(stmt, i, value):
                    raise OSError("Windows notification history cursor was unavailable")
            rows = []
            while True:
                code = self.step(stmt)
                if code == 101:
                    return rows
                if code != 100:
                    raise OSError("Windows notification history was busy")
                fields = []
                for col in (2, 3):
                    data = self.column_blob(stmt, col)
                    size = self.column_bytes(stmt, col)
                    fields.append(ctypes.string_at(data, size) if data and 0 < size <= _MAX_PAYLOAD else b"")
                rows.append((self.column_int64(stmt, 0), self.column_int64(stmt, 1),
                             fields[0], fields[1].decode("utf-8", errors="replace")))
        finally:
            if stmt.value:
                self.finalize(stmt)
            if db.value:
                self.close(db)


class _HistoryReader:
    def __init__(self, path, started_at):
        self.path = path
        self.cursor = started_at, 0
        self._windows = None

    def pull(self, now):
        # Don't dump old notifications after resume or a lengthy unavailable DB.
        self.cursor = max(self.cursor, (now - 10 * 10_000_000, 0))
        if sqlite3 is None:
            if self._windows is None:
                self._windows = _WindowsSQLite()
            rows = self._windows.query(self.path, self.cursor)
        else:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.065)) as db:
                db.execute("PRAGMA query_only=ON")
                rows = db.execute(_QUERY, self.cursor).fetchall()
        valid = []
        for stamp, row_id, payload, source in rows:
            self.cursor = int(stamp), int(row_id)
            text = _toast_text(payload)
            if text:
                valid.append(_Notice(text, "history", self.cursor, _special(text, source or "")))
        return len(rows), valid


class _Recent:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        # Remember only hashes and short-lived delivery metadata, not message text.
        self.seen = deque(maxlen=48)

    def accept(self, notice):
        now, key = self.clock(), hash(_key(notice.text))
        while self.seen and now - self.seen[0][0] >= _DUPLICATE_SECONDS:
            self.seen.popleft()
        for _, other_key, other_channel, receipt, special in self.seen:
            if notice.channel == other_channel and receipt and notice.receipt and receipt != notice.receipt:
                continue  # Distinct Windows history rows can genuinely repeat.
            if key == other_key or (special and special == notice.special):
                return False
        self.seen.append((now, key, notice.channel, notice.receipt, notice.special))
        return True


def _blocked_context():
    """Leave secure screens and focused Notification Center speech to NVDA."""
    if getattr(globalVars.appArgs, "secure", False):
        return True
    focus = api.getFocusObject()
    app = _app_name(focus)
    if app in _SECURE:
        return True
    if app not in _SHELL:
        return False
    ancestors = getattr(api, "getFocusAncestors", lambda: ())() or ()
    fg = getattr(api, "getForegroundObject", lambda: None)()
    return any(_CENTER.search(_text(_value(obj, name)))
               for obj in (focus, fg, *ancestors[-6:]) for name in ("name", "windowText"))


def _uia_module():
    import UIAHandler
    if hasattr(UIAHandler, "UIA"):
        return UIAHandler.UIA
    from comtypes.gen import UIAutomationClient
    return UIAutomationClient


def _read_notifications(stop, accept, registered, observe):
    import comtypes
    from comtypes.client import CreateObject

    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    try:
        if stop.is_set():
            return
        uia = _uia_module()

        class _Sink(comtypes.COMObject):
            _com_interfaces_ = (uia.IUIAutomationNotificationEventHandler,)

            def IUIAutomationNotificationEventHandler_HandleNotificationEvent(
                self, sender, notification_kind, notification_processing, display_string, activity_id
            ):
                if not stop.is_set() and display_string and notification_kind != getattr(uia, "NotificationKind_ItemRemoved", 1):
                    notice = _uia_notice(display_string, "uia", name=_value(sender, "CachedName"),
                                         automation_id=_value(sender, "CachedAutomationId"), activity_id=_text(activity_id))
                    observe(bool(notice))
                    if notice:
                        queueHandler.queueFunction(queueHandler.eventQueue, accept, notice)
                return 0

        client = CreateObject(uia.CUIAutomation8, interface=uia.IUIAutomation5)
        root = client.GetRootElement()
        cache = client.CreateCacheRequest()
        cache.AddProperty(uia.UIA_NamePropertyId)
        cache.AddProperty(uia.UIA_AutomationIdPropertyId)
        sink = _Sink()
        client.AddNotificationEventHandler(root, uia.TreeScope_Subtree, cache, sink)
        try:
            registered()
            stop.wait()
        finally:
            client.RemoveNotificationEventHandler(root, sink)
    finally:
        comtypes.CoUninitialize()


def _play_windows_notification_chime():
    # Use WinMM directly, including in NVDA builds that omit Python's winsound.
    try:
        play = ctypes.WinDLL("winmm.dll", winmode=0x00000800).PlaySoundW
        play.argtypes = (ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32)
        play.restype = ctypes.c_int
        flags = 0x0001 | 0x0002 | 0x00200000  # ASYNC, NODEFAULT, SYSTEM
        if play("Notification.Default", None, flags | 0x00010000):  # SND_ALIAS
            return True
        path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Media" / "Windows Notify System Generic.wav"
        if path.is_file() and play(str(path), None, flags | 0x00020000):  # SND_FILENAME
            return True
    except (AttributeError, OSError, ValueError):
        pass
    log.debug("MirrorFolder completion notification chime could not be played.")
    return False


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self):
        super().__init__()
        self._stop = threading.Event()
        self._recent = _Recent()
        self._listener_status = "not running"
        self._history_status = "not running"
        self._probe_lock = threading.Lock()
        self._probe = None
        self._last = ""
        self._mirror_sync_chimed_at = None
        if getattr(globalVars.appArgs, "secure", False):
            return
        started_at = _filetime_now()
        self._listener_status = self._history_status = "starting"
        threading.Thread(target=self._background, name="BackgroundNotificationUIA", daemon=True).start()
        threading.Thread(target=self._history, args=(started_at,), name="BackgroundNotificationHistory", daemon=True).start()

    def _background(self):
        try:
            _read_notifications(self._stop, self._accept_live, self._listener_ready, self._count_event)
        except Exception:
            self._listener_status = "unavailable"
            log.debugWarning("Background Notification Speech could not register its UI Automation listener.")

    def _listener_ready(self):
        self._listener_status = "registered"

    def _history(self, started_at):
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            self._history_status = "unavailable"
            return
        path = Path(base) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"
        reader = _HistoryReader(path, started_at)
        while not self._stop.is_set():
            try:
                rows, notices = reader.pull(_filetime_now())
                self._history_status = "watching"
            except Exception:
                self._history_status = "unavailable or busy"
                self._stop.wait(0.8)
                continue
            with self._probe_lock:
                if self._probe is not None:
                    self._probe[2] += rows
                    self._probe[3] += len(notices)
            for notice in notices:
                if not self._stop.is_set():
                    queueHandler.queueFunction(queueHandler.eventQueue, self._say, notice)
            self._stop.wait(_POLL_SECONDS)

    def _count_event(self, relevant):
        with self._probe_lock:
            if self._probe is not None:
                self._probe[0] += 1
                self._probe[1] += int(relevant)

    @script(description="Start or report the notification speech diagnostic",
            gesture="kb:NVDA+control+shift+f11")
    def script_notificationProbe(self, gesture):
        if getattr(globalVars.appArgs, "secure", False):
            return
        with self._probe_lock:
            result = self._probe
            self._probe = [0, 0, 0, 0, 0] if result is None else None
        status = f"Direct Windows listener {self._listener_status}. Notification history {self._history_status}."
        if result is None:
            speech.speakMessage(status + " Test started. Trigger a new notification, then press this shortcut again.")
        else:
            events, recognized, rows, toasts, spoken = result
            speech.speakMessage(f"{status} Accessibility events {events}. Recognized {recognized}. "
                                f"History entries {rows}. With announcement text {toasts}. Speech requests {spoken}.")

    @script(description="Repeat the most recent Windows notification received in this session")
    def script_repeatLastNotification(self, gesture):
        if not _blocked_context():
            speech.speakMessage(self._last or "No new Windows notification has been announced.")

    def terminate(self):
        self._stop.set()
        self._last = ""
        super().terminate()

    def _accept_live(self, notice):
        if not self._stop.is_set() and not _blocked_context():
            # Give the fuller Windows toast text and the OS chime a small head start.
            core.callLater(300 if self._history_status == "watching" else 100, self._say, notice)

    def _say(self, notice):
        if self._stop.is_set() or _blocked_context() or not self._recent.accept(notice):
            return
        run = getattr(globalVars, "_conceptSphereMirrorFolderSyncAt", None)
        if (
            notice.special == "mirrorfolder:started"
            and run is not None
            and 0 <= time.monotonic() - run < _MIRROR_HOTKEY_TTL_SECONDS
        ):
            if run == getattr(self, "_mirror_sync_spoken_start_at", None) or run == self._mirror_sync_chimed_at:
                return
            self._mirror_sync_spoken_start_at = run
            self._last = "MirrorFolder. Synchronization started."
            with self._probe_lock:
                if self._probe is not None:
                    self._probe[4] += 1
            self._speak_mirror_sync_result(self._last)
            return
        self._last = notice.text
        with self._probe_lock:
            if self._probe is not None:
                self._probe[4] += 1
        started = getattr(globalVars, "_conceptSphereMirrorFolderSyncAt", None)
        if (
            notice.special == "mirrorfolder:finished"
            and started is not None
            and 0 <= time.monotonic() - started < _MIRROR_HOTKEY_TTL_SECONDS
        ):
            if started == self._mirror_sync_chimed_at:
                return  # Additional accessibility/history deliveries for this run.
            self._mirror_sync_chimed_at = started
            if _play_windows_notification_chime():
                core.callLater(_MIRROR_CHIME_LEAD_MS, self._speak_mirror_sync_result, notice.text)
            else:
                self._speak_mirror_sync_result(notice.text)
            return
        speech.speakMessage(notice.text)

    def _speak_mirror_sync_result(self, message):
        if self._stop.is_set() or _blocked_context():
            return
        previous = getattr(globalVars, "_conceptSphereMirrorFolderCompletionSpeech", "")
        globalVars._conceptSphereMirrorFolderCompletionSpeech = message
        try:
            speech.speakMessage(message)
        finally:
            globalVars._conceptSphereMirrorFolderCompletionSpeech = previous

    def _delegate_notice(self, obj, nextHandler, text, activity_id=""):
        names = " ".join(type_obj.__name__.replace("_", "") for type_obj in type(obj).__mro__)
        notice = _uia_notice(text, "nvda", app=_app_name(obj), name=_value(obj, "name"),
                             automation_id=_text(_value(obj, "UIAAutomationId")),
                             type_names=names, activity_id=_text(activity_id))
        self._count_event(bool(notice))
        if not notice or self._stop.is_set() or _blocked_context():
            return nextHandler()
        # Only take ownership of confirmed notification speech, never focus events.
        self._accept_live(notice)

    def event_UIA_notification(self, obj, nextHandler, **kwargs):
        if kwargs.get("notificationKind") == 1:
            return nextHandler()
        return self._delegate_notice(obj, nextHandler, kwargs.get("displayString"), kwargs.get("activityId"))

    def event_alert(self, obj, nextHandler):
        return self._toast_alert(obj, nextHandler)

    def event_UIA_systemAlert(self, obj, nextHandler):
        return self._toast_alert(obj, nextHandler)

    def _toast_alert(self, obj, nextHandler):
        name, desc = _text(_value(obj, "name")), _text(_value(obj, "description"))
        text = name if not desc or desc == name else f"{name}. {desc}" if name else desc
        return self._delegate_notice(obj, nextHandler, text)
